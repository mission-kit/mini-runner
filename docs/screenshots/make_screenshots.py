#!/usr/bin/env python3
"""Renders the board with fake data: landscape PNGs per scene plus a GIF of the job strip moving.

Usage: python3 make_screenshots.py [--chromium PATH] [--ffmpeg PATH] [--only SCENE] [--no-gif]

Needs only the Python stdlib, Chromium and (for the GIF) ffmpeg. Talks to no forge and never reads
config.json: every scene is built here as raw poller output (all names fake) and passed through the
board's own server.build_state(), so fleet, queue, trend and alarm come from the same code the phone runs.

How it works: a local HTTP server (127.0.0.1:28390) serves board/index.html with the page clock
frozen at NOW, and /api/state answers the scene/tick this script selects. Chromium runs headless
with the DevTools protocol on 127.0.0.1:28391; a tiny stdlib WebSocket client sets the viewport
(exact CSS size and device scale), triggers the page's tick() and takes screenshots. The GIF is a
real-time capture: frames are timestamped and ffmpeg replays them at their real pace.

Outputs (next to this file):
  board-<scene>-1920x1080.png     TV / desktop browser
  board-<scene>-915x412-2x.png    phone in landscape (915x412 CSS px at 2x)
  queue-moving.gif                the strip sliding job to job across ticks (phone size)
"""
import argparse
import base64
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
BOARD_DIR = HERE.parent.parent / "board"
LOGO = HERE.parent.parent / "assets" / "logo.svg"
sys.path.insert(0, str(BOARD_DIR))
import server  # noqa: E402  (board/server.py: build_state, the poller output contract)
from store import Store  # noqa: E402

NOW = 1795703520  # fixed epoch (14:32 UTC): screenshots don't change from one day to the next
HTTP_PORT = 28390
CDP_PORT = 28391
VIEWPORTS = {"1920x1080": (1920, 1080, 1), "915x412-2x": (915, 412, 2)}
GIF_VIEWPORT = (915, 412, 2)
GIF_WIDTH = 1100  # output width of the GIF in pixels
TICK_EVERY = 2.6  # s between simulated ticks in the GIF (the slide takes .8 s, the flaps ~1.5 s)


# ---------------------------------------------------------------- fake data (raw poller shape)

def iso(secs_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - secs_ago))


def job(name, state, secs=None, runner="phone-runner", queued=None, ready=None):
    """One job as the pollers emit it. queued = seconds ago it became ready for a runner."""
    return {"name": name, "state": state, "secs": secs, "runner": runner if state not in ("queued", "manual") else None,
            "queued_since": iso(queued) if queued is not None else None,
            "ready": (state == "queued") if ready is None else ready}


def runs(head, n=19, fails=(), base=180):
    """Run history newest first: the current run, then n past runs (fails = indexes that failed)."""
    out = [head]
    for i in range(n):
        out.append({"state": "failed" if i in fails else "ok", "secs": base + (i * 7) % 40})
    return out


def pipe(project, ref, state, ago, stages=(), history=None, forge="gitlab.example.com", pid=None, workflow=None, secs=200):
    p = {"forge": forge, "project": project, "ref": ref, "state": state, "id": pid or zlib.crc32(f"{project}:{ref}".encode()) % 90000 + 1000,
         "updated": iso(ago), "url": None, "stages": list(stages),
         "runs": history or runs({"state": state, "secs": secs}, base=secs)}
    if workflow:
        p["workflow"] = workflow
    return p


RUNNERS = [
    {"name": "phone-runner", "forge": "gitlab.example.com", "online": True, "busy": None},
    {"name": "phone-runner", "forge": "github", "online": True, "busy": False},
    {"name": "build-box", "forge": "github", "online": True, "busy": False},
    {"name": "cloud-runner-1", "forge": "gitlab.example.com", "online": True, "busy": None},
]
DEVICE = {"battery": 81, "plugged": True, "charging": "NOT_CHARGING", "temp": 32.4, "cpu_pct": 3, "mem_used_pct": 48, "cores": 8}

