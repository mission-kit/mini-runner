"""Fixes made for the public recipe: each test failed on the code the recipe was ported from."""
import json
import re
import shutil
import subprocess
import sys
import unittest
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import server  # noqa: E402
from test_pollers import FakeNet, PatchNet, gl_pl  # noqa: E402


def forbidden(url, *a, **k):
    raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)


class NoMetrics(PatchNet):
    def setUp(self):
        self.metric_calls = []
        orig = server.poll_runner
        server.poll_runner = lambda url: self.metric_calls.append(url) or {"up": True, "running": 1}
        self.addCleanup(setattr, server, "poll_runner", orig)


class BadGitlabEntry(NoMetrics):
    """A gitlab[] entry without url (or token, or not an object) is skipped with one error line;
    the good entries still show. Before: KeyError inside the except handler blanked the whole board."""

    def test_bad_entries_are_skipped_and_flagged(self):
        self.use([("/projects/o%2Fgood/pipelines?per_page", [gl_pl(1, "main", "success")]),
                  ("/jobs", []), ("/runners/all", [])])
        raw = server.collect({"gitlab": [
            {"name": "broken", "token": "T"},
            {"url": "https://gl", "token": "T", "name": "gl", "projects": ["o/good"]},
            "not-an-object",
            {"url": "https://gl-b"},
        ]})
        self.assertEqual([p["project"] for p in raw["pipelines"]], ["o/good"])
        errors = raw["errors"]
        self.assertIn("config: gitlab[0] (broken): missing url, entry skipped", errors)
        self.assertIn("config: gitlab[2]: entry is not an object, entry skipped", errors)
        self.assertIn("config: gitlab[3] (https://gl-b): missing token, entry skipped", errors)
        self.assertEqual(len(errors), 3)

    def test_gitlab_url_must_be_https_or_loopback(self):
        refused = ["http://gitlab.example.com", "http://127.0.0.1:1@evil.example.com",
                   "http://localhost.evil.example.com", "http://127.0.0.1.evil.example.com",
                   "http://user@localhost", "ftp://gitlab.example.com", "gitlab.example.com",
                   "https://", "http://[::1"]
        for url in refused:
            with self.subTest(url=url):
                self.assertIsNotNone(server.gitlab_entry_problem({"url": url, "token": "T"}))
        for url in ("https://gitlab.example.com", "HTTPS://gitlab.example.com/", "http://127.0.0.1:8929",
                    "http://localhost", "http://LOCALHOST:8080/gitlab", "http://[::1]:8929"):
            with self.subTest(url=url):
                self.assertIsNone(server.gitlab_entry_problem({"url": url, "token": "T"}))

    def test_plain_http_entry_is_skipped_with_an_error_line(self):
        calls = self.use([("/projects/o%2Fgood/pipelines?per_page", [gl_pl(1, "main", "success")]),
                          ("/jobs", []), ("/runners/all", [])])
        raw = server.collect({"gitlab": [
            {"url": "http://gitlab.example.com", "token": "T", "name": "clear", "projects": ["o/bad"]},
            {"url": "https://gl", "token": "T", "name": "gl", "projects": ["o/good"]},
        ]})
        self.assertEqual([p["project"] for p in raw["pipelines"]], ["o/good"])
        self.assertEqual(len(raw["errors"]), 1)
        self.assertTrue(raw["errors"][0].startswith("config: gitlab[0] (clear): url must start with https://"),
                        raw["errors"])
        self.assertTrue(raw["errors"][0].endswith(", entry skipped"))
        self.assertFalse([u for u in calls.calls if "gitlab.example.com" in u], "the plain-http entry was polled")

    def test_gitlab_not_a_list(self):
        raw = server.collect({"gitlab": {"url": "https://gl"}})
        self.assertEqual(raw["errors"], ["config: gitlab must be a list of objects"])

    def test_cycle_keeps_the_board_with_a_bad_entry(self):
        import tempfile
        from store import Store
        self.use([("/projects/o%2Fgood/pipelines?per_page", [gl_pl(1, "main", "success")]),
                  ("/jobs", []), ("/runners/all", [])])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = Store(Path(tmp.name) / "s.json")
        st.load()
        snap = server.cycle(st, {"gitlab": [{"name": "x"}, {"url": "https://gl", "token": "T", "projects": ["o/good"]}]}, 0)
        self.assertEqual([p["project"] for p in snap["pipelines"]], ["o/good"])
        self.assertFalse(any("KeyError" in e for e in snap["errors"]))


