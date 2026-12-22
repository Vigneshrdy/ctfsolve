"""Config round trip and validation, state database, event bus."""

import stat
import tempfile
import unittest
from pathlib import Path

from ctfsolve.play import config
from ctfsolve.play.bus import Bus
from ctfsolve.play.db import DB
from ctfsolve.play.types import Chal, Status


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.toml"

    def test_round_trip_keeps_every_value(self):
        cfg = config.PlayConfig()
        cfg.machines = [config.Machine("omen", "http://100.64.0.2:8765", 5)]
        cfg.filters.categories = ["web", 'odd "name"']
        cfg.stages[0].retries = 1
        cfg.stages[1].model = "local/some-model"
        cfg.prices = {"local/some-model": [0.0, 0.0, 0.0, 0.5]}
        config.save(cfg, self.path)
        self.assertEqual(config.load(self.path), cfg)

    def test_rejects_unknown_keys_wrong_types_and_expensive_haiku(self):
        for text in ('[limits]\nconcurency = 3\n', '[limits]\nconcurrency = "3"\n', '[limits]\nconcurrency = 0\n',
                     '[secrets]\ntoken = "x"\n', '[[stages]]\nmodel = "claude-haiku-5-5"\nmax_context = 100000\n',
                     '[[stages]]\nbackend = "other"\n', '[[stages]]\nbackend = "codex"\nmodel = "unpriced"\n',
                     '[prices]\nx = [1]\n'):
            self.path.write_text(text)
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                config.load(self.path)


class DBTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "s" / "state.sqlite"
        self.db = DB(self.path)
        self.addCleanup(self.db.close)

    def test_state_file_is_owner_only(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_refresh_keeps_progress_and_reports_new_material(self):
        c = Chal("1", "a", files=[Path("x.bin")], hints=[{"id": 1, "cost": 10, "content": None}])
        self.assertFalse(self.db.put_chal(c))
        self.db.set("1", status=Status.PARKED, stage=3, note="n")
        c.solves = 9
        self.assertFalse(self.db.put_chal(c), "a new solve count is not new material")
        c.hints[0]["content"] = "look closer"
        self.assertTrue(self.db.put_chal(c))
        st = self.db.state("1")
        self.assertEqual((st["status"], st["stage"], st["note"]), ("parked", 3, "n"))
        self.assertEqual(self.db.chal("1").hints, c.hints)

    def test_submission_is_unique_per_challenge(self):
        self.db.put_submission("1", "f{a}", "unknown")
        self.db.put_submission("1", "f{a}", "wrong")
        self.assertEqual([r["status"] for r in self.db.submissions("1")], ["wrong"])


class BusTest(unittest.TestCase):
    def test_broken_subscriber_does_not_stop_others(self):
        bus, got = Bus(), []
        bus.subscribe(lambda e: 1 / 0)
        off = bus.subscribe(got.append)
        with self.assertLogs("ctfsolve.play.bus", "ERROR"):
            bus.emit("log", "1", text="x")
            off()
            bus.emit("log", "1", text="y")
        self.assertEqual([e.data["text"] for e in got], ["x"])


if __name__ == "__main__":
    unittest.main()
