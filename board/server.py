#!/usr/bin/env python3
"""Mini Runner board: local server (Python stdlib only).

Runs in Termux on the phone, listens on 127.0.0.1 only and merges into one JSON:
- recent pipelines and jobs from the configured GitLab instances;
- recent runs from the configured GitHub repositories;
- local gitlab-runner status (Prometheus metrics, optional);
- device health (battery and temperature via termux-api, CPU and memory via /proc), with a 24 h
  history of all four;
- a 24 h history of the CI jobs this device ran: exact from the local GitHub runner logs, approximate
  (poll interval) from the gitlab-runner metrics.

Config (outside git, chmod 600): ~/.config/mini-runner/config.json, see config.example.json and
docs/config.md. Without a config file it serves sample data, flagged as such on the board.
"""
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

import logic
from store import STALE, Store

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("MINIRUNNER_CONFIG", Path.home() / ".config/mini-runner/config.json"))
PORT = int(os.environ.get("MINIRUNNER_PORT", "8378"))
POLL = int(os.environ.get("MINIRUNNER_POLL", "30"))
STATE_FILE = Path(os.environ.get("MINIRUNNER_STATE", Path.home() / ".local/state/mini-runner/board-state.json"))
LOG_FILE = Path(os.environ.get("MINIRUNNER_LOG", Path.home() / ".local/state/mini-runner/board.log"))
LOGO_FILE = Path(os.environ.get("MINIRUNNER_LOGO", HERE.parent / "assets" / "logo.svg"))
MAX_ERRORS = 5  # footer lines; the full list goes to the log
DEFAULT_RUNNER_NAME = "phone-runner"

ALARM_BRANCHES = ("main", "staging")
ALARM_MAX_AGE = 36 * 3600  # covers a broken daily schedule without reviving months-old failures

state = {"ok": False, "demo": False, "updated": 0, "errors": [], "pipelines": [], "runner": {}, "device": {},
         "fleet": [], "queue": {"count": 0, "oldest_secs": None}, "device_history": [], "device_runs": [],
         "alarm": {"active": False, "items": []}}
lock = threading.Lock()
log = logging.getLogger("board")
log.addHandler(logging.NullHandler())
_last_errors = {"v": None}


