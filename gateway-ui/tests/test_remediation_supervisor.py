"""Regression: all unhealthy worker exits use the same retry clock."""
import unittest
from pathlib import Path
from unittest.mock import patch

from _env import scratch
from _loader import load_plugin

supervisor = load_plugin().supervisor


class Proc:
    pid = 100
    stdin = None
    returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, timeout):
        return self.returncode


class Backoff(unittest.TestCase):
    def setUp(self):
        self.procs = []
        bus = scratch("remediation-supervisor")
        self.sup = supervisor.Supervisor(
            bus_dir=bus, home=bus, repo=bus, worker_path=bus / "fake.py",
            version_fn=lambda: "test", pet_cfg_fn=dict, tray_enabled_fn=lambda: True,
            index_url_fn=str, env_python_fn=lambda: Path("fake.exe"), spawn_fn=self.spawn)
        patches = (patch.object(self.sup, "_heartbeat_ok", return_value=False),
                   patch.object(supervisor, "lease_held", return_value=False))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def spawn(self, *_):
        p = Proc()
        self.procs.append(p)
        return p

    def test_early_exit_even_rc_zero_counts_and_backs_off(self):
        self.sup.step(100)
        self.procs[-1].returncode = 0
        self.sup.step(101)
        self.assertEqual((self.sup.fails, len(self.procs)), (1, 1))
        self.sup.step(106.9)
        self.assertEqual(len(self.procs), 1)
        self.sup.step(107)
        self.assertEqual(len(self.procs), 2)
        self.procs[-1].returncode = 1
        self.sup.step(108)
        self.sup.step(119.9)
        self.assertEqual((self.sup.fails, len(self.procs)), (2, 2))
        self.sup.step(120)
        self.assertEqual(len(self.procs), 3)

    def test_wedge_delay_starts_when_detected_not_at_spawn(self):
        self.sup.step(100)
        self.sup.step(113)
        self.assertEqual(self.procs[0].poll(), -15)
        self.assertEqual((self.sup.fails, len(self.procs)), (1, 1))
        self.sup.step(116)
        self.assertEqual(len(self.procs), 1)      # 退避从结算时刻起算
        self.sup.step(119)
        self.assertEqual(len(self.procs), 2)

    def test_heartbeat_resets_streak_after_retry(self):
        self.sup.step(100)
        self.procs[0].returncode = 1
        self.sup.step(101)
        self.sup.step(107)
        self.assertEqual(len(self.procs), 2)
        self.sup._heartbeat_ok.return_value = True
        self.sup.step(108)
        self.assertEqual(self.sup.fails, 0)
        self.sup._heartbeat_ok.return_value = False
        self.procs[-1].returncode = 1
        self.sup.step(109)
        self.assertEqual((self.sup.fails, len(self.procs)), (1, 2))

    def test_spawn_errors_cap_and_never_abandon(self):
        self.sup.spawn_fn = lambda *_: (_ for _ in ()).throw(RuntimeError("offline fake"))
        t = 100
        for failure, delay in enumerate((6, 12, 24, 30, 30, 30, 30), 1):
            self.sup.step(t)
            self.assertEqual(self.sup.fails, failure)
            self.sup.step(t + delay - 0.1)
            self.assertEqual(self.sup.fails, failure)
            t += delay


if __name__ == "__main__":
    unittest.main()
