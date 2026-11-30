"""Pollers and the server loop, with the network replaced by a fake keyed by URL."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import logic  # noqa: E402
import server  # noqa: E402
from store import Store  # noqa: E402

NOW_ISO = "2026-11-26T12:00:00Z"


class FakeNet:
    """Replaces server.get_json: the first matching substring wins; Exception values are raised."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, headers, timeout=15):
        self.calls.append(url)
        for needle, value in self.routes:
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)


def gl_pl(id_, ref, status, updated=NOW_ISO):
    return {"id": id_, "ref": ref, "status": status, "created_at": updated, "updated_at": updated,
            "web_url": f"https://gl/p/{id_}"}


class PatchNet(unittest.TestCase):
    def use(self, routes):
        net = FakeNet(routes)
        orig = server.get_json
        server.get_json = net
        self.addCleanup(setattr, server, "get_json", orig)
        return net


class GitlabProtectedBranches(PatchNet):
    """(a) a feature push must not hide the last pipeline of main/staging."""

    def test_staging_in_fetched_list_comes_along(self):
        self.use([("/pipelines?per_page", [gl_pl(30, "feat/x", "success"), gl_pl(29, "feat/x", "success"),
                                           gl_pl(28, "staging", "failed"), gl_pl(27, "main", "success")]),
                  ("/jobs", [])])
        got = server.poll_gitlab_project("https://gl/api/v4", {}, "gl", "o/p")
        refs = {p["ref"]: p["state"] for p in got["pipelines"]}
        self.assertEqual(refs, {"feat/x": "ok", "staging": "failed", "main": "ok"})
        staging = next(p for p in got["pipelines"] if p["ref"] == "staging")
        self.assertEqual(staging["id"], 28)
        self.assertEqual([r["state"] for r in staging["runs"]], ["failed"])  # history of its own branch

    def test_protected_branch_outside_the_list_is_queried_by_ref(self):
        net = self.use([("ref=staging", [gl_pl(5, "staging", "failed")]),
                        ("ref=main", []),
                        ("/pipelines?per_page", [gl_pl(30, "feat/x", "success")]),
                        ("/jobs", [])])
        got = server.poll_gitlab_project("https://gl/api/v4", {}, "gl", "o/p", now=logic.parse_ts(NOW_ISO))
        self.assertEqual(sorted(p["ref"] for p in got["pipelines"]), ["feat/x", "staging"])
        self.assertTrue(any("ref=staging" in u for u in net.calls))

    def test_no_ref_query_when_the_project_is_stale(self):
        net = self.use([("/pipelines?per_page", [gl_pl(30, "feat/x", "success", "2026-06-01T00:00:00Z")]),
                        ("/jobs", [])])
        server.poll_gitlab_project("https://gl/api/v4", {}, "gl", "o/p", now=logic.parse_ts(NOW_ISO))
        self.assertFalse(any("ref=" in u for u in net.calls))

    def test_pick_heads_dedupes(self):
        pls = [{"id": 3, "ref": "main"}, {"id": 2, "ref": "staging"}, {"id": 1, "ref": "main"}]
        heads = logic.pick_heads(pls, ("main", "staging"))
        self.assertEqual([p["id"] for p in heads], [3, 2])
        self.assertEqual(logic.missing_branches(pls[:1], ("main", "staging")), ["staging"])


def gh_run(id_, branch, conclusion, wf=1, updated=NOW_ISO, head_repo="o/r"):
    status = "completed" if conclusion else "in_progress"
    return {"id": id_, "head_branch": branch, "status": status, "conclusion": conclusion, "workflow_id": wf,
            "name": {1: "ci", 2: "docs"}.get(wf, f"wf{wf}"), "jobs_url": f"https://api.github.com/x/{id_}/jobs",
            "run_started_at": updated, "updated_at": updated, "html_url": f"https://gh/r/{id_}",
            "head_repository": {"full_name": head_repo} if head_repo else None, "repository": {"full_name": "o/r"}}