# finished runs that fill the board below the live ones
DONE = [
    pipe("acme/api", "main", "ok", 1800, secs=171, pid=3101),
    pipe("acme/docs-site", "main", "ok", 14400, secs=48, pid=3102, history=runs({"state": "ok", "secs": 48}, n=11, base=48)),
    pipe("acme/mobile", "main", "ok", 21600, forge="github", workflow="android", secs=612, pid=3103,
         history=runs({"state": "ok", "secs": 612}, fails=(4,), base=600)),
    pipe("lib/utils", "main", "ok", 60000, forge="github", workflow="ci", secs=33, pid=3104,
         history=runs({"state": "ok", "secs": 33}, n=7, base=33)),
]

WEB_STAGES = [("lint", ["eslint", "typecheck"]), ("test", ["unit", "integration"]), ("build", ["image"]),
              ("e2e", ["playwright"]), ("deploy", ["staging"])]


def web_app(step, secs_in=40, pid=4242):
    """acme/web-app on staging with the job at index `step` running; earlier ok, later pending, deploy manual."""
    stages, i = [], 0
    for name, jobs in WEB_STAGES:
        out = []
        for jn in jobs:
            if name == "deploy":
                out.append(job(jn, "manual"))
            elif i < step:
                out.append(job(jn, "ok", 30 + 9 * i))
            elif i == step:
                out.append(job(jn, "running", secs_in))
            else:
                out.append(job(jn, "queued", queued=60 + 10 * step, ready=False))  # behind an earlier stage
            i += 1
        stages.append({"name": name, "jobs": out})
    return pipe("acme/web-app", "staging", "running", 5, stages, pid=pid,
                history=runs({"state": "running", "secs": 60 + 45 * step}, fails=(6,), base=220))


def mobile_running():
    return pipe("acme/mobile", "feat/login", "running", 20, [{"name": "android", "jobs": [
        job("lint", "ok", 38, "build-box"), job("gradle", "running", 255, "build-box"),
        job("apk", "queued", queued=0, ready=False), job("upload", "queued", queued=0, ready=False)]}],
        forge="github", workflow="android", pid=5151, history=runs({"state": "running", "secs": 255}, base=600))


def raw_state(pipelines, runners=RUNNERS, device=DEVICE, running=0, errors=()):
    return {"demo": False, "errors": list(errors), "pipelines": pipelines, "reported_runners": runners,
            "device": dict(device), "runner": {"configured": True, "up": True, "running": running, "name": "phone-runner"}}


def gh_run(project, name, ago, secs, result):
    """One exact job from a local GitHub runner log: started `ago` seconds before NOW, ran `secs`."""
    return {"forge": "github", "project": project, "job": name, "start": NOW - ago,
            "end": NOW - ago + secs if secs is not None else None, "result": result if secs is not None else None,
            "approx": False}


def gl_span(ago, secs):
    """One approximate busy span from gitlab-runner metrics: no project, job or result."""
    return {"forge": "gitlab", "project": None, "job": None, "start": NOW - ago,
            "end": NOW - ago + secs if secs is not None else None, "result": None, "approx": True}


# the jobs this device ran over the last 24 h (device_runs), oldest first: exact GitHub jobs (one failed, one
# canceled) and approximate GitLab busy spans
RUNS = [
    gh_run("acme/mobile", "android", 84000, 540, "success"),
    gl_span(80000, 1500),
    gh_run("lib/utils", "ci", 60000, 95, "success"),
    gh_run("lib/parser", "ci", 50000, 900, "failed"),
    gl_span(43000, 900),
    gl_span(30000, 2400),
    gh_run("acme/mobile", "android", 21600, 610, "success"),
    gl_span(14400, 600),
    gh_run("acme/mobile", "android", 9000, 590, "canceled"),
    gh_run("acme/docs-site", "pages", 3600, 140, "success"),
]


