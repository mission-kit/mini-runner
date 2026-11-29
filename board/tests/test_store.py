import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from store import Store  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