class GithubHeads(PatchNet):
    """(#2) a newer run on another branch or from another workflow must not hide a red main."""

    def poll(self, page, branch_routes=(), now=NOW_ISO):
        net = self.use([*branch_routes, ("actions/runs?per_page", {"workflow_runs": page}),
                        ("/jobs", {"jobs": []})])
        _, pipelines = server.poll_github_repo("o/r", {}, now=logic.parse_ts(now))
        return net, pipelines

    def heads(self, pipelines):
        return {(p["ref"], p["workflow"]): (p["id"], p["state"]) for p in pipelines}

    def test_newer_green_feature_run_does_not_hide_a_red_main(self):
        _, got = self.poll([gh_run(30, "feat/x", "success"), gh_run(29, "main", "failure"),
                            gh_run(28, "staging", "success")])
        self.assertEqual(self.heads(got), {("feat/x", "ci"): (30, "ok"), ("main", "ci"): (29, "failed"),
                                           ("staging", "ci"): (28, "ok")})
        self.assertEqual([f["ref"] for f in logic.new_failures(got, set())], ["main"])

    def test_green_secondary_workflow_does_not_hide_a_red_ci_on_main(self):
        _, got = self.poll([gh_run(30, "main", "success", wf=2), gh_run(29, "main", "failure", wf=1),
                            gh_run(28, "main", "success", wf=1), gh_run(27, "staging", "success")])
        self.assertEqual(self.heads(got), {("main", "docs"): (30, "ok"), ("main", "ci"): (29, "failed"),
                                           ("staging", "ci"): (27, "ok")})
        ci = next(p for p in got if p["id"] == 29)
        self.assertEqual([r["state"] for r in ci["runs"]], ["failed", "ok"])  # its own workflow's history
        self.assertEqual(len(logic.new_failures(got, set())), 1)

    def test_alarm_branch_absent_from_the_page_is_queried_by_branch(self):
        net, got = self.poll([gh_run(30, "feat/x", "success"), gh_run(29, "staging", "success")],
                             [("runs?branch=main&", {"workflow_runs": [gh_run(5, "main", "failure")]})])
        self.assertIn(("main", "ci"), self.heads(got))
        self.assertEqual(self.heads(got)[("main", "ci")], (5, "failed"))
        self.assertEqual(sum("runs?branch=" in u for u in net.calls), 1)
        self.assertFalse(any("runs?branch=staging" in u for u in net.calls))

    def test_request_count(self):
        # runs page + jobs of the newest run (the runners call answers 404 here): 2; a finished
        # protected-branch head needs no jobs call
        net, _ = self.poll([gh_run(30, "feat/x", "success"), gh_run(29, "main", "failure"),
                            gh_run(28, "staging", "success")])
        self.assertEqual([u for u in net.calls if "/runners" not in u],
                         ["https://api.github.com/repos/o/r/actions/runs?per_page=20",
                          "https://api.github.com/x/30/jobs?per_page=50"])
        net, _ = self.poll([gh_run(30, "feat/x", "success"), gh_run(29, "main", None),
                            gh_run(28, "staging", "success")])
        self.assertIn("https://api.github.com/x/29/jobs?per_page=50", net.calls)  # a live head shows its jobs

    def test_no_branch_query_when_the_repo_is_stale(self):
        net, _ = self.poll([gh_run(30, "feat/x", "success", updated="2026-06-01T00:00:00Z")])
        self.assertFalse(any("runs?branch=" in u for u in net.calls))

    def test_fork_pull_request_from_its_main_is_not_this_main(self):
        net, got = self.poll([gh_run(30, "main", "failure", head_repo="someone/r"),
                              gh_run(29, "main", "success"), gh_run(28, "staging", "success")])
        self.assertEqual(self.heads(got)[("someone:main", "ci")], (30, "failed"))
        self.assertEqual(self.heads(got)[("main", "ci")], (29, "ok"))
        self.assertEqual(logic.new_failures(got, set()), [])
        # a fork run returned by ?branch=main is dropped too
        net, got = self.poll([gh_run(30, "feat/x", "success"), gh_run(29, "staging", "success")],
                             [("runs?branch=main&", {"workflow_runs": [gh_run(6, "main", "failure", head_repo=None),
                                                                       gh_run(5, "main", "success")]})])
        self.assertEqual(self.heads(got)[("main", "ci")], (5, "ok"))
        self.assertEqual(logic.new_failures(got, set()), [])