def setup_logging(path, max_bytes=256 * 1024):
    """board.log with simple rotation (one backup). Called from __main__ only, never on import."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.handlers.clear()
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
    _last_errors["v"] = None
    return log


def log_errors(errors):
    """Logs the source errors when the set changes, not every cycle."""
    cur = tuple(sorted(set(errors)))
    prev = _last_errors["v"]
    if cur == prev:
        return
    _last_errors["v"] = cur
    for e in cur:
        if prev is None or e not in prev:
            log.warning(e)
    if not cur and prev:
        log.info("all sources recovered")


def cap_errors(errors):
    if len(errors) <= MAX_ERRORS:
        return list(errors)
    return errors[:MAX_ERRORS] + [f"+{len(errors) - MAX_ERRORS} more errors (see board.log)"]


def load_config():
    if not CONFIG.exists():
        return None
    return json.loads(CONFIG.read_text())


def get_json(url, headers, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "mini-runner-board", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def secs(a, b=None):
    """Duration in seconds between two ISO timestamps (b = now if empty), timezone-aware."""
    t0 = logic.parse_ts(a)
    if t0 is None:
        return None
    t1 = logic.parse_ts(b) if b else time.time()
    return max(0, int((t1 or time.time()) - t0))


def try_json(url, headers, default, quiet=(401, 403, 404)):
    """Optional source: the `quiet` HTTP codes become `default` with no error on screen."""
    try:
        return get_json(url, headers)
    except urllib.error.HTTPError as e:
        if e.code in quiet:
            return default
        raise


# GitLab answers 401 only for a token it rejects (expired, revoked or wrong), so a 401 is never quiet on the
# project calls: it is one error line per instance (#1). 403/404 stay quiet once the project itself answers.
GL_QUIET = (403, 404)
GL_TOKEN_REJECTED = "token rejected (HTTP 401): expired, revoked or wrong"
TOKEN_WARN_DAYS = 14
TOKEN_CHECK_EVERY = 24 * 3600
_token_expiry = {}  # sha256(base + token) -> (checked_at, expires_at or None)


class TokenRejected(Exception):
    pass


GL_STATE = {"success": "ok", "failed": "failed", "running": "running", "pending": "queued",
            "created": "queued", "waiting_for_resource": "queued", "preparing": "queued",
            "canceled": "canceled", "skipped": "skipped", "manual": "manual", "scheduled": "scheduled"}
# startup_failure: the workflow file itself is broken, the run never starts. neutral passes a required status
# check (GitHub docs, protected branches). stale: GitHub gave up on the run, nothing ran to the end.
GH_STATE = {"success": "ok", "neutral": "ok", "failure": "failed", "startup_failure": "failed",
            "timed_out": "failed", "cancelled": "canceled", "stale": "canceled", "skipped": "skipped",
            "in_progress": "running", "queued": "queued", "waiting": "queued",
            "pending": "queued", "requested": "queued", "action_required": "manual"}
# Every "queued" job shows in the strip, but only the ones a runner could take right now are the real queue
# (queue.count, queue.oldest_secs, the stalled-queue alert). Each job carries `ready` for that.
# GitLab: `pending` only. `created` waits for an earlier stage or its `needs`; `waiting_for_resource` holds
# for a resource_group lock and `preparing` for prerequisites (both come before `pending` in the job state
# machine), so an idle runner can take none of them.
# GitHub: `queued` only. `waiting` is an environment approval, `pending` a concurrency group, `requested` the
# instant before `queued`. A job blocked by `needs` is not listed at all: the API creates it when its needs
# finish (observed on a private run: dependents created 1 s after `build` completed). That is inferred from
# one run whose dependents were skipped, not documented; revisit if GitHub ever lists them early.
GL_READY = {"pending"}
GH_READY = {"queued"}


def iso_ago(secs_ago, now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - secs_ago))


def gl_queued_since(j, now):
    """When a GitLab job became ready for a runner. For a pending job `queued_duration` is live (now - queued_at;
    the API has no queued_at), so fetch time minus it; without it, created_at (which overstates: a job waits
    as `created` behind earlier stages)."""
    qd = j.get("queued_duration")
    if j.get("status") in GL_READY and isinstance(qd, (int, float)):
        return iso_ago(qd, now)
    return j.get("created_at")


def gitlab_runners(base, h):
    """Runners the token can see. An admin token lists the whole instance (`/runners/all`). Without admin,
    that endpoint answers 401/403 and the board falls back to `/runners`: the project and group runners the
    token's user can see. Returns (runners, source) with source "all", "own" or None (endpoint missing)."""
    try:
        return get_json(f"{base}/runners/all?per_page=100", h), "all"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return [], None
        if e.code not in (401, 403):
            raise
    return try_json(f"{base}/runners?per_page=100", h, []), "own"


def poll_gitlab(inst):
    base = inst["url"].rstrip("/") + "/api/v4"
    h = {"PRIVATE-TOKEN": inst["token"]}
    forge = inst.get("name", "gitlab")
    out = {"pipelines": [], "runners": [], "errors": []}
    projects = inst.get("projects")
    discovered = not projects
    if discovered:
        try:
            projects = list_gitlab_projects(base, h, inst)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise TokenRejected(GL_TOKEN_REJECTED) from e
            raise

    def one(path):  # the try lives in the worker: pool.map re-raises on iteration otherwise
        try:
            return poll_gitlab_project(base, h, forge, path, discovered=discovered), None
        except TokenRejected:
            return None, TokenRejected
        except Exception as e:
            return None, f"{forge}: {path}: {e}"[:160]

    rejected = False
    with ThreadPoolExecutor(max_workers=6) as pool:
        for got, err in pool.map(one, projects):
            if err is TokenRejected:
                rejected = True
            elif err:
                out["errors"].append(err)
            else:
                out["pipelines"] += got["pipelines"]
    if rejected:  # the token is per instance: one line, not one per project
        out["errors"].insert(0, f"{forge}: {GL_TOKEN_REJECTED}")
    else:
        warn = gitlab_token_warning(base, h, inst["token"], forge)
        if warn:  # after the real errors: an early warning must not take their footer slots
            out["errors"].append(warn)
    runners, out["runners_source"] = gitlab_runners(base, h)
    for r in runners:
        out["runners"].append({"name": r.get("description") or f"runner-{r.get('id')}", "forge": forge,
                               "online": r.get("status") == "online" and not r.get("paused"), "busy": None})
    return out


def list_gitlab_projects(base, h, inst):
    """With "all": true, every project the token can see (admin sees the whole instance),
    paginated; otherwise the `limit` most active projects the owner is a member of."""
    if not inst.get("all"):
        ps = get_json(f"{base}/projects?membership=true&archived=false&order_by=last_activity_at&per_page={inst.get('limit', 8)}", h)
        return [p["path_with_namespace"] for p in ps]
    out = []
    for page in range(1, 51):
        ps = get_json(f"{base}/projects?archived=false&order_by=last_activity_at&per_page=100&page={page}&simple=true", h)
        # simple=true has no jobs_enabled; a project without CI answers 403/404 and poll_gitlab_project skips it
        out += [p["path_with_namespace"] for p in ps]
        if len(ps) < 100:
            break
    return out


