import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def proc_stat(user, nice, system, idle, iowait=0, irq=0, softirq=0, steal=0):
    return f"cpu  {user} {nice} {system} {idle} {iowait} {irq} {softirq} {steal} 0 0\ncpu0 1 1 1 1 0 0 0 0 0 0\n"


def pid_stat(utime, stime, cutime=0, cstime=0, comm="sh (x) y"):
    # fields after ")": state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime cutime cstime
    return f"123 ({comm}) S 1 1 1 0 -1 0 0 0 0 0 {utime} {stime} {cutime} {cstime} 20 0 1 0\n"


class ReadCpu(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proc = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_system_wide_when_proc_stat_is_readable(self):
        (self.proc / "stat").write_text(proc_stat(100, 0, 50, 800, iowait=50))
        self.assertEqual(server.read_cpu(self.proc), ("system", 150, 1000))

    def test_own_processes_when_proc_stat_is_blocked(self):
        # Android: /proc/stat unreadable, our own /proc/<pid>/stat readable
        for pid, st in (("10", pid_stat(5, 3)), ("11", pid_stat(1, 1, cutime=40, cstime=10, comm="a ) b"))):
            (self.proc / pid).mkdir()
            (self.proc / pid / "stat").write_text(st)
        self.assertEqual(server.read_cpu(self.proc), ("own", 60, None))


class CpuPct(unittest.TestCase):
    def test_system_share_of_all_cores(self):
        self.assertEqual(server.cpu_pct((0, ("system", 150, 1000)), (300, ("system", 400, 2000))), 25)

    def test_own_ticks_over_wall_time_and_cores(self):
        hz, cores = server.CLK_TCK, server.CORES
        ticks = hz * cores * 30  # 30 s of all cores in a 60 s window = 50%
        self.assertEqual(server.cpu_pct((0, ("own", 0, None)), (60, ("own", ticks, None))), 50)

    def test_not_comparable_gives_none(self):
        self.assertIsNone(server.cpu_pct(None, (60, ("own", 5, None))))
        self.assertIsNone(server.cpu_pct((0, ("system", 1, 10)), (60, ("own", 5, None))))
        self.assertIsNone(server.cpu_pct((0, ("own", 50, None)), (60, ("own", 5, None))))  # a process exited
        self.assertIsNone(server.cpu_pct((60, ("system", 1, 10)), (60, ("system", 1, 10))))  # empty window

    def test_clamped_to_0_100(self):
        self.assertEqual(server.cpu_pct((0, ("own", 0, None)), (1, ("own", 10 ** 9, None))), 100)


class CpuMeterWindow(unittest.TestCase):
    def test_window_average_spans_polls_until_a_sample_is_kept(self):
        readings = iter([("system", 0, 0), ("system", 10, 100), ("system", 100, 200), ("system", 110, 300)])
        clock = iter([0, 30, 60, 90])
        m = server.CpuMeter(read=lambda: next(readings), clock=lambda: next(clock))
        self.assertEqual(m.sample(), (None, None))  # first reading: nothing to compare
        self.assertEqual(m.sample(), (10, 10))      # live since last poll, window since start
        self.assertEqual(m.sample(), (90, 50))      # live 90%, window 0..60 = 100/200
        m.close_window()                            # the store kept a sample at 60
        self.assertEqual(m.sample(), (10, 10))      # window restarts at 60


if __name__ == "__main__":
    unittest.main()