def gl_job(id_, stage, status, created="2026-11-26T11:50:00Z", queued_duration=None):
    return {"id": id_, "name": f"job{id_}", "stage": stage, "status": status, "created_at": created,
            "queued_duration": queued_duration, "started_at": None, "finished_at": None, "duration": None}


class RealQueue(PatchNet):
    """A job behind an earlier stage (GitLab `created`) shows in the strip but is not the queue."""

    def gitlab_jobs(self, jobs):
        self.use([("/pipelines?per_page", [gl_pl(40, "main", "running")]), ("/jobs", jobs)])
        got = server.poll_gitlab_project("https://gl/api/v4", {}, "gl", "o/p", now=logic.parse_ts(NOW_ISO))
        return {j["name"]: j for sg in got["pipelines"][0]["stages"] for j in sg["jobs"]}, got["pipelines"]

    def test_gitlab_only_pending_is_ready(self):
        jobs, _ = self.gitlab_jobs([gl_job(1, "validate", "pending", queued_duration=45.7),
                                    gl_job(2, "test", "created"), gl_job(3, "deploy", "waiting_for_resource"),
                                    gl_job(4, "deploy", "preparing")])
        self.assertEqual({n: (j["state"], j["ready"]) for n, j in jobs.items()},
                         {"job1": ("queued", True), "job2": ("queued", False),
                          "job3": ("queued", False), "job4": ("queued", False)})

    def test_gitlab_age_comes_from_queued_duration(self):
        jobs, _ = self.gitlab_jobs([gl_job(1, "validate", "pending", queued_duration=45.7),
                                    gl_job(2, "validate", "pending", created="2026-11-26T11:58:00Z"),
                                    gl_job(3, "test", "created")])
        now = logic.parse_ts(NOW_ISO)
        self.assertAlmostEqual(now - logic.parse_ts(jobs["job1"]["queued_since"]), 45.7, delta=1)  # not created_at (10 min ago)
        self.assertEqual(jobs["job2"]["queued_since"], "2026-11-26T11:58:00Z")  # no queued_duration: created_at
        self.assertEqual(jobs["job3"]["queued_since"], "2026-11-26T11:50:00Z")

    def test_gitlab_created_jobs_do_not_fill_the_queue(self):
        _, pipelines = self.gitlab_jobs([gl_job(1, "validate", "pending", queued_duration=30),
                                         gl_job(2, "validate", "pending", queued_duration=20)]
                                        + [gl_job(10 + i, "test", "created") for i in range(7)])
        q = logic.queue_summary(pipelines, logic.parse_ts(NOW_ISO))
        self.assertEqual(q, {"count": 2, "oldest_secs": 30})

    def test_github_only_queued_is_ready(self):
        run = {"id": 9, "status": "in_progress", "conclusion": None, "head_branch": "main", "name": "ci",
               "jobs_url": "https://api.github.com/x/jobs", "run_started_at": NOW_ISO, "updated_at": NOW_ISO}
        gh = [{"name": s, "status": s, "conclusion": None, "created_at": NOW_ISO}
              for s in ("queued", "waiting", "pending", "requested")]
        self.use([("repos/o/r/actions/runs", {"workflow_runs": [run]}), ("/x/jobs", {"jobs": gh})])
        _, (pipeline,) = server.poll_github_repo("o/r", {})
        got = {j["name"]: (j["state"], j["ready"]) for j in pipeline["stages"][0]["jobs"]}
        self.assertEqual(got, {"queued": ("queued", True), "waiting": ("queued", False),
                               "pending": ("queued", False), "requested": ("queued", False)})


