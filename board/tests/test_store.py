import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from store import RUNS_CAP, Store  # noqa: E402


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "board-state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_file_not_initialized(self):
        s = Store(self.path)
        s.load()
        self.assertFalse(s.initialized)
        self.assertEqual(s.seen_failures, set())
        self.assertEqual(s.device, [])

    def test_seen_survives_reload(self):
        s = Store(self.path)
        s.load()
        s.seen_failures.add("gh:1")
        s.save()
        s2 = Store(self.path)
        s2.load()
        self.assertIn("gh:1", s2.seen_failures)
        self.assertTrue(s2.initialized)

    def test_corrupt_file_starts_clean(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        s = Store(self.path)
        s.load()
        self.assertEqual(s.seen_failures, set())
        self.assertEqual(s.device, [])

    def test_device_sampling_and_window(self):
        s = Store(self.path)
        s.load()
        for t in (0, 100, 400):
            s.add_device_sample(t, 30.0, 80)
        self.assertEqual([x["t"] for x in s.device], [0, 400])
        s.add_device_sample(90000, 31.0, 79)
        self.assertEqual([x["t"] for x in s.device], [90000])

    def test_cpu_and_memory_kept_and_reloaded(self):
        s = Store(self.path)
        s.load()
        self.assertTrue(s.add_device_sample(0, 30.0, 80, cpu=12, mem=55))
        self.assertFalse(s.add_device_sample(100, 30.0, 80, cpu=90, mem=60))
        s.save()
        s2 = Store(self.path)
        s2.load()
        self.assertEqual(s2.device, [{"t": 0, "temp": 30.0, "battery": 80, "cpu": 12, "mem": 55}])

    def test_old_state_without_cpu_and_memory_loads(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"seen_failures": [], "device": [{"t": 0, "temp": 30.0, "battery": 80}]}))
        s = Store(self.path)
        s.load()
        self.assertEqual(s.device, [{"t": 0, "temp": 30.0, "battery": 80}])
        s.add_device_sample(400, 31.0, 79, cpu=5, mem=40)
        self.assertEqual(s.device[-1], {"t": 400, "temp": 31.0, "battery": 79, "cpu": 5, "mem": 40})

    def test_seen_capped(self):
        s = Store(self.path)
        s.load()
        s.seen_failures.update(f"k{i:04d}" for i in range(600))
        s.save()
        data = json.loads(self.path.read_text())
        self.assertEqual(len(data["seen_failures"]), 500)


def job(name, start, end=None, result=None):
    return {"job": name, "start": start, "end": end, "result": result}


class RunHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "board-state.json"
        self.s = Store(self.path)
        self.s.load()

    def tearDown(self):
        self.tmp.cleanup()

    def reload(self):
        self.s.save()
        s2 = Store(self.path)
        s2.load()
        return s2

    def test_github_job_recorded_once_across_polls(self):
        self.s.record_jobs("github", "example/app", [job("build", 1000)], 1010)
        self.s.record_jobs("github", "example/app", [job("build", 1000)], 1040)
        self.assertEqual(self.s.device_runs(), [{"forge": "github", "project": "example/app", "job": "build",
                                                 "start": 1000, "end": None, "result": None, "approx": False}])
        self.s.record_jobs("github", "example/app", [job("build", 1000, 1300, "success")], 1310)
        self.s.record_jobs("github", "example/app", [job("build", 1000, 1300, "success")], 1340)
        self.assertEqual(self.s.device_runs(), [{"forge": "github", "project": "example/app", "job": "build",
                                                 "start": 1000, "end": 1300, "result": "success", "approx": False}])

    def test_github_newer_start_closes_job_left_open(self):
        self.s.record_jobs("github", "example/app", [job("a", 1000), job("b", 1500, 1600, "failed")], 1610)
        self.assertEqual([(r["job"], r["end"], r["result"]) for r in self.s.device_runs()],
                         [("a", 1500, "unknown"), ("b", 1600, "failed")])

    def test_github_job_gone_from_truncated_log_ends_at_last_confirmation(self):
        self.s.record_jobs("github", "example/app", [job("a", 1000)], 1030)
        self.s.record_jobs("github", "example/app", [], 1060)  # runner restarted, log truncated
        self.assertEqual(self.s.device_runs()[0]["end"], 1030)
        self.assertEqual(self.s.device_runs()[0]["result"], "unknown")

    def test_github_unknown_log_result_is_unknown(self):
        self.s.record_jobs("github", "example/app", [job("a", 1000, 1100, "Abandoned")], 1110)
        self.assertEqual(self.s.device_runs()[0]["result"], "unknown")

    def test_gitlab_span_opened_and_closed_by_running_count(self):
        self.s.observe_busy("gitlab", 1000, 0)
        self.assertEqual(self.s.device_runs(), [])
        self.s.observe_busy("gitlab", 1030, 1)
        self.s.observe_busy("gitlab", 1060, 2)  # a second job joins the same span
        self.s.observe_busy("gitlab", 1090, None)  # metrics unreachable: no observation
        self.assertIsNone(self.s.device_runs()[0]["end"])
        self.s.observe_busy("gitlab", 1120, 0)
        self.assertEqual(self.s.device_runs(), [{"forge": "gitlab", "project": None, "job": None, "start": 1030,
                                                 "end": 1120, "result": None, "approx": True}])
        self.s.observe_busy("gitlab", 1150, 1)
        self.assertEqual(len(self.s.device_runs()), 2)

    def test_open_runs_after_short_restart_stay_open(self):
        self.s.observe_busy("gitlab", 1000, 1)
        self.s.record_jobs("github", "example/app", [job("a", 990)], 1000)
        s2 = self.reload()
        s2.settle(1100)
        self.assertEqual([r["end"] for r in s2.device_runs()], [None, None])
        s2.observe_busy("gitlab", 1100, 1)
        self.assertEqual(len(s2.device_runs()), 2)

    def test_open_runs_after_long_restart_end_at_last_confirmation(self):
        self.s.observe_busy("gitlab", 1000, 1)
        self.s.observe_busy("gitlab", 1030, 1)
        self.s.record_jobs("github", "example/app", [job("a", 990)], 1030)
        s2 = self.reload()
        s2.settle(5000)
        self.assertEqual([(r["forge"], r["end"], r["result"]) for r in s2.device_runs()],
                         [("github", 1030, "unknown"), ("gitlab", 1030, None)])
        # the log still says the job runs: it is reopened, not duplicated; gitlab starts a new span
        s2.record_jobs("github", "example/app", [job("a", 990)], 5000)
        s2.observe_busy("gitlab", 5000, 1)
        self.assertEqual([(r["forge"], r["start"], r["end"]) for r in s2.device_runs()],
                         [("github", 990, None), ("gitlab", 1000, 1030), ("gitlab", 5000, None)])

    def test_window_drops_runs_older_than_24h(self):
        self.s.record_jobs("github", "example/app", [job("old", 0, 100, "success")], 200)
        self.s.observe_busy("gitlab", 200, 1)
        self.s.observe_busy("gitlab", 300, 0)
        self.s.record_jobs("github", "example/app", [job("old", 0, 100, "success"), job("new", 86750)], 86800)
        self.assertEqual([r["job"] for r in self.s.device_runs()], ["new"])

    def test_cap_keeps_most_recent(self):
        jobs = [job(f"j{i}", 1000 + i * 10, 1005 + i * 10, "success") for i in range(RUNS_CAP + 50)]
        self.s.record_jobs("github", "example/app", jobs, 5000)
        runs = self.s.device_runs()
        self.assertEqual(len(runs), RUNS_CAP)
        self.assertEqual(runs[-1]["job"], f"j{RUNS_CAP + 49}")
        self.assertEqual(runs[0]["job"], "j50")

    def test_persistence_round_trip(self):
        self.s.record_jobs("github", "example/app", [job("a", 1000, 1100, "canceled"), job("b", 1200)], 1210)
        self.s.observe_busy("gitlab", 1210, 1)
        s2 = self.reload()
        self.assertEqual(s2.device_runs(), self.s.device_runs())
        self.assertEqual(s2.runs, self.s.runs)  # including when open runs were last confirmed

    def test_corrupt_runs_start_clean(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"seen_failures": [], "device": [], "runs": 7}))
        s = Store(self.path)
        s.load()
        self.assertEqual(s.runs, [])
        self.assertFalse(s.initialized)

    def test_bad_run_entries_dropped_and_old_state_loads(self):
        good = {"forge": "github", "project": "example/app", "job": "a", "start": 1, "end": 2,
                "result": "success", "approx": False}
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"seen_failures": [], "device": [], "runs": [
            good, {"forge": "github", "start": "yesterday", "end": None}, {**good, "end": None}, "x", None,
            {**good, "start": float("inf")}, {**good, "end": float("nan")}]}))
        s = Store(self.path)
        s.load()
        self.assertEqual(s.runs, [good])
        s.settle(10)  # a bad entry would raise here on every poll
        self.path.write_text(json.dumps({"seen_failures": [], "device": []}))
        s.load()
        self.assertEqual(s.runs, [])


if __name__ == "__main__":
    unittest.main()