def history(temp_peak=36.0, low_batt=False, runs=RUNS):
    """Device samples every 5 min; CPU and memory rise while a job runs. The board was stopped for 45 min
    around 06:00 (no samples there), so every line breaks instead of bridging the gap."""
    out = []
    for i in range(0, 86400, 300):
        h = i / 3600
        if 15.5 <= h < 16.25:
            continue
        t = NOW - 86400 + i
        busy = any(r["start"] <= t <= (r["end"] if r["end"] is not None else NOW) for r in runs)
        bump = math.exp(-((h - 15) / 2.2) ** 2)  # afternoon usage peak
        temp = 31 + (temp_peak - 31) * bump + 0.6 * math.sin(h * 1.3)
        batt = max(20, 80 - (h - 9) * 3.6) if low_batt and h > 9 else 80 + 1.5 * math.sin(h * 0.8)
        cpu = (56 + 6 * math.sin(h * 3)) if busy else 4 + 2 * abs(math.sin(h * 2.1))
        mem = (64 + 3 * math.sin(h)) if busy else 41 + 3 * math.sin(h * 0.7)
        out.append({"t": t, "temp": round(temp, 1), "battery": round(batt), "cpu": round(cpu), "mem": round(mem)})
    return out


def finish(raw, hist=None, runs=RUNS):
    """raw poller output -> /api/state, through the board's own build_state (throwaway store, no vibration)."""
    store = Store(Path(tempfile.gettempdir()) / "mini-runner-screenshots-unused.json")  # never saved
    st = server.build_state(json.loads(json.dumps(raw)), store, NOW, lambda: None)
    st["updated"] = NOW - 4
    st["device_history"] = hist or history(runs=runs)
    st["device_runs"] = runs
    return st


RUNS_OPEN = RUNS + [gl_span(1500, None)]  # still running: the band reaches now


def scenes():
    hot = {**DEVICE, "battery": 78, "temp": 38.6, "cpu_pct": 61, "mem_used_pct": 67}
    return {
        # a job running on the phone, another on a build box; the rest of the board finished
        "running": finish(raw_state([web_app(2, 128), mobile_running(), *DONE], device=hot, running=1),
                          history(temp_peak=39, runs=RUNS_OPEN), RUNS_OPEN),
        # jobs ready for a runner for 7 min while every runner idles: the stalled-queue alert
        "waiting": finish(raw_state([
            pipe("acme/api", "staging", "queued", 30, [
                {"name": "build", "jobs": [job("compile", "ok", 52)]},
                {"name": "test", "jobs": [job("unit", "queued", queued=420), job("contract", "queued", queued=415)]},
                {"name": "release", "jobs": [job("package", "queued", queued=420, ready=False),
                                             job("publish", "queued", queued=420, ready=False)]}],
                pid=6161, history=runs({"state": "queued", "secs": 470}, base=180)),
            *DONE])),
        # automatic jobs passed, a manual deploy waits on a person
        "on-hold": finish(raw_state([
            pipe("acme/web-app", "main", "manual", 300, [
                {"name": "lint", "jobs": [job("eslint", "ok", 41), job("typecheck", "ok", 63)]},
                {"name": "test", "jobs": [job("unit", "ok", 128), job("integration", "ok", 96)]},
                {"name": "build", "jobs": [job("image", "ok", 190)]},
                {"name": "deploy", "jobs": [job("production", "manual"), job("smoke", "queued", ready=False)]}],
                pid=7171, history=runs({"state": "manual", "secs": 518}, base=500)),
            *DONE])),
        # a red main (pinned, alarm on), a runner offline, phone unplugged and hot, more runs than fit
        "failure": finish(raw_state([
            pipe("acme/api", "main", "failed", 240, [
                {"name": "build", "jobs": [job("compile", "ok", 52)]},
                {"name": "test", "jobs": [job("unit", "failed", 74), job("contract", "ok", 61)]}],
                pid=8181, history=runs({"state": "failed", "secs": 264}, fails=(0,), base=180)),
            pipe("acme/web-app", "feat/search", "ok", 600, secs=214, pid=8182),
            pipe("acme/mobile", "staging", "canceled", 5400, forge="github", workflow="android", secs=87, pid=8183,
                 history=runs({"state": "canceled", "secs": 87}, base=600)),
            pipe("acme/docs-site", "main", "ok", 9000, secs=48, pid=8184),
            pipe("infra/terraform", "feat/vpc", "failed", 20000, secs=22, pid=8185,
                 history=runs({"state": "failed", "secs": 22}, n=10, fails=(2,), base=40)),
            pipe("lib/utils", "main", "ok", 40000, forge="github", workflow="ci", secs=33, pid=8186),
            pipe("lib/parser", "feat/fast-path", "failed", 50000, forge="github", workflow="ci", secs=41, pid=8187),
            pipe("acme/admin", "main", "ok", 70000, secs=150, pid=8188),
        ], runners=[{**r, "online": False} if r["name"] == "cloud-runner-1" else r for r in RUNNERS],
            device={**DEVICE, "battery": 34, "plugged": False, "charging": "DISCHARGING", "temp": 44.1, "cpu_pct": 12,
                    "mem_used_pct": 71}),
            history(temp_peak=45, low_batt=True)),
        # nothing live: IDLE
        "idle": finish(raw_state([pipe("acme/web-app", "main", "ok", 900, secs=214, pid=9191), *DONE])),
    }