class GithubConclusions(PatchNet):
    """(#3) every completed-run conclusion GitHub sends maps to a board state; a broken workflow file is a failure."""

    def pipeline_for(self, conclusion):
        run = {"id": 9, "status": "completed", "conclusion": conclusion, "head_branch": "main", "name": "ci",
               "jobs_url": "https://api.github.com/x/jobs", "run_started_at": NOW_ISO, "updated_at": NOW_ISO}
        self.use([("repos/o/r/actions/runs", {"workflow_runs": [run]}), ("/x/jobs", {"jobs": []})])
        _, (pipeline,) = server.poll_github_repo("o/r", {})
        return pipeline

    def test_startup_failure_on_main_is_failed_and_fires_the_alarm(self):
        pipeline = self.pipeline_for("startup_failure")
        self.assertEqual(pipeline["state"], "failed")
        self.assertEqual(pipeline["runs"][0]["state"], "failed")
        self.assertEqual(len(logic.new_failures([pipeline], set())), 1)

    def test_neutral_passes_and_stale_is_canceled(self):
        # neutral passes a required status check (GitHub docs, protected branches); only GitHub sets stale
        self.assertEqual(self.pipeline_for("neutral")["state"], "ok")
        self.assertEqual(self.pipeline_for("stale")["state"], "canceled")

    def test_every_conclusion_is_mapped(self):
        for c in ("success", "failure", "neutral", "cancelled", "skipped", "timed_out", "action_required",
                  "stale", "startup_failure"):
            self.assertIn(c, server.GH_STATE, c)


class PerProjectErrors(PatchNet):
    """(b) one broken project is an error line; the rest of the forge still shows."""

    def test_gitlab_project_error_is_isolated(self):
        self.use([("/projects/o%2Fbad/", urllib.error.HTTPError("u", 500, "boom", {}, None)),
                  ("/projects/o%2Fgood/pipelines?per_page", [gl_pl(1, "main", "success")]),
                  ("/jobs", []), ("/runners/all", [])])
        got = server.poll_gitlab({"url": "https://gl", "token": "T", "name": "gl", "projects": ["o/bad", "o/good"]})
        self.assertEqual([p["project"] for p in got["pipelines"]], ["o/good"])
        self.assertEqual(len(got["errors"]), 1)
        self.assertIn("gl: o/bad:", got["errors"][0])

    def test_github_repo_error_is_isolated(self):
        run = {"id": 9, "status": "completed", "conclusion": "success", "head_branch": "main",
               "jobs_url": "https://api.github.com/x/jobs", "run_started_at": NOW_ISO, "updated_at": NOW_ISO}
        self.use([("repos/o/bad/actions/runs", urllib.error.URLError("timed out")),
                  ("repos/o/good/actions/runs", {"workflow_runs": [run]}),
                  ("/x/jobs", {"jobs": []})])
        got = server.poll_github({"repos": ["o/bad", "o/good"]})
        self.assertEqual([p["project"] for p in got["pipelines"]], ["o/good"])
        self.assertEqual(len(got["errors"]), 1)
        self.assertIn("github: o/bad:", got["errors"][0])

    def test_collect_sums_and_caps_errors(self):
        self.use([("/projects?", [{"path_with_namespace": f"o/p{i}"} for i in range(12)]),
                  ("/pipelines?per_page", urllib.error.HTTPError("u", 500, "boom", {}, None)),
                  ("/runners/all", [])])
        orig = server.poll_runner
        server.poll_runner = lambda url: {"up": False}
        self.addCleanup(setattr, server, "poll_runner", orig)
        raw = server.collect({"gitlab": [{"url": "https://gl", "token": "T", "name": "gl"}], "gh_runner_logs": {}})
        self.assertLessEqual(len(raw["errors"]), server.MAX_ERRORS + 1)
        self.assertIn("more errors", raw["errors"][-1])