def gl_json(url, h, default):
    """A GitLab call after the project answered: 403/404 quiet, 401 raises TokenRejected."""
    try:
        return try_json(url, h, default, quiet=GL_QUIET)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise TokenRejected(GL_TOKEN_REJECTED) from e
        raise


def gitlab_project_pipelines(base, h, enc, discovered):
    """Recent pipelines, or [] when the project has CI off or the token can't read its pipelines (403/404).
    A configured project gets that benefit only if `GET /projects/:id` answers; a renamed, moved or deleted
    project is an error line. A discovered project was just listed by the same token, so no lookup."""
    try:
        return get_json(f"{base}/projects/{enc}/pipelines?per_page={logic.DOTS}", h)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise TokenRejected(GL_TOKEN_REJECTED) from e
        if e.code not in GL_QUIET:
            raise
        if discovered:
            return []
    try:
        get_json(f"{base}/projects/{enc}", h)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise TokenRejected(GL_TOKEN_REJECTED) from e
        if e.code in GL_QUIET:
            raise RuntimeError(f"project not found or not visible to the token (HTTP {e.code}): "
                               "renamed, moved or deleted?") from e
        raise
    return []


def gitlab_token_warning(base, h, token, forge, now=None):
    """'token expires in N days' once the token is within TOKEN_WARN_DAYS of its expiry, else None.
    Reads `GET /personal_access_tokens/self` (any scope may read itself) once a day; a non-personal token
    (400) or any other failure is quiet: this is an early warning, the 401 line is the alarm."""
    now = time.time() if now is None else now
    key = hashlib.sha256(f"{base}\0{token}".encode()).hexdigest()
    checked, expires = _token_expiry.get(key, (None, None))
    if checked is None or now - checked >= TOKEN_CHECK_EVERY:
        try:
            expires = logic.parse_ts((get_json(f"{base}/personal_access_tokens/self", h) or {}).get("expires_at"))
        except Exception:
            expires = None
        _token_expiry[key] = (now, expires)
    if expires is None:
        return None
    days = int((expires - now) // 86400)
    if days > TOKEN_WARN_DAYS:
        return None
    when = time.strftime("%Y-%m-%d", time.gmtime(expires))
    if days < 0:
        return f"{forge}: token expired on {when}"
    if days == 0:
        return f"{forge}: token expires today ({when})"
    return f"{forge}: token expires in {days} day{'' if days == 1 else 's'} ({when})"


def poll_gitlab_project(base, h, forge, path, now=None, branches=ALARM_BRANCHES, discovered=False):
    """Newest pipeline of any branch plus the newest of each protected branch (a feature push
    must not hide a red staging). Extra queries by ref only while the project is active."""
    enc = urllib.parse.quote(path, safe="")
    pls = gitlab_project_pipelines(base, h, enc, discovered)
    if not pls:
        return {"pipelines": []}
    now = time.time() if now is None else now
    newest = logic.parse_ts(pls[0].get("updated_at"))
    extra = []
    if newest is None or now - newest <= ALARM_MAX_AGE:
        for b in logic.missing_branches(pls, branches):
            extra += gl_json(f"{base}/projects/{enc}/pipelines?ref={urllib.parse.quote(b, safe='')}&per_page={logic.DOTS}", h, [])
    every = pls + extra
    out = []
    for i, pl in enumerate(logic.pick_heads(every, branches)):
        hist = every if i == 0 else [p for p in every if p.get("ref") == pl["ref"]]
        live = GL_STATE.get(pl["status"]) in ("running", "queued")
        out.append(gitlab_pipeline(base, h, forge, path, enc, pl, hist, fetch_jobs=(i == 0 or live), now=now))
    return {"pipelines": out}


def gitlab_pipeline(base, h, forge, path, enc, pl, pls, fetch_jobs=True, now=None):
    now = time.time() if now is None else now
    jobs = gl_json(f"{base}/projects/{enc}/pipelines/{pl['id']}/jobs?per_page=50&include_retried=false", h, []) if fetch_jobs else []
    stages = {}
    for j in sorted(jobs, key=lambda j: j["id"]):
        stages.setdefault(j["stage"], []).append({
            "name": j["name"], "state": GL_STATE.get(j["status"], j["status"]),
            "runner": (j.get("runner") or {}).get("description"),
            "secs": j.get("duration") and int(j["duration"]) or secs(j.get("started_at"), j.get("finished_at")),
            "queued_since": gl_queued_since(j, now), "ready": j["status"] in GL_READY,
        })
    runs = []
    for r in pls:
        st = GL_STATE.get(r["status"], r["status"])
        runs.append({"state": st, "secs": secs(r.get("created_at"), None if st in ("running", "queued") else r.get("updated_at"))})
    return {
        "forge": forge, "project": path, "ref": pl["ref"],
        "state": GL_STATE.get(pl["status"], pl["status"]), "id": pl["id"],
        "updated": pl.get("updated_at"), "url": pl.get("web_url"),
        "stages": [{"name": k, "jobs": v} for k, v in stages.items()], "runs": runs,
    }


def poll_github(gh):
    h = {"Accept": "application/vnd.github+json"}
    if gh.get("token"):
        h["Authorization"] = f"Bearer {gh['token']}"
    out = {"pipelines": [], "runners": [], "errors": []}
    for repo in gh.get("repos", []):
        try:  # one broken repo is an error line, the others still show
            runners, pipelines = poll_github_repo(repo, h)
        except Exception as e:
            out["errors"].append(f"github: {repo}: {e}"[:160])
            continue
        out["runners"] += runners
        out["pipelines"] += pipelines
    return out


def gh_state(x):
    s = x["conclusion"] if x["status"] == "completed" else x["status"]
    return GH_STATE.get(s, s)


def gh_ref(run, repo):
    """The run's `head_branch` as the board's `ref`. A pull request from a fork carries the fork's branch
    name (a fork's `main` is head_branch "main"), so it reads owner:branch and never counts as this repo's
    main. A run without head_repository (deleted fork) is not trusted as this repo's branch either."""
    branch = run.get("head_branch")
    if "head_repository" not in run:
        return branch
    head = (run.get("head_repository") or {}).get("full_name") or ""
    own = (run.get("repository") or {}).get("full_name") or repo
    if head.lower() == own.lower():
        return branch
    return f"{head.split('/')[0] or 'fork'}:{branch}"


def gh_head_key(run):
    """A protected branch keeps one head per workflow (#2): a green docs or CodeQL run must not hide a red
    CI on the same branch. workflow_id is required in the run object and stays put when the workflow's
    `name:` changes; `name` may be null and two workflow files may share one."""
    return run.get("ref"), run.get("workflow_id")


def poll_github_repo(repo, h, now=None, branches=ALARM_BRANCHES):
    """Newest run of any branch plus the newest run of each workflow on each protected branch, like
    poll_gitlab_project. A protected branch absent from the page is queried with ?branch= while the repo is
    active. Requests per poll: runners, runs, jobs of the newest run, plus one per missing protected branch
    and one per other live head."""
    api = f"https://api.github.com/repos/{repo}"
    runners = [{"name": r["name"], "forge": "github", "online": r.get("status") == "online", "busy": r.get("busy")}
               for r in try_json(f"{api}/actions/runners?per_page=100", h, {}).get("runners", [])]
    runs = [{**x, "ref": gh_ref(x, repo)}
            for x in get_json(f"{api}/actions/runs?per_page={logic.DOTS}", h).get("workflow_runs", [])]
    if not runs:
        return runners, []
    now = time.time() if now is None else now
    newest = logic.parse_ts(runs[0].get("updated_at"))
    extra = []
    if newest is None or now - newest <= ALARM_MAX_AGE:
        for b in logic.missing_branches(runs, branches):
            got = get_json(f"{api}/actions/runs?branch={urllib.parse.quote(b, safe='')}&per_page={logic.DOTS}",
                           h).get("workflow_runs", [])
            extra += [x for x in ({**x, "ref": gh_ref(x, repo)} for x in got) if x["ref"] == b]  # no fork runs
    every = runs + extra
    out = []
    for i, r in enumerate(logic.pick_heads(every, branches, key=gh_head_key)):
        hist = runs if i == 0 else [x for x in every if gh_head_key(x) == gh_head_key(r)]
        live = gh_state(r) in ("running", "queued")
        out.append(github_run(repo, h, r, hist, fetch_jobs=(i == 0 or live)))
    return runners, out


def github_run(repo, h, r, runs, fetch_jobs=True):
    jobs = get_json(r["jobs_url"] + "?per_page=50", h).get("jobs", []) if fetch_jobs else []
    hist = []
    for x in runs:
        xs = gh_state(x)
        hist.append({"state": xs, "secs": secs(x.get("run_started_at"), None if xs in ("running", "queued") else x.get("updated_at"))})
    return {
            "forge": "github", "project": repo, "ref": r["ref"], "state": gh_state(r),
            "id": r["id"], "updated": r.get("updated_at"), "url": r.get("html_url"), "workflow": r.get("name"),
            "stages": [{"name": r.get("name") or "jobs", "jobs": [{
                "name": j["name"],
                "state": GH_STATE.get(j["conclusion"] if j["status"] == "completed" else j["status"], j["status"]),
                "runner": j.get("runner_name"), "secs": secs(j.get("started_at"), j.get("completed_at")),
                "queued_since": j.get("created_at"), "ready": j["status"] in GH_READY,  # created = ready, see GH_READY
            } for j in jobs]}],
            "runs": hist,
    }


def poll_runner(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            text = r.read().decode()
    except Exception as e:  # runner down is a state, not a crash
        return {"up": False, "error": str(e)[:120]}
    running = 0
    for m in re.finditer(r'^gitlab_runner_jobs\{([^}]*)\}\s+([0-9.e+]+)$', text, re.M):
        if 'state="idle"' not in m.group(1):
            running += float(m.group(2))
    return {"up": True, "running": int(running)}


CLK_TCK = os.sysconf("SC_CLK_TCK")
CORES = os.cpu_count() or 1


def read_cpu(proc=Path("/proc")):
    """Cumulative CPU counters, one of:

    ("system", busy, total) jiffies from /proc/stat, on a Linux computer or VPS;
    ("own", ticks, None) summed over this user's processes (Termux + proot + jobs), on Android,
    which blocks /proc/stat and /proc/loadavg. Each process counts its own time plus the time of
    children it already reaped, so a CI job that started and ended between two readings still counts.
    """
    try:
        f = (proc / "stat").read_text().splitlines()[0].split()
        if f[0] == "cpu":
            v = [int(x) for x in f[1:9]]  # user nice system idle iowait irq softirq steal (guest is inside user)
            total = sum(v)
            return ("system", total - v[3] - v[4], total)
    except (OSError, ValueError, IndexError):
        pass
    ticks = 0
    for st in proc.glob("[0-9]*/stat"):
        try:
            f = st.read_text().rsplit(")", 1)[1].split()
            ticks += int(f[11]) + int(f[12]) + int(f[13]) + int(f[14])  # utime stime cutime cstime
        except (OSError, ValueError, IndexError):
            continue
    return ("own", ticks, None)


def cpu_pct(prev, cur):
    """% of all cores between two (time, read_cpu()) readings; None when they can't be compared."""
    if not prev or prev[1][0] != cur[1][0]:
        return None
    (t0, (kind, b0, n0)), (t1, (_, b1, n1)) = prev, cur
    if b1 < b0:  # a process with its counted time exited
        return None
    if kind == "system":
        if n1 <= n0:
            return None
        pct = 100 * (b1 - b0) / (n1 - n0)
    else:
        if t1 <= t0:
            return None
        pct = 100 * (b1 - b0) / CLK_TCK / (t1 - t0) / CORES
    return round(min(100, max(0, pct)))


class CpuMeter:
    """Two views of the same counters: live (since the last poll, shown on the board) and the window
    average since the last sample the store kept (drawn on the 24 h chart)."""

    def __init__(self, read=read_cpu, clock=time.time):
        self.read, self.clock = read, clock
        self.last = self.window = None

    def sample(self):
        cur = (self.clock(), self.read())
        live, avg = cpu_pct(self.last, cur), cpu_pct(self.window, cur)
        self.last = cur
        if self.window is None:
            self.window = cur
        return live, avg

    def close_window(self):
        self.window = self.last


CPU = CpuMeter()


def poll_device():
    d = {}
    try:
        b = json.loads(subprocess.run(["termux-battery-status"], capture_output=True, text=True, timeout=10).stdout)
        d.update(battery=b.get("percentage"), plugged=b.get("plugged") != "UNPLUGGED",
                 charging=b.get("status"), temp=b.get("temperature"))
    except Exception as e:
        d["battery_error"] = str(e)[:80]
    d["cpu_pct"], d["cpu_avg"] = CPU.sample()
    try:
        mem = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l)
        tot = int(mem["MemTotal"].split()[0]); av = int(mem["MemAvailable"].split()[0])
        d["mem_used_pct"] = round(100 * (tot - av) / tot)
    except Exception:
        pass
    d["cores"] = os.cpu_count()
    return d


GH_RESULT = {"Succeeded": "ok", "Failed": "failed", "Canceled": "canceled", "Skipped": "skipped"}
_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)Z: (?:Running job: (.+)|Job (.+) completed with result: (\w+))$")


