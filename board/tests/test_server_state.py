import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402
from logic import parse_ts  # noqa: E402
from store import Store  # noqa: E402

NOW = parse_ts("2026-11-26T12:00:00Z")


def raw(state="failed", ref="main"):
    return {
        "demo": False, "errors": [],
        "pipelines": [{"forge": "github", "project": "o/app", "ref": ref, "state": state, "id": 7,
                       "stages": [{"name": "ci", "jobs": [{"name": "unit", "state": state, "runner": "build-box"}]}],
                       "runs": [{"state": state, "secs": 40}] + [{"state": "ok", "secs": 30}] * 5}],
        "reported_runners": [{"name": "build-box", "forge": "github", "online": True, "busy": False}],
        "device": {"temp": 33.0, "battery": 80, "cpu_pct": 70, "cpu_avg": 20, "mem_used_pct": 61},
        "runner": {"configured": True, "up": True, "running": 0, "name": "phone-runner"},
    }


class BuildState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "s.json")
        self.store.load()
        self.calls = 0

    def tearDown(self):
        self.tmp.cleanup()

    def vib(self):
        self.calls += 1

    def test_build_state_keys(self):
        st = server.build_state(raw("ok"), self.store, NOW, self.vib)
        for k in ("fleet", "queue", "device_history", "device_runs", "alarm", "pipelines", "device", "runner"):
            self.assertIn(k, st)
        self.assertNotIn("deploys", st)
        self.assertIn("trend", st["pipelines"][0])
        self.assertNotIn("runs", st["pipelines"][0])
        self.assertEqual(st["pipelines"][0]["trend"]["median_secs"], 30)

    def test_history_keeps_window_cpu_and_memory(self):
        st = server.build_state(raw("ok"), self.store, NOW, self.vib)
        self.assertEqual(st["device_history"][-1], {"t": int(NOW), "temp": 33.0, "battery": 80, "cpu": 20, "mem": 61})
        self.assertNotIn("cpu_avg", st["device"])  # internal: the board shows the live value

    def test_vibrates_once_per_new_failure(self):
        self.store.initialized = True
        server.build_state(raw(), self.store, NOW, self.vib)
        server.build_state(raw(), self.store, NOW + 30, self.vib)
        self.assertEqual(self.calls, 1)

    def test_first_run_marks_without_alarm(self):
        st = server.build_state(raw(), self.store, NOW, self.vib)
        self.assertEqual(self.calls, 0)
        self.assertIn("github:o/app:7", self.store.seen_failures)
        self.assertTrue(st["alarm"]["active"])

    def test_alarm_clears_when_green(self):
        st = server.build_state(raw("ok"), self.store, NOW, self.vib)
        self.assertFalse(st["alarm"]["active"])

    def test_no_token_in_state(self):
        r = raw()
        r["config"] = {"github": {"token": "SECRET"}}
        st = server.build_state(r, self.store, NOW, self.vib)
        self.assertNotIn("SECRET", json.dumps(st))

    def test_sorts_by_real_time_across_timezones(self):
        r = raw("ok")
        base = r["pipelines"][0]
        r["pipelines"] = [
            {**base, "project": "gh/older", "updated": "2026-11-26T17:00:00Z"},
            {**base, "forge": "gl-b", "project": "gl/newest", "updated": "2026-11-26T14:30:00.000-03:00"},
            {**base, "forge": "gl-a", "project": "gl/oldest", "updated": "2026-11-26T13:00:00.000-03:00"},
            {**base, "project": "gh/no-date", "updated": None},
        ]
        st = server.build_state(r, self.store, NOW, self.vib)
        self.assertEqual([p["project"] for p in st["pipelines"]], ["gl/newest", "gh/older", "gl/oldest", "gh/no-date"])

    def test_stale_failure_neither_alarms_nor_vibrates(self):
        self.store.initialized = True
        r = raw("failed", ref="staging")
        r["pipelines"][0]["updated"] = "2026-06-05T13:00:00-03:00"
        st = server.build_state(r, self.store, NOW, self.vib)
        self.assertFalse(st["alarm"]["active"])
        self.assertEqual(self.calls, 0)
        r["pipelines"][0].update(updated="2026-11-26T09:00:00-03:00", id=8)
        st = server.build_state(r, self.store, NOW, self.vib)
        self.assertTrue(st["alarm"]["active"])
        self.assertEqual(self.calls, 1)

    def test_demo_state_builds(self):
        st = server.build_state(server.demo_state(), self.store, NOW, self.vib)
        self.assertTrue(st["demo"])
        self.assertTrue(st["fleet"])