def http(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


class GitlabTokenAndRename(PatchNet):
    """(#1) an expired token or a renamed project is an error line, never a project that quietly disappears."""

    def setUp(self):
        server._token_expiry.clear()
        self.addCleanup(server._token_expiry.clear)

    def poll(self, projects=None):
        inst = {"url": "https://gl", "token": "T", "name": "gl"}
        if projects:
            inst["projects"] = projects
        return server.poll_gitlab(inst)

    def test_401_on_pipelines_is_one_line_for_the_instance(self):
        self.use([("/pipelines", http(401)), ("/runners", http(401)), ("/personal_access_tokens", http(401))])
        got = self.poll(["o/a", "o/b"])
        self.assertEqual(got["pipelines"], [])
        self.assertEqual(got["errors"], ["gl: " + server.GL_TOKEN_REJECTED])

    def test_401_reaches_the_footer_from_collect(self):
        self.use([("/pipelines", http(401)), ("/runners", http(401)), ("/personal_access_tokens", http(401))])
        raw = server.collect({"gitlab": [{"url": "https://gl", "token": "T", "name": "gl", "projects": ["o/a"]}],
                              "gh_runner_logs": {}})
        self.assertEqual(raw["errors"], ["gl: " + server.GL_TOKEN_REJECTED])
        self.assertEqual(raw["error_log"], raw["errors"])  # what board.log gets

    def test_401_on_a_later_call_is_still_an_error(self):
        self.use([("/pipelines?per_page", [gl_pl(1, "main", "success")]), ("/jobs", http(401)), ("/runners/all", [])])
        got = self.poll(["o/a"])
        self.assertEqual(got["errors"], ["gl: " + server.GL_TOKEN_REJECTED])

    def test_401_while_discovering_projects(self):
        self.use([("/projects?", http(401))])
        raw = server.collect({"gitlab": [{"url": "https://gl", "token": "T", "name": "gl"}], "gh_runner_logs": {}})
        self.assertEqual(raw["errors"], ["gl: " + server.GL_TOKEN_REJECTED])

    def test_renamed_project_is_an_error_line_naming_it(self):
        net = self.use([("o%2Fgone/pipelines", http(404)), ("/projects/o%2Fgone", http(404)),
                        ("o%2Fgood/pipelines?per_page", [gl_pl(1, "main", "success")]), ("/jobs", []),
                        ("/runners/all", [])])
        got = self.poll(["o/gone", "o/good"])
        self.assertEqual([p["project"] for p in got["pipelines"]], ["o/good"])
        self.assertEqual(len(got["errors"]), 1)
        self.assertIn("gl: o/gone: project not found", got["errors"][0])
        self.assertTrue(any(u.endswith("/projects/o%2Fgone") for u in net.calls))

    def test_ci_off_stays_silent_once_the_project_answers(self):
        for code in (403, 404):
            with self.subTest(code=code):
                net = self.use([("o%2Fp/pipelines", http(code)), ("/projects/o%2Fp", {"id": 1}),
                                ("/runners/all", [])])
                got = self.poll(["o/p"])
                self.assertEqual(got, {"pipelines": [], "runners": [], "errors": [], "runners_source": "all"})
                self.assertTrue(any(u.endswith("/projects/o%2Fp") for u in net.calls))

    def test_discovered_project_with_ci_off_skips_the_lookup(self):
        net = self.use([("/projects?", [{"path_with_namespace": "o/p"}]), ("o%2Fp/pipelines", http(404)),
                        ("/runners/all", [])])
        got = self.poll()
        self.assertEqual(got["errors"], [])
        self.assertFalse(any(u.endswith("/projects/o%2Fp") for u in net.calls))

    def test_token_expiry_warning(self):
        now = logic.parse_ts(NOW_ISO)
        net = self.use([("/personal_access_tokens/self", {"expires_at": "2026-12-05"})])
        self.assertEqual(server.gitlab_token_warning("https://gl/api/v4", {}, "T", "gl", now=now),
                         "gl: token expires in 8 days (2026-12-05)")
        server.gitlab_token_warning("https://gl/api/v4", {}, "T", "gl", now=now + 3600)
        self.assertEqual(len(net.calls), 1)  # once a day
        self.assertEqual(server.gitlab_token_warning("https://gl/api/v4", {}, "T", "gl", now=now + 86400),
                         "gl: token expires in 7 days (2026-12-05)")
        self.assertEqual(len(net.calls), 2)
        self.assertEqual(server.gitlab_token_warning("https://gl/api/v4", {}, "T", "gl", now=now + 8 * 86400),
                         "gl: token expires today (2026-12-05)")

    def test_token_expiry_quiet_when_far_unknown_or_unreadable(self):
        now = logic.parse_ts(NOW_ISO)
        for value in ({"expires_at": "2027-06-01"}, {"expires_at": None}, http(400), http(404)):
            with self.subTest(value=value):
                server._token_expiry.clear()
                self.use([("/personal_access_tokens/self", value)])
                self.assertIsNone(server.gitlab_token_warning("https://gl/api/v4", {}, "T", "gl", now=now))

    def test_token_expiry_reaches_the_errors(self):
        self.use([("o%2Fp/pipelines?per_page", [gl_pl(1, "main", "success")]), ("/jobs", []),
                  ("/runners/all", []), ("/personal_access_tokens/self", {"expires_at": "2000-01-01"})])
        got = self.poll(["o/p"])
        self.assertEqual(got["errors"], ["gl: token expired on 2000-01-01"])


class NoDeploys(unittest.TestCase):
    """(c) the UI no longer shows deploys, so nothing fetches them."""

    def test_no_deploys_anywhere(self):
        self.assertFalse(hasattr(logic, "latest_deploys"))
        self.assertNotIn("deploys", server.demo_state())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = Store(Path(tmp.name) / "s.json")
        st.load()
        self.assertNotIn("deploys", server.build_state(server.demo_state(), st, logic.parse_ts(NOW_ISO), lambda: None))
        self.assertNotIn("deployments", (HERE / "server.py").read_text())


class ClassWhitelist(unittest.TestCase):
    """(e) an unknown forge state never lands raw in a class attribute."""

    def html(self):
        return (HERE / "index.html").read_text()

    def test_whitelist_covers_every_state_the_server_emits(self):
        m = re.search(r"const STATES = new Set\((\[[^\]]*\])\)", self.html())
        self.assertIsNotNone(m, "index.html must declare const STATES = new Set([...])")
        known = set(json.loads(m.group(1)))
        emitted = set(server.GL_STATE.values()) | set(server.GH_STATE.values()) | set(server.GH_RESULT.values())
        emitted |= set(logic.STATUS_ORDER) | {"idle"}  # "idle" is also the top line's mode
        self.assertEqual(emitted - known, set())

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_cls_rejects_unknown_states(self):
        src = self.html()
        states = re.search(r"const STATES = new Set\(\[[^\]]*\]\);", src).group(0)
        cls = re.search(r"const cls = [^\n]*;", src).group(0)
        js = f'{states}\n{cls}\nconsole.log(JSON.stringify([cls("queued"), cls("x\\" onmouseover=\\"y"), cls(undefined)]))'
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), ["queued", "other", "other"])


