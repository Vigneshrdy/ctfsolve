"""Automatic concurrency and the start time."""

import unittest
from datetime import datetime
from unittest import mock

from ctfsolve.play import load
from ctfsolve.play.control import start_time, wave_times


class GovernorTest(unittest.TestCase):
    def run_for(self, g, seconds, cpu, free=0.5, away=False, busy=None, now=0.0):
        for i in range(0, seconds, 5):
            g.step(cpu, free, away, g.slots if busy is None else busy, 12, now + i)
        return g.slots

    def test_follows_the_load(self):
        g = load.Governor(6, cores=12)
        self.assertEqual(self.run_for(g, 300, 0.55), 6, "steady near the goal")
        self.assertEqual(self.run_for(g, 100, 0.9, now=300), 1, "busy computer: down to one, never zero")
        self.assertGreaterEqual(g.share, 1)
        self.assertEqual(self.run_for(g, 600, 0.2, now=500), 12)
        self.assertLessEqual(g.share, 12 * load.GOAL_HERE)
        self.assertEqual(self.run_for(g, 30, 0.2, free=0.05, now=2000), 9, "memory counts too")

    def test_uses_more_while_nobody_is_there(self):
        g = load.Governor(6, cores=12)
        self.assertEqual(self.run_for(g, 60, 0.7, away=True), 10)
        self.assertLess(self.run_for(g, 60, 0.7, now=100), 10)

    def test_does_not_grow_without_need(self):
        self.assertEqual(self.run_for(load.Governor(6, cores=12), 300, 0.1, busy=2), 6)

    def test_containers_share_the_cores(self):
        g = load.Governor(6, cores=12)
        self.assertEqual((g.cpus(1), g.cpus(6), g.cpus(100)), (2.0, 1.2, 0.25))

    def test_meter(self):
        m = load.Meter()
        if m.last is None:
            self.skipTest("no /proc/stat")
        m.last = (m.last[0] - 100, m.last[1] - 25)
        with mock.patch.object(load.Meter, "_cpu", return_value=(m.last[0] + 100, m.last[1] + 25)):
            cpu, free, away = m.read()
        self.assertEqual(cpu, 0.75)
        self.assertTrue(0 < free < 1 and isinstance(away, bool))


class StartTest(unittest.TestCase):
    def test_forms(self):
        now = datetime(2026, 12, 26, 9, 0)
        want = datetime(2026, 12, 26, 10, 30).timestamp()
        for text in ("10:30", "10:30 am", "10:30AM", " 2026-12-26  10:30 "):
            self.assertEqual(start_time(text, now), want)
        self.assertEqual((start_time("", now), start_time("now", now), start_time("08:55", now)), (None, 0, 0))
        self.assertEqual(start_time("09:00", datetime(2026, 12, 26, 22, 0)), datetime(2026, 12, 27, 9, 0).timestamp())
        for bad in ("soon", "25:00", "10.30"):
            with self.assertRaises(ValueError):
                start_time(bad, now)

    def test_waves(self):
        now = datetime(2026, 12, 26, 15, 0)
        at = lambda *a: datetime(2026, 12, *a).timestamp()
        self.assertEqual(wave_times("18:30, 14:00,2026-12-28 10:00, 6:30 pm,", now), [at(26, 18, 30), at(27, 14), at(28, 10)])
        self.assertEqual(wave_times(" ", now), [])
        for bad in ("soon", "18:30 19:30", "2026-12-25 10:00", "now"):
            with self.assertRaises(ValueError):
                wave_times(bad, now)


if __name__ == "__main__":
    unittest.main()