GH_RUN_RESULT = {"Succeeded": "success", "Failed": "failed", "Canceled": "canceled"}  # else "unknown"


def read_local_gh(logs):
    """Every job in the tail of each local GitHub runner log: {repo: [job, ...]}, oldest first. A log
    that can't be read is left out (no observation). Times are ISO strings from the log: UTC, to the
    second."""
    out = {}
    for repo, path in logs.items():
        try:
            lines = Path(os.path.expanduser(path)).read_text(errors="replace").splitlines()[-200:]
        except OSError:
            continue
        jobs, job = [], None
        for line in lines:
            m = _LOG_LINE.match(line.strip())
            if not m:
                continue
            ts = m.group(1).replace(" ", "T")
            if m.group(2):
                job = {"name": m.group(2), "state": "running", "start": ts, "end": None, "result": None}
                jobs.append(job)
            elif job and m.group(3) == job["name"]:
                job.update(state=GH_RESULT.get(m.group(4), m.group(4).lower()), end=ts,
                           result=GH_RUN_RESULT.get(m.group(4), "unknown"))
        out[repo] = jobs
    return out


def poll_local_gh(logs, runner_name, jobs=None):
    """Last job of each local GitHub runner, read from its log (no token needed). jobs: what
    read_local_gh already returned for these logs."""
    out = []
    for repo, js in (read_local_gh(logs) if jobs is None else jobs).items():
        if not js:
            continue
        job = js[-1]
        out.append({
            "forge": "github", "project": repo, "ref": "this device", "state": job["state"],
            "id": job["start"], "updated": job["end"] or job["start"],
            "stages": [{"name": job["name"], "jobs": [{
                "name": job["name"], "state": job["state"], "runner": runner_name,
                "secs": secs(job["start"], job["end"]),
            }]}],
        })
    return out