def gif_ticks():
    """The GIF: acme/web-app advances one job per tick (same pipeline id, so the strip slides)."""
    return [finish(raw_state([web_app(s, 6 + 3 * s), mobile_running(), *DONE[:2]], running=1)) for s in range(6)]


# ---------------------------------------------------------------- local board server

FIXED_CLOCK = ("<script>(()=>{const T=%d*1000,D=Date;window.Date=class extends D{"
               "constructor(...a){super(...(a.length?a:[T]))}static now(){return T}};})();</script>") % NOW
CURRENT = {"state": None}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/api/state"):
            body, ct = json.dumps(CURRENT["state"]).encode(), "application/json"
        elif path in ("/", "/index.html"):
            body = (BOARD_DIR / "index.html").read_text().replace("<head>", "<head>" + FIXED_CLOCK, 1).encode()
            ct = "text/html; charset=utf-8"
        elif path == "/icon.svg":
            body, ct = (BOARD_DIR / "icon.svg").read_bytes(), "image/svg+xml"
        elif path == "/logo.svg":
            body, ct = LOGO.read_bytes(), "image/svg+xml"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------- minimal DevTools client (stdlib WebSocket)

class CDP:
    def __init__(self, ws_url):
        u = urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        self.buf = bytearray()
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, _, rest = bytes(self.buf).partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"DevTools handshake failed: {head[:200]!r}")
        self.buf = bytearray(rest)
        self.next_id = 0

    def _fill(self):
        chunk = self.sock.recv(1 << 20)
        if not chunk:
            raise ConnectionError("DevTools socket closed")
        self.buf += chunk

    def _take(self, n):
        while len(self.buf) < n:
            self._fill()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def _send_frame(self, opcode, payload):
        n = len(payload)
        head = bytes([0x80 | opcode])
        head += bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 \
            else bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        body = (int.from_bytes(payload, "big") ^ int.from_bytes((mask * (n // 4 + 1))[:n], "big")).to_bytes(n, "big") if n else b""
        self.sock.sendall(head + mask + body)

    def _recv_message(self):
        data, opcode = bytearray(), None
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            mask = self._take(4) if b1 & 0x80 else None
            payload = self._take(n)
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            op = b0 & 0x0F
            if op == 0x8:
                raise ConnectionError("DevTools closed the connection")
            if op == 0x9:
                self._send_frame(0xA, payload)
                continue
            if op in (0x1, 0x2):
                opcode, data = op, bytearray(payload)
            elif op == 0x0:
                data += payload
            if b0 & 0x80 and opcode is not None:
                return json.loads(data.decode())

    def call(self, method, **params):
        self.next_id += 1
        mid = self.next_id
        self._send_frame(0x1, json.dumps({"id": mid, "method": method, "params": params}).encode())
        while True:
            msg = self._recv_message()
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def eval(self, expr):
        return self.call("Runtime.evaluate", expression=expr, returnByValue=True).get("result", {}).get("value")

    def shot(self, fmt="png", quality=None):
        params = {"format": fmt}
        if quality:
            params["quality"] = quality
        return base64.b64decode(self.call("Page.captureScreenshot", **params)["data"])


def start_chromium(chromium, profile):
    proc = subprocess.Popen([chromium, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                             "--hide-scrollbars", "--mute-audio", f"--remote-debugging-port={CDP_PORT}",
                             f"--user-data-dir={profile}", "--window-size=1920,1080", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "TZ": "UTC"})
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=1) as r:
                pages = [t for t in json.loads(r.read()) if t.get("type") == "page"]
            if pages:
                return proc, CDP(pages[0]["webSocketDebuggerUrl"])
        except OSError:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f"chromium exited with {proc.returncode}")
        time.sleep(0.2)
    raise RuntimeError("chromium DevTools endpoint did not come up")


def open_board(cdp, viewport, state, settle=1.5):
    w, h, scale = viewport
    CURRENT["state"] = state
    cdp.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=scale, mobile=False)
    cdp.call("Page.navigate", url=f"http://127.0.0.1:{HTTP_PORT}/")
    for _ in range(100):
        if cdp.eval("document.readyState === 'complete' && !!document.querySelector('#board > *')"):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("board did not render")
    time.sleep(settle)


def capture_gif(cdp, ffmpeg, out, work):
    ticks = gif_ticks()
    open_board(cdp, GIF_VIEWPORT, ticks[0])
    frames, t0, k = [], time.monotonic(), 1
    end = 1.0 + TICK_EVERY * (len(ticks) - 1) + 2.2
    while (now := time.monotonic() - t0) < end:
        if k < len(ticks) and now >= 1.0 + TICK_EVERY * (k - 1):
            CURRENT["state"] = ticks[k]
            cdp.call("Runtime.evaluate", expression="tick()")
            k += 1
        path = work / f"f{len(frames):04d}.jpg"
        path.write_bytes(cdp.shot("jpeg", 92))
        frames.append((path, time.monotonic() - t0))
    lst = work / "frames.txt"
    lines = []
    for i, (p, t) in enumerate(frames):
        nxt = frames[i + 1][1] if i + 1 < len(frames) else t + 1.5  # hold the last frame before the loop restarts
        lines += [f"file '{p.name}'", f"duration {max(0.01, nxt - t):.3f}"]
    lines.append(f"file '{frames[-1][0].name}'")
    lst.write_text("\n".join(lines) + "\n")
    vf = (f"fps=12,scale={GIF_WIDTH}:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];"
          "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle")
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-vf", vf,
                    "-loop", "0", str(out)], check=True)
    return len(frames), frames[-1][1]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--chromium", default=shutil.which("chromium") or "/usr/bin/chromium")
    ap.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    ap.add_argument("--only", help="render a single scene")
    ap.add_argument("--no-gif", action="store_true")
    args = ap.parse_args()

    srv = ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    profile = Path(tempfile.mkdtemp(prefix="mini-runner-shots-"))
    proc = None
    try:
        proc, cdp = start_chromium(args.chromium, profile)
        cdp.call("Page.enable")
        cdp.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "no-preference"}])
        for name, state in scenes().items():
            if args.only and name != args.only:
                continue
            for tag, vp in VIEWPORTS.items():
                out = HERE / f"board-{name}-{tag}.png"
                open_board(cdp, vp, state)
                # stills: freeze CSS animations at their start (blinking signals lit, no sweep) so PNGs are stable
                cdp.eval("document.getAnimations().forEach(a => { a.pause(); a.currentTime = 0; })")
                time.sleep(0.2)
                out.write_bytes(cdp.shot())
                print(out)
        if args.no_gif or args.only:
            return
        if not args.ffmpeg:
            print("ffmpeg not found: skipping queue-moving.gif", file=sys.stderr)
            return
        out = HERE / "queue-moving.gif"
        n, secs = capture_gif(cdp, args.ffmpeg, out, profile)
        print(f"{out} ({n} frames over {secs:.1f} s)")
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        srv.shutdown()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    main()
