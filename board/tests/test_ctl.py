"""Control scripts: one copy at a time (pidfile + lock) and stop kills the whole process group.

The real programs (python3 server.py, proot-distro) are replaced by small shell fakes that keep the same
command line markers the scripts look for ("server.py", "proot") and spawn a child that ignores SIGTERM,
so only a process-group KILL can take it down.
"""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
FAKE = """#!/bin/sh
echo "$$ ppid=$PPID $0 $*" >> "$MINIRUNNER_RUN/copies"
sh -c 'trap "" TERM; sleep 300' &
echo $! >> "$MINIRUNNER_RUN/children"
wait
"""

# A nohup stand-in that stretches the moment inside execve when /proc/<pid>/cmdline reads empty: it shows its
# command line for 0.15 s, blanks its own argument area (arg_start/arg_end, fields 48 and 49 of
# /proc/self/stat) for 0.6 s, then execs the program, as nohup does.
SLOW_EXEC_NOHUP = """#!/usr/bin/env python3
import ctypes, os, signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
time.sleep(0.15)
f = open("/proc/self/stat").read().rsplit(")", 1)[1].split()
ctypes.memset(int(f[45]), 0, int(f[46]) - int(f[45]))
time.sleep(0.6)
os.execvp(sys.argv[1], sys.argv[1:])
"""


def alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def start_time(pid):
    """field 22 of /proc/<pid>/stat, what the control scripts record next to the lock holder's pid."""
    stat = Path(f"/proc/{pid}/stat").read_text()
    return int(stat.rsplit(")", 1)[1].split()[19])


def procs_with(marker, tag):
    """pids whose command line holds both the marker and this test's temp dir."""
    out = []
    for d in Path("/proc").glob("[0-9]*"):
        try:
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if marker in cmd and tag in cmd and alive(int(d.name)):
            out.append(int(d.name))
    return out


def proc_line(pid):
    """pid, ppid, process group, state and command line of a process, for a failure dump."""
    try:
        f = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return f"{pid}: gone"
    return f"{pid}: ppid={f[1]} pgid={f[2]} state={f[0]} start={f[19]} cmd={cmd.strip()!r}"


def copies_running(marker, tag):
    """the copies among procs_with(): a match whose parent is itself a match is that copy's own fork that has
    not exec'd yet (it still shows the parent's command line), not a second copy."""
    pids = procs_with(marker, tag)
    out = []
    for pid in pids:
        try:
            ppid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except OSError:
            continue
        if ppid not in pids:
            out.append(pid)
    return out


@unittest.skipUnless(Path("/proc/self/cmdline").exists() and shutil.which("setsid"), "needs Linux /proc and setsid")
class CtlBase(unittest.TestCase):
    script = None
    marker = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-ctl-"))
        self.run_dir = self.tmp / "run"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name in ("fake-python", "proot-distro"):
            (bin_dir / name).write_text(FAKE)
            (bin_dir / name).chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.tmp), "MINIRUNNER_HOME": str(self.tmp),
                    "MINIRUNNER_RUN": str(self.run_dir), "MINIRUNNER_PYTHON": str(bin_dir / "fake-python"),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "GH_RUNNER_IDS": "app api"}
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.ctl("stop")
        for pid in procs_with(str(self.tmp), str(self.tmp)) + self.children():
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ctl(self, *args):
        return subprocess.run(["sh", str(REPO / self.script), *args], env=self.env, capture_output=True,
                              text=True, timeout=60)

    def children(self):
        f = self.run_dir / "children"
        return [int(x) for x in f.read_text().split()] if f.exists() else []

    def wait_for(self, cond, secs=5):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return cond()