def demo_state():
    """Sample data (no config file), in the same raw shape the loop builds. Every name here is fake."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ago = lambda s: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - s))
    def job(n, s, sec, r=DEFAULT_RUNNER_NAME, q=None, ready=None):
        return {"name": n, "state": s, "secs": sec, "runner": r, "queued_since": q,
                "ready": s == "queued" if ready is None else ready}
    def runs(head, n_ok=17, fails=(5, 11), base=180):
        rs = [head]
        for i in range(n_ok + len(fails)):
            rs.append({"state": "failed" if i in fails else "ok", "secs": base + (i * 7) % 40})
        return rs
    gl = "gitlab.example.com"
    return {
        "demo": True, "errors": [],
        "pipelines": [
            {"forge": gl, "project": "acme/web-app", "ref": "staging", "state": "running", "id": 812, "updated": now,
             "stages": [{"name": "lint", "jobs": [job("eslint", "ok", 41), job("typecheck", "ok", 63)]},
                        {"name": "test", "jobs": [job("vitest", "running", 128), job("pytest", "queued", None, None, ago(240))]},
                        {"name": "e2e", "jobs": [job("playwright", "queued", None, None, ago(300), ready=False)]},
                        {"name": "deploy", "jobs": [job("staging", "manual", None, None)]}],
             "runs": runs({"state": "running", "secs": 470}, base=200)},
            {"forge": "github", "project": "acme/api", "ref": "staging", "state": "ok", "id": 1, "updated": now,
             "workflow": "ci", "stages": [{"name": "ci", "jobs": [job("guards", "ok", 52, "build-box"), job("unit", "ok", 211, "build-box"), job("e2e", "ok", 340, "build-box")]}],
             "runs": runs({"state": "ok", "secs": 290}, base=300)},
            {"forge": gl, "project": "acme/docs-site", "ref": "main", "state": "failed", "id": 77, "updated": now,
             "stages": [{"name": "build", "jobs": [job("image", "ok", 190, "cloud-runner-1")]},
                        {"name": "test", "jobs": [job("links", "failed", 74, "cloud-runner-1")]}],
             "runs": runs({"state": "failed", "secs": 264}, fails=(0, 1))},
            {"forge": "github", "project": "acme/mobile", "ref": "main", "state": "ok", "id": 2, "updated": now,
             "workflow": "android", "stages": [{"name": "android", "jobs": [job("gradle", "ok", 612, "build-box")]}],
             "runs": runs({"state": "ok", "secs": 612}, base=600, fails=())},
        ],
        "reported_runners": [
            {"name": DEFAULT_RUNNER_NAME, "forge": gl, "online": True, "busy": None},
            {"name": DEFAULT_RUNNER_NAME, "forge": "github", "online": True, "busy": True},
            {"name": "build-box", "forge": "github", "online": True, "busy": False},
            {"name": "cloud-runner-1", "forge": gl, "online": False, "busy": None},
        ],
        "device": None,
        "runner": {"configured": True, "up": True, "running": 1, "name": DEFAULT_RUNNER_NAME},
    }


def vibrate():
    try:
        subprocess.run(["termux-vibrate", "-d", "600"], capture_output=True, timeout=5)
    except Exception:
        pass


def build_state(raw, store, now, vibrate):
    """Combines poller output with the logic and persistent state; only public keys go out."""
    pipelines = []
    for p in raw.get("pipelines", []):
        runs = p.get("runs") or []
        p = {k: v for k, v in p.items() if k != "runs"}
        p["trend"] = logic.trend(runs, now)
        p["secs"] = runs[0].get("secs") if runs else None
        pipelines.append(p)
    pipelines.sort(key=lambda p: logic.parse_ts(p.get("updated")) or 0, reverse=True)  # real time across timezones, not string order

    fresh = logic.new_failures(pipelines, store.seen_failures, ALARM_BRANCHES, now, ALARM_MAX_AGE)
    if fresh:
        if store.initialized:
            vibrate()
        store.seen_failures.update(f["key"] for f in fresh)
    red = logic.new_failures(pipelines, set(), ALARM_BRANCHES, now, ALARM_MAX_AGE)

    device = dict(raw.get("device") or {})
    cpu_avg = device.pop("cpu_avg", None)  # internal: the chart gets it through device_history
    if device and store.add_device_sample(now, device.get("temp"), device.get("battery"),
                                          cpu=cpu_avg, mem=device.get("mem_used_pct")):
        CPU.close_window()
    if not raw.get("demo"):  # sample mode never writes runs into the real state file
        track_runs(raw, store, now)
    return {
        "ok": True, "demo": bool(raw.get("demo")), "updated": int(now), "errors": list(raw.get("errors", [])),
        "pipelines": pipelines, "runner": raw.get("runner", {}), "device": device,
        "fleet": logic.merge_fleet(raw.get("reported_runners", []), pipelines),
        "queue": logic.queue_summary(pipelines, now),
        "device_history": list(store.device),
        "device_runs": store.device_runs(),
        "alarm": {"active": bool(red), "items": red},
    }


def track_runs(raw, store, now):
    """Feeds this poll's view of the jobs on this device into the run history. A source missing from
    raw (not configured, or collect failed) is no observation: its open runs are left to settle."""
    store.settle(now, max(STALE, 3 * POLL))
    for repo, jobs in (raw.get("local_gh") or {}).items():
        store.record_jobs("github", repo, [
            {"job": j["name"], "start": logic.parse_ts(j["start"]), "end": logic.parse_ts(j["end"]),
             "result": j["result"]} for j in jobs], now)
    runner = raw.get("runner") or {}
    if runner.get("configured"):
        store.observe_busy("gitlab", now, runner.get("running") if runner.get("up") else None)


def gitlab_entry_problem(inst):
    """Why a gitlab[] entry can't be polled, or None. A bad entry is skipped with one error line;
    it must never take the rest of the board down."""
    if not isinstance(inst, dict):
        return "entry is not an object"
    missing = [k for k in ("url", "token") if not isinstance(inst.get(k), str) or not inst.get(k)]
    if missing:
        return f"missing {' and '.join(missing)}"
    return gitlab_url_problem(inst["url"])


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def gitlab_url_problem(url):
    """The token goes out with every request: https only, plain http only to this device. The host is
    parsed, not prefix-matched, so http://127.0.0.1:1@host and http://localhost.host are not loopback;
    and a plain-http URL with "@" in its authority is refused outright, since URL parsers disagree on
    where its host starts."""
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname
    except ValueError:
        return "url is not a valid URL"
    if u.scheme == "https" and host:
        return None
    if u.scheme == "http" and host in LOOPBACK_HOSTS and "@" not in u.netloc:
        return None
    return "url must start with https:// (plain http only for 127.0.0.1, localhost or [::1])"


def gitlab_entry_label(inst, i):
    """A label for error lines that never indexes a key that may be absent."""
    if isinstance(inst, dict):
        return str(inst.get("name") or inst.get("url") or f"gitlab[{i}]")
    return f"gitlab[{i}]"


def collect(cfg):
    """Fetches everything in one pass. A failing instance is one error line; a failing project or
    repo is one line with its name and the rest of the forge still shows. The footer gets at most
    MAX_ERRORS lines; error_log keeps the full list for board.log."""
    raw = {"demo": False, "errors": [], "pipelines": [], "reported_runners": []}
    errors = []
    entries = cfg.get("gitlab") or []
    if not isinstance(entries, list):
        errors.append("config: gitlab must be a list of objects")
        entries = []
    for i, inst in enumerate(entries):
        problem = gitlab_entry_problem(inst)
        if problem:
            label = gitlab_entry_label(inst, i)
            where = f"gitlab[{i}]" if label == f"gitlab[{i}]" else f"gitlab[{i}] ({label})"
            errors.append(f"config: {where}: {problem}, entry skipped"[:160])
            continue
        try:
            got = poll_gitlab(inst)
        except Exception as e:
            errors.append(f"{gitlab_entry_label(inst, i)}: {e}"[:160])
            continue
        raw["pipelines"] += got["pipelines"]; raw["reported_runners"] += got["runners"]; errors += got["errors"]
    runner_name = cfg.get("runner_name") or DEFAULT_RUNNER_NAME
    local_gh = read_local_gh(cfg.get("gh_runner_logs") or {})  # this device's run history, with or without a token
    raw["local_gh"] = local_gh
    if cfg.get("github"):
        try:
            got = poll_github(cfg["github"])
            raw["pipelines"] += got["pipelines"]; raw["reported_runners"] += got["runners"]; errors += got["errors"]
        except Exception as e:
            errors.append(f"github: {e}"[:160])
    else:  # no GitHub token: at least show what this device's runners did
        raw["pipelines"] += poll_local_gh(cfg.get("gh_runner_logs") or {}, runner_name, local_gh)
    metrics = cfg.get("runner_metrics")
    raw["runner"] = {**poll_runner(metrics), "configured": True} if metrics else {"configured": False}
    raw["runner"]["name"] = runner_name
    raw["error_log"] = errors
    raw["errors"] = cap_errors(errors)
    return raw


def cycle(store, cfg, now):
    """One poll: never raises. A crash in collect becomes an error line plus a traceback in the log."""
    try:
        raw = demo_state() if cfg is None else collect(cfg)
    except Exception as e:
        log.exception("collect failed")
        raw = {"demo": False, "errors": [f"board: {type(e).__name__}: {e}"[:160]], "pipelines": []}
    raw["device"] = poll_device()
    snap = build_state(raw, store, now, vibrate)
    try:
        store.save()
    except OSError as e:
        snap["errors"].append(f"state: {e}"[:160])
    extra = snap["errors"][len(raw.get("errors", [])):]  # added after collect (state file)
    log_errors(raw.get("error_log", raw.get("errors", [])) + extra)
    return snap


def loop():
    store = Store(STATE_FILE)
    store.load()
    while True:
        try:
            snap = cycle(store, load_config(), time.time())
        except Exception as e:  # bad config.json or a bug in build_state: keep the last board, say why
            log.exception("cycle failed")
            snap = {**state, "errors": [f"board: {type(e).__name__}: {e}"[:160]]}
        with lock:
            state.clear()
            state.update(snap)
        time.sleep(POLL)


def ui_page():
    """index.html with the version embedded; the page reloads itself when the version changes."""
    html = (HERE / "index.html").read_bytes()
    ver = hashlib.sha1(html).hexdigest()[:10]
    return html.replace(b"__UI_VERSION__", ver.encode()), ver


def logo_svg():
    """The top-left logo: assets/logo.svg (or MINIRUNNER_LOGO). Falls back to the home-screen icon."""
    try:
        return LOGO_FILE.read_bytes()
    except OSError:
        return (HERE / "icon.svg").read_bytes()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/state"):
            with lock:
                body = json.dumps({**state, "ui_version": ui_page()[1]}).encode()
            ctype = "application/json"
        elif self.path == "/manifest.json":
            body = json.dumps({"name": "Mini Runner", "short_name": "Mini Runner", "start_url": "/",
                               "display": "fullscreen", "orientation": "landscape",
                               "background_color": "#1b1e22", "theme_color": "#1b1e22",
                               "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]}).encode()
            ctype = "application/manifest+json"
        elif self.path == "/icon.svg":
            body = (HERE / "icon.svg").read_bytes()
            ctype = "image/svg+xml"
        elif self.path == "/logo.svg":
            body = logo_svg()
            ctype = "image/svg+xml"
        elif self.path in ("/", "/index.html"):
            body = ui_page()[0]
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    setup_logging(LOG_FILE)
    log.info("board starting on 127.0.0.1:%s", PORT)  # loopback only, on purpose: the board is never exposed
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
