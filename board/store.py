"""Persistent board state: failures already alarmed, 24 h of device samples (temperature, battery,
CPU and memory) and 24 h of the CI jobs this device ran.

Survives process restarts. Missing or corrupt file = start clean.
"""
import json
import math
import os
import tempfile
import time
from pathlib import Path

SAMPLE_EVERY = 300      # s between device samples
WINDOW = 86400          # s of device history
SEEN_CAP = 500          # seen failures kept (most recent)
RUNS_CAP = 200          # device runs kept (most recent start); the 24 h window applies first
STALE = 300             # s without a confirmation after which an open run ends at its last one
RESULTS = ("success", "failed", "canceled", "unknown")
RUN_KEYS = ("forge", "project", "job", "start", "end", "result", "approx")


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _str_or_none(x):
    return x is None or isinstance(x, str)


def _valid_run(r):
    """A run read back from disk: every field the code relies on, with the right type."""
    return (isinstance(r, dict) and isinstance(r.get("forge"), str) and isinstance(r.get("approx"), bool)
            and _str_or_none(r.get("project")) and _str_or_none(r.get("job")) and _str_or_none(r.get("result"))
            and _num(r.get("start")) and (_num(r.get("end")) if r.get("end") is not None else _num(r.get("seen"))))


def _load_run(r):
    run = {k: r.get(k) for k in RUN_KEYS}
    run["start"] = int(run["start"])
    if run["end"] is None:
        run["seen"] = int(r["seen"])
    else:
        run["end"] = int(run["end"])
    return run


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.seen_failures = set()
        self.device = []
        self.runs = []
        self.initialized = False
        self._seen_t = {}

    def load(self):
        self.initialized = self.path.exists()
        try:
            data = json.loads(self.path.read_text())
            seen = data.get("seen_failures", [])
            self._seen_t = {k: t for k, t in seen} if seen and isinstance(seen[0], list) else {k: 0 for k in seen}
            self.seen_failures = set(self._seen_t)
            self.device = [d for d in data.get("device", []) if isinstance(d, dict) and "t" in d]
            self.runs = [_load_run(r) for r in data.get("runs", []) if _valid_run(r)][-RUNS_CAP:]
        except (OSError, ValueError, TypeError, AttributeError):
            # corrupt counts as first run: don't vibrate for failures that already exist
            self.seen_failures, self._seen_t, self.device, self.runs = set(), {}, [], []
            self.initialized = False

    def save(self):
        now = time.time()
        for k in self.seen_failures:
            self._seen_t.setdefault(k, now)
        self._seen_t = {k: t for k, t in self._seen_t.items() if k in self.seen_failures}
        keep = sorted(self._seen_t.items(), key=lambda kv: (kv[1], kv[0]))[-SEEN_CAP:]
        self._seen_t = dict(keep)
        self.seen_failures = set(self._seen_t)
        data = {"seen_failures": [list(kv) for kv in keep], "device": self.device, "runs": self.runs}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".board-state.")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)
        self.initialized = True

    def add_device_sample(self, t, temp, battery, cpu=None, mem=None):
        """Keeps one sample per SAMPLE_EVERY seconds for WINDOW seconds. True when this one was kept.

        cpu is the average % of all cores since the previous kept sample; mem is % used at time t.
        Samples written before cpu and mem existed have no such keys.
        """
        if self.device and t - self.device[-1]["t"] < SAMPLE_EVERY:
            return False
        self.device.append({"t": int(t), "temp": temp, "battery": battery, "cpu": cpu, "mem": mem})
        self.device = [d for d in self.device if d["t"] >= t - WINDOW]
        return True

    # Jobs this device ran. Each run: forge, project, job, start, end (None while open), result
    # (success/failed/canceled/unknown; None when the source never reports one), approx (True when
    # start and end are only known to the poll interval). Open runs also keep "seen", the last poll
    # that confirmed them, which never leaves the store. A source that knows each job (a runner log)
    # goes through record_jobs; one that only knows busy or idle (a metrics count) through
    # observe_busy. A new source picks one of the two with its own forge name.

    def record_jobs(self, forge, project, jobs, now):
        """Exact jobs read from one runner's log, oldest first: [{"job", "start", "end", "result"}],
        times in epoch seconds. The log is the authority for these jobs, so each call replaces what
        is stored for them; a job seen again on the next poll is updated, never duplicated.

        A runner runs one job at a time: a job left open by a newer start ended at that start, with
        result unknown. An open run of this project that is no longer in the log (the runner was
        restarted and its log truncated) ends at the next start in the log, or else at its last
        confirmation, also unknown.
        """
        jobs = sorted((dict(j) for j in jobs if _num(j.get("start"))), key=lambda j: j["start"])
        for i, j in enumerate(jobs):
            if j.get("end") is None and i + 1 < len(jobs):
                j["end"], j["result"] = jobs[i + 1]["start"], "unknown"
        index = {(r["forge"], r["project"], r["job"], r["start"]): r for r in self.runs}
        keys = set()
        for j in jobs:
            key = (forge, project, j.get("job"), int(j["start"]))
            keys.add(key)
            r = index.get(key)
            if r is None:
                r = {"forge": forge, "project": project, "job": j.get("job"), "start": int(j["start"]),
                     "approx": False}
                self.runs.append(r)
                index[key] = r
            result = j.get("result") if j.get("result") in RESULTS else "unknown"
            self._set_end(r, j.get("end"), result, now)
        starts = [j["start"] for j in jobs]
        for r in self.runs:
            if (r["forge"], r["project"]) != (forge, project) or r["approx"] or r["end"] is not None:
                continue
            if (r["forge"], r["project"], r["job"], r["start"]) in keys:
                continue
            later = [t for t in starts if t > r["start"]]
            self._set_end(r, min(later) if later else r["seen"], "unknown", now)
        self._prune(now)

    def observe_busy(self, forge, now, running):
        """One poll of a source that only counts running jobs. running: a number, or None when the
        source could not be read (no observation: an open span is neither confirmed nor closed).

        A span starts at the first poll that sees jobs running and ends at the first that sees none,
        so both ends are only as precise as the poll interval (approx). Jobs that start and end
        between two polls are not seen. Concurrent jobs and back-to-back jobs share one span: a
        count says how busy the runner was, not which job ran.
        """
        if running is None:
            return
        open_ = next((r for r in self.runs if r["forge"] == forge and r["approx"] and r["end"] is None), None)
        if running > 0 and open_ is None:
            self.runs.append({"forge": forge, "project": None, "job": None, "start": int(now), "end": None,
                              "result": None, "approx": True, "seen": int(now)})
        elif running > 0:
            open_["seen"] = int(now)
        elif open_ is not None:
            self._set_end(open_, now, None, now)
        self._prune(now)

    def settle(self, now, stale=STALE):
        """Ends every open run not confirmed for more than stale seconds at its last confirmation:
        the board was stopped or the source unreadable, and nothing says the job kept going. A
        restart shorter than stale leaves a running job's run open; a longer one closes it, and the
        next poll that sees the job still running opens a new one (a runner log then puts the same
        job back as it was, since the log is the authority)."""
        for r in self.runs:
            if r["end"] is None and now - r["seen"] > stale:
                self._set_end(r, r["seen"], "unknown" if not r["approx"] else None, now)
        self._prune(now)

    def device_runs(self):
        """The runs for /api/state, oldest first, without internal fields."""
        return [{k: r.get(k) for k in RUN_KEYS} for r in self.runs]

    @staticmethod
    def _set_end(r, end, result, now):
        if end is None:
            r.update(end=None, result=None, seen=int(now))
        else:
            r.update(end=int(end), result=result)
            r.pop("seen", None)

    def _prune(self, now):
        keep = [r for r in self.runs if (r["end"] if r["end"] is not None else r["seen"]) >= now - WINDOW]
        keep.sort(key=lambda r: r["start"])
        self.runs = keep[-RUNS_CAP:]