LOG = """2026-11-26 11:50:00Z: Listening for Jobs
2026-11-26 11:50:10Z: Running job: build
2026-11-26 11:52:40Z: Job build completed with result: Succeeded
2026-11-26 11:58:00Z: Running job: test
"""


class DeviceRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "s.json")
        self.store.load()
        self.log = Path(self.tmp.name) / "gh-app.log"
        self.log.write_text(LOG)

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, r, now):
        return server.build_state(r, self.store, now, lambda: None)

    def local(self):
        return server.read_local_gh({"example/app": str(self.log)})

    def test_runner_log_jobs_recorded_once_across_polls(self):
        r = {**raw("ok"), "local_gh": self.local()}
        self.state(r, NOW)
        st = self.state(r, NOW + 30)
        self.assertEqual(st["device_runs"], [
            {"forge": "github", "project": "example/app", "job": "build", "start": int(NOW) - 590,
             "end": int(NOW) - 440, "result": "success", "approx": False},
            {"forge": "github", "project": "example/app", "job": "test", "start": int(NOW) - 120,
             "end": None, "result": None, "approx": False},
        ])
        with self.log.open("a") as f:
            f.write("2026-11-26 12:01:00Z: Job test completed with result: Failed\n")
        st = self.state({**raw("ok"), "local_gh": self.local()}, NOW + 90)
        self.assertEqual(len(st["device_runs"]), 2)
        self.assertEqual((st["device_runs"][1]["end"], st["device_runs"][1]["result"]), (int(NOW) + 60, "failed"))
        self.assertNotIn("seen", json.dumps(st["device_runs"]))

    def test_gitlab_span_from_running_count(self):
        def poll(running, now, up=True):
            r = raw("ok")
            r["runner"] = {"configured": True, "up": up, "running": running, "name": "phone-runner"}
            return self.state(r, now)["device_runs"]
        self.assertEqual(poll(0, NOW), [])
        poll(1, NOW + 30)
        poll(None, NOW + 60, up=False)  # metrics unreachable: neither confirmed nor closed
        self.assertEqual(poll(0, NOW + 90), [{"forge": "gitlab", "project": None, "job": None,
                                              "start": int(NOW) + 30, "end": int(NOW) + 90,
                                              "result": None, "approx": True}])

    def test_runner_metrics_off_records_nothing(self):
        r = raw("ok")
        r["runner"] = {"configured": False}
        self.assertEqual(self.state(r, NOW)["device_runs"], [])

    def test_sample_mode_never_records_runs(self):
        st = self.state(server.demo_state(), NOW)
        self.assertEqual(st["device_runs"], [])
        self.assertEqual(self.store.runs, [])

    def test_runner_logs_read_even_with_a_github_token(self):
        orig = server.poll_github
        server.poll_github = lambda gh: {"pipelines": [], "runners": [], "errors": []}
        self.addCleanup(setattr, server, "poll_github", orig)
        got = server.collect({"github": {"token": "T", "repos": []}, "gh_runner_logs": {"example/app": str(self.log)}})
        self.assertEqual([j["name"] for j in got["local_gh"]["example/app"]], ["build", "test"])
        self.assertEqual(got["pipelines"], [])  # the cards still come from the API, not the log

    def test_unreadable_log_is_no_observation(self):
        self.state({**raw("ok"), "local_gh": self.local()}, NOW)
        self.log.unlink()
        st = self.state({**raw("ok"), "local_gh": self.local()}, NOW + 30)
        self.assertIsNone(st["device_runs"][1]["end"])


if __name__ == "__main__":
    unittest.main()