class Logging(unittest.TestCase):
    """(f) real errors reach board.log, once per change, with a size cap."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "board.log"
        self.log = server.setup_logging(self.path, max_bytes=2000)
        self.addCleanup(self.close_log)

    def close_log(self):
        for h in self.log.handlers:
            h.close()
        self.log.handlers.clear()

    def test_logs_error_changes_only(self):
        server.log_errors(["gl: o/bad: boom"])
        server.log_errors(["gl: o/bad: boom"])
        server.log_errors([])
        for h in self.log.handlers:
            h.flush()
        text = self.path.read_text()
        self.assertEqual(text.count("o/bad: boom"), 1)
        self.assertIn("recovered", text)

    def test_rotates(self):
        for i in range(200):
            server.log_errors([f"error {i} " + "x" * 40])
        for h in self.log.handlers:
            h.flush()
        self.assertTrue(Path(str(self.path) + ".1").exists())
        self.assertLessEqual(self.path.stat().st_size, 2200)

    def test_cycle_survives_a_crash_and_logs_traceback(self):
        tmp_store = Store(Path(self.tmp.name) / "s.json")
        tmp_store.load()
        orig = server.collect
        server.collect = lambda cfg: 1 / 0
        self.addCleanup(setattr, server, "collect", orig)
        snap = server.cycle(tmp_store, {"gitlab": []}, logic.parse_ts(NOW_ISO))
        self.assertTrue(any("ZeroDivisionError" in e for e in snap["errors"]))
        for h in self.log.handlers:
            h.flush()
        self.assertIn("Traceback", self.path.read_text())


class ImportHasNoSideEffects(unittest.TestCase):
    def test_import_does_not_configure_file_logging(self):
        fresh = subprocess.run([sys.executable, "-c", "import logging, server; "
                                "print(sum(isinstance(h, logging.FileHandler) for h in logging.getLogger('board').handlers))"],
                               cwd=HERE, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(fresh, "0")


if __name__ == "__main__":
    unittest.main()
