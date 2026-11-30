"""Pure board logic: no network, no files, testable."""
import datetime as dt
import statistics

DOTS = 20
MIN_SAMPLES = 5
SLOW_FACTOR = 2
STATUS_ORDER = {"offline": 0, "busy": 1, "idle": 2}


def parse_ts(s):
    """ISO 8601 (with Z or offset) -> epoch; None if empty or invalid."""
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


def trend(runs, now):
    """runs from newest to oldest, each {"state", "secs"}."""
    recent = runs[:DOTS]
    oks = [r["secs"] for r in runs if r.get("state") == "ok" and r.get("secs") is not None]
    median = int(statistics.median(oks)) if len(oks) >= MIN_SAMPLES else None
    head = runs[0] if runs else {}
    slow = bool(median and head.get("state") == "running" and (head.get("secs") or 0) > SLOW_FACTOR * median)
    return {"dots": [r.get("state") for r in reversed(recent)], "median_secs": median, "slow": slow}


def _jobs(pipelines):
    for p in pipelines:
        for sg in p.get("stages", []):
            for j in sg.get("jobs", []):
                yield p, j


def waiting_for_runner(j):
    """A "queued" job a runner could take now. `ready` comes from the pollers (see server.GL_READY);
    a job without the key (older shapes, local logs) counts as ready."""
    return j.get("state") == "queued" and j.get("ready", True) is not False


def queue_summary(pipelines, now):
    """The real queue: only jobs ready for a runner, aged from when they became ready (queued_since)."""
    ready = [j for _, j in _jobs(pipelines) if waiting_for_runner(j)]
    # max(0): GitLab queued_since is taken at fetch time, a little after the cycle's now
    ages = [max(0, int(now - t)) for t in (parse_ts(j.get("queued_since")) for j in ready) if t is not None]
    return {"count": len(ready), "oldest_secs": max(ages) if ages else None}


def merge_fleet(reported, pipelines):
    rows = {}
    for r in reported:
        row = rows.setdefault(r["name"], {"name": r["name"], "forges": set(), "online": True, "busy": False})
        row["forges"].add(r.get("forge"))
        row["online"] = row["online"] and r.get("online", True)
        row["busy"] = row["busy"] or bool(r.get("busy"))
    running = {}
    for p, j in _jobs(pipelines):
        name = j.get("runner")
        if not name:
            continue
        if name not in rows:
            rows[name] = {"name": name, "forges": {p.get("forge")}, "online": True, "busy": False}
        if j.get("state") == "running":
            running.setdefault(name, j.get("name"))
    out = []
    for name, row in rows.items():
        job = running.get(name)
        status = "offline" if not row["online"] else "busy" if (job or row["busy"]) else "idle"
        out.append({"name": name, "forges": sorted(f for f in row["forges"] if f), "status": status, "job": job})
    return sorted(out, key=lambda r: (STATUS_ORDER[r["status"]], r["name"]))


def new_failures(pipelines, seen, branches=("main", "staging"), now=None, max_age=None):
    """Unseen failures on protected branches. With now+max_age, a failure older than the
    window is skipped (an abandoned project doesn't keep the alarm on forever); undated counts."""
    out = []
    for p in pipelines:
        key = f"{p.get('forge')}:{p.get('project')}:{p.get('id')}"
        if max_age is not None and now is not None:
            t = parse_ts(p.get("updated"))
            if t is not None and now - t > max_age:
                continue
        if p.get("state") == "failed" and p.get("ref") in branches and key not in seen:
            out.append({"key": key, "project": p.get("project"), "ref": p.get("ref")})
    return out


def pick_heads(pls, branches=("main", "staging"), key=lambda p: p.get("ref")):
    """pls newest first: the newest run of any branch plus the newest of each protected branch,
    so a feature push never hides a red staging. Deduplicated by id, newest first. `key` splits a
    protected branch further: GitHub passes (ref, workflow) so each workflow keeps its own head."""
    out, seen_ids, seen_keys = [], set(), set()
    for i, p in enumerate(pls):
        if p.get("id") in seen_ids:
            continue
        k = key(p)
        if i == 0 or (p.get("ref") in branches and k not in seen_keys):
            out.append(p)
            seen_ids.add(p.get("id"))
            seen_keys.add(k)
    return out


def missing_branches(pls, branches=("main", "staging")):
    """Protected branches with no run in the fetched page (they need a query by ref)."""
    refs = {p.get("ref") for p in pls}
    return [b for b in branches if b not in refs]