class BoardCtl(CtlBase):
    script = "board/board-ctl.sh"
    marker = "server.py"
    copies = 1
    lock_name = "board.lock"

    @property
    def lock(self):
        return self.run_dir / self.lock_name

    def make_lock(self, pid_line=None, age=0):
        """a lock left by another call: pid_line None is a lock without a pid file (or an old-format one)."""
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.lock.mkdir()
        self.addCleanup(shutil.rmtree, self.lock, True)
        if pid_line is not None:
            (self.lock / "pid").write_text(pid_line + "\n")
        then = time.time() - age
        os.utime(self.lock, (then, then))

    def holder(self):
        """a live process standing in for a call that holds the lock; returns its pid line."""
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p, f"{p.pid} {start_time(p.pid)}"

    def waiting_start(self):
        """a start that has to wait for the lock: after 2 s it must still be waiting, with nothing started."""
        p = subprocess.Popen(["sh", str(REPO / self.script), "start"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        time.sleep(2)
        self.assertIsNone(p.poll(), "start did not wait for the lock")
        self.assertEqual(self.children(), [], "started while another call held the lock")
        return p

    def assert_started(self, out):
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.wait_for(lambda: len(self.children()) == self.copies))
        self.assertFalse(self.lock.exists(), "lock left behind")

    def test_live_holder_keeps_the_lock_past_a_minute(self):
        proc, line = self.holder()
        self.make_lock(line, age=3600)  # a restart that has been running for an hour
        p = self.waiting_start()
        self.assertEqual((self.lock / "pid").read_text(), line + "\n")
        proc.kill()  # the holder dies without releasing (left unreaped: a zombie holds nothing)
        out, err = p.communicate(timeout=30)
        self.assert_started(subprocess.CompletedProcess(p.args, p.returncode, out, err))

    def test_dead_holder_lock_is_reclaimed(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.make_lock(f"{dead.pid} 1")
        self.assert_started(self.ctl("start"))

    def test_reused_pid_lock_is_reclaimed(self):
        _, line = self.holder()
        pid, start = line.split()
        self.make_lock(f"{pid} {int(start) + 1}")  # same pid, another process: the holder is gone
        self.assert_started(self.ctl("start"))

    def test_old_lock_without_pid_is_reclaimed(self):
        self.make_lock(age=15 * 60)
        self.assert_started(self.ctl("start"))

    def test_young_lock_without_pid_is_respected(self):
        self.make_lock()  # its holder may still be about to write the pid, or be an older version
        p = self.waiting_start()
        shutil.rmtree(self.lock)  # that holder releases it
        out, err = p.communicate(timeout=30)
        self.assert_started(subprocess.CompletedProcess(p.args, p.returncode, out, err))

    def test_leftover_reclaim_lock_is_removed(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.make_lock(f"{dead.pid} 1")
        reclaim = self.run_dir / (self.lock_name + ".reclaim")
        reclaim.mkdir()
        self.addCleanup(shutil.rmtree, reclaim, True)
        then = time.time() - 180
        os.utime(reclaim, (then, then))
        self.assert_started(self.ctl("start"))
        self.assertFalse(reclaim.exists())

    def test_concurrent_starts_over_a_stale_lock_run_one_copy(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.make_lock(f"{dead.pid} 1")
        self.test_concurrent_starts_run_one_copy()

    def test_concurrent_starts_with_a_mkdir_that_cannot_lose_run_one_copy(self):
        # uutils mkdir (Ubuntu 26.04) reports success to a call whose directory a concurrent call created a
        # moment before; this one always does: the pid file, created with noclobber, has to decide alone
        mkdir = self.tmp / "bin" / "mkdir"
        mkdir.write_text(f'#!/bin/sh\n{shutil.which("mkdir")} "$@" 2>/dev/null\nexit 0\n')
        mkdir.chmod(0o755)
        self.test_concurrent_starts_run_one_copy()

    def test_start_during_an_exec_runs_one_copy(self):
        # the second start comes while the first copy's command line reads empty: still running, not stale
        nohup = self.tmp / "bin" / "nohup"
        nohup.write_text(SLOW_EXEC_NOHUP)
        nohup.chmod(0o755)
        self.assertEqual(self.ctl("start").returncode, 0)
        time.sleep(0.3)
        out = self.ctl("start")
        self.assertNotIn("started", out.stdout)
        self.assertTrue(self.wait_for(lambda: len(self.children()) >= self.copies))
        time.sleep(0.3)
        self.assertEqual(len(self.children()), self.copies)

    def test_start_twice_runs_one_copy(self):
        self.assertEqual(self.ctl("start").returncode, 0)
        out = self.ctl("start")
        self.assertIn("already running", out.stdout)
        self.assertTrue(self.wait_for(lambda: len(self.children()) == self.copies))
        self.assertEqual(len(copies_running(self.marker, str(self.tmp))), self.copies)

    def test_concurrent_starts_run_one_copy(self):
        # Each call runs under sh -x with its output kept, so a failure shows what every call did: whether two
        # held the lock at once, one took the lock and judged the running copy dead, or one never took it.
        env = {**self.env, "PS4": "+ "}
        t0 = time.monotonic()
        calls = []
        for i in range(3):
            trace = (self.tmp / f"trace-{i}").open("w")
            self.addCleanup(trace.close)
            p = subprocess.Popen(["sh", "-x", str(REPO / self.script), "start"], env=env, stdout=trace,
                                 stderr=subprocess.STDOUT)
            calls.append({"p": p, "spawned": time.monotonic() - t0, "ended": None})
        while any(c["ended"] is None for c in calls) and time.monotonic() - t0 < 60:
            for c in calls:
                if c["ended"] is None and c["p"].poll() is not None:
                    c["ended"] = time.monotonic() - t0
            time.sleep(0.005)
        if not self.wait_for(lambda: len(self.children()) >= self.copies):
            self.fail(f"{len(self.children())} copies started, {self.copies} expected\n" + self.dump(calls))
        time.sleep(0.3)
        if len(self.children()) != self.copies or len(copies_running(self.marker, str(self.tmp))) != self.copies:
            self.fail(f"{len(self.children())} copies started, {self.copies} expected\n" + self.dump(calls))

    def dump(self, calls):
        """what the concurrent calls did and left behind, printed only when the test fails."""
        out = ["--- concurrent start evidence ---"]
        for i, c in enumerate(calls):
            out.append(f"== call {i}: pid={c['p'].pid} rc={c['p'].poll()} spawned={c['spawned']:.3f}s "
                       f"ended={c['ended'] if c['ended'] is None else round(c['ended'], 3)}s")
            out.append((self.tmp / f"trace-{i}").read_text(errors="replace").rstrip())
        for f in sorted(self.run_dir.glob("*.pid")):
            pid = f.read_text().strip()
            out.append(f"== pidfile {f.name}: {pid!r} -> {proc_line(pid) if pid.isdigit() else '-'}")
        out.append(f"== lock {self.lock.name}: " + (
            f"present, entries={sorted(x.name for x in self.lock.iterdir())}" if self.lock.is_dir() else "absent"))
        if (self.lock / "pid").exists():
            out.append(f"== lock pid file: {(self.lock / 'pid').read_text()!r}")
        for name in ("children", "copies"):
            f = self.run_dir / name
            out.append(f"== {name}:\n" + (f.read_text().rstrip() if f.exists() else "(none)"))
        for f in sorted(self.run_dir.glob("*.out")) + sorted(self.run_dir.glob("*.log")):
            out.append(f"== output of the copy, {f.name}:\n" + f.read_text(errors="replace").rstrip())
        status = subprocess.run(["sh", "-x", str(REPO / self.script), "status"], env={**self.env, "PS4": "+ "},
                                capture_output=True, text=True, timeout=60)
        out.append(f"== status now: rc={status.returncode}\n" + (status.stdout + status.stderr).rstrip())
        out.append("== processes of this test:")
        out += [proc_line(pid) for pid in sorted(procs_with(str(self.tmp), str(self.tmp)) + self.children())]
        return "\n".join(out)

    def test_stop_kills_the_process_group(self):
        self.ctl("start")
        self.assertTrue(self.wait_for(lambda: len(self.children()) == self.copies))
        kids = self.children()
        self.assertTrue(all(alive(k) for k in kids))
        self.assertEqual(self.ctl("stop").returncode, 0)
        self.assertTrue(self.wait_for(lambda: not any(alive(k) for k in kids)), "a child survived stop")
        self.assertEqual(copies_running(self.marker, str(self.tmp)), [])
        self.assertFalse(list(self.run_dir.glob("*.lock")), "lock left behind")

    def test_stale_pidfile_does_not_block_start(self):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        for name in ("board.pid", "runner.pid", "gh-app.pid", "gh-api.pid"):
            (self.run_dir / name).write_text(str(os.getpid()))  # alive, but not our process
        out = self.ctl("start")
        self.assertNotIn("already running", out.stdout)
        self.assertTrue(self.wait_for(lambda: len(self.children()) == self.copies))


class RunnerCtl(BoardCtl):
    script = "scripts/runner-ctl.sh"
    marker = "proot"
    copies = 1
    lock_name = "runner.lock"


class GhRunnersCtl(BoardCtl):
    script = "scripts/gh-runners-ctl.sh"
    marker = "proot"
    copies = 2
    lock_name = "gh-runners.lock"

    def test_empty_ids_is_a_no_op(self):
        self.env["GH_RUNNER_IDS"] = ""
        out = self.ctl("start")
        self.assertEqual(out.returncode, 0)
        self.assertIn("nothing to do", out.stdout)

    def assert_refused(self, out, entry):
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn(entry, out.stderr)
        self.assertIn("nothing done", out.stderr)
        time.sleep(0.3)
        self.assertEqual(self.children(), [], "a runner started despite a bad id")
        self.assertFalse(list(self.run_dir.glob("gh-*.pid")), "a pidfile was written")
        self.assertFalse(self.lock.exists(), "lock left behind")

    def test_bad_ids_are_refused_before_anything_starts(self):
        # a valid id first: it must not start either. A space separates ids, so it is never part of one.
        for bad in ("it's", "$(id)", "a'b", "x/y", "*", 'q"q'):
            with self.subTest(bad=bad):
                self.env["GH_RUNNER_IDS"] = f"app {bad} api"
                for cmd in ("start", "restart", "stop", "status"):
                    self.assert_refused(self.ctl(cmd), f'"{bad}"')

    def test_quote_in_runner_root_is_refused(self):
        self.env["GH_RUNNER_ROOT"] = "/root/it's"
        out = self.ctl("start")
        self.assertEqual(out.returncode, 2)
        self.assertIn("GH_RUNNER_ROOT", out.stderr)
        self.assertEqual(self.children(), [])

    def test_good_ids_are_accepted(self):
        self.env["GH_RUNNER_IDS"] = "web-app.v2_X api"
        out = self.ctl("start")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.wait_for(lambda: len(self.children()) == 2))
        self.assertTrue((self.run_dir / "gh-web-app.v2_X.pid").exists())


class LockSection(unittest.TestCase):
    """A later script copies this lock: the three copies must stay the same text."""

    def test_lock_section_is_the_same_in_every_script(self):
        sections = {}
        for script in ("board/board-ctl.sh", "scripts/runner-ctl.sh", "scripts/gh-runners-ctl.sh"):
            text = (REPO / script).read_text()
            start = text.index("# --- lock:")
            sections[script] = text[start:text.index("# --- end lock ---", start)]
        self.assertEqual(len(set(sections.values())), 1, list(sections))


del CtlBase

if __name__ == "__main__":
    unittest.main()