class GitlabRunnersWithoutAdmin(PatchNet):
    """/runners/all is admin-only. A 401/403 falls back to /runners (the runners the token's user can see),
    so a non-admin board still shows its runners online or offline. Before: the 403 left the list empty."""

    def poll(self, routes):
        net = self.use([("/projects/o%2Fp/pipelines?per_page", [])] + routes)
        got = server.poll_gitlab({"url": "https://gl", "token": "T", "name": "gl", "projects": ["o/p"]})
        return got, net

    def test_falls_back_to_own_runners_on_403(self):
        got, net = self.poll([("/runners/all", urllib.error.HTTPError("u", 403, "forbidden", {}, None)),
                              ("/runners?per_page", [{"id": 3, "description": "phone-runner", "status": "offline"},
                                                     {"id": 4, "description": "build-box", "status": "online"}])])
        self.assertEqual({r["name"]: r["online"] for r in got["runners"]}, {"phone-runner": False, "build-box": True})
        self.assertEqual(got["runners_source"], "own")
        self.assertTrue(any("/runners?per_page" in u for u in net.calls))

    def test_401_falls_back_too(self):
        got, _ = self.poll([("/runners/all", urllib.error.HTTPError("u", 401, "unauthorized", {}, None)),
                            ("/runners?per_page", [{"id": 3, "description": "phone-runner", "status": "online"}])])
        self.assertEqual([r["name"] for r in got["runners"]], ["phone-runner"])

    def test_admin_token_uses_all_and_never_falls_back(self):
        got, net = self.poll([("/runners/all", [{"id": 1, "description": "cloud-runner-1", "status": "online",
                                                  "paused": True}])])
        self.assertEqual(got["runners"], [{"name": "cloud-runner-1", "forge": "gl", "online": False, "busy": None}])
        self.assertEqual(got["runners_source"], "all")
        self.assertFalse(any("/runners?per_page" in u for u in net.calls))

    def test_both_forbidden_is_quiet(self):
        got, _ = self.poll([("/runners/all", urllib.error.HTTPError("u", 403, "forbidden", {}, None)),
                            ("/runners?per_page", urllib.error.HTTPError("u", 403, "forbidden", {}, None))])
        self.assertEqual((got["runners"], got["errors"]), ([], []))

    def test_missing_endpoint_does_not_fall_back(self):
        got, net = self.poll([])  # FakeNet answers 404 to anything unrouted
        self.assertEqual(got["runners"], [])
        self.assertFalse(any("/runners?per_page" in u for u in net.calls))


class RunnerMetrics(NoMetrics):
    """runner_metrics is opt-in and, when set, reaches the UI. Before: always polled, never rendered."""

    def test_not_polled_without_runner_metrics(self):
        raw = server.collect({})
        self.assertEqual(self.metric_calls, [])
        self.assertEqual(raw["runner"], {"configured": False, "name": "phone-runner"})

    def test_polled_with_runner_metrics(self):
        raw = server.collect({"runner_metrics": "http://127.0.0.1:9252/metrics", "runner_name": "my-phone"})
        self.assertEqual(self.metric_calls, ["http://127.0.0.1:9252/metrics"])
        self.assertEqual(raw["runner"], {"up": True, "running": 1, "configured": True, "name": "my-phone"})

    def test_index_renders_the_runner(self):
        html = (HERE / "index.html").read_text()
        self.assertIn("localRunner(st.runner)", html)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_local_runner_line(self):
        html = (HERE / "index.html").read_text()
        fn = re.search(r"function localRunner\(r\) \{.*?\n\}", html, re.S).group(0)
        cases = [None, {"configured": False, "name": "p"}, {"configured": True, "up": False, "name": "p"},
                 {"configured": True, "up": True, "running": 0, "name": "p"},
                 {"configured": True, "up": True, "running": 1, "name": "p"},
                 {"configured": True, "up": True, "running": 2}]
        js = f"{fn}\nconsole.log(JSON.stringify({json.dumps(cases)}.map(localRunner)))"
        out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out, [
            None, None,
            {"text": "p (this device): runner metrics unreachable", "cls": "down"},
            {"text": "p (this device): idle", "cls": "idle"},
            {"text": "p (this device): 1 job running", "cls": "busy"},
            {"text": "this device: 2 jobs running", "cls": "busy"},
        ])



class DeviceChart(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_chart_line_breaks_on_missing_values_and_gaps(self):
        # a null or absent value (macOS cpu, samples older than cpu/mem) and a gap of over 15 min break the line
        # instead of drawing it to zero or bridging it; a lone sample stays a dot
        html = (HERE / "index.html").read_text()
        fn = re.search(r"function chartPaths\(.*?\n\}", html, re.S).group(0)
        h = [{"t": 0, "cpu": 10}, {"t": 300, "cpu": 20}, {"t": 600, "cpu": None}, {"t": 900, "cpu": 30},
             {"t": 1200}, {"t": 1500, "cpu": 40}, {"t": 1800, "cpu": 50}, {"t": 4800, "cpu": 60}]
        js = f"{fn}\nconsole.log(chartPaths({json.dumps(h)}, 'cpu', t => t / 100, v => v, false, 100))"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "M0.0,10.0 L3.0,20.0 M9.0,30.0 L9.0,30.0 M15.0,40.0 L18.0,50.0 M48.0,60.0 L48.0,60.0")

class NeutralDefaults(unittest.TestCase):
    def test_no_local_runner_logs_by_default(self):
        self.assertFalse(hasattr(server, "GH_LOGS"))
        self.assertEqual(server.poll_local_gh({}, "x"), [])

    def test_logo_route_serves_assets_logo(self):
        self.assertEqual(server.LOGO_FILE, HERE.parent / "assets" / "logo.svg")
        self.assertTrue(server.logo_svg().lstrip().startswith(b"<svg"))


if __name__ == "__main__":
    unittest.main()
