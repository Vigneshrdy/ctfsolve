"""The comparison report: what counts as a solve, a cost and a complete measurement. No network or tokens."""

import contextlib
import hashlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HAIKU = "claude-haiku-5-5"


@unittest.skipUnless(importlib.util.find_spec("textual"), "needs the environment of `play`")
class CompareTest(unittest.TestCase):
    def setUp(self):
        from benchmarks import compare
        self.m = compare
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.out / "sample.json").write_text(json.dumps([{"id": "1", "name": "n", "category": "misc", "points": 1}]))
        (self.out / "new.wall.txt").write_text("1")

    def old(self, status="solved", calls=((HAIKU, 10, 1000, 0, 0),), won=True):
        base = self.out / "old" / "c1"
        (base / "work" / "c1").mkdir(parents=True)
        (self.out / "old" / "wall.txt").write_text("1")
        if status:
            (base / "work" / "c1" / "run.json").write_text(json.dumps({"status": status}))
        with contextlib.closing(sqlite3.connect(base / "state.sqlite")) as db, db:
            db.execute("CREATE TABLE model_call(model, input, cache_write, cached, output)")
            db.execute("CREATE TABLE submission(status)")
            db.executemany("INSERT INTO model_call VALUES(?,?,?,?,?)", calls)
            db.executemany("INSERT INTO submission VALUES(?)", [("correct",)] * won)

    def new(self, status="solved", calls=((HAIKU, 10, 1000, 0, 0),), won=True, unreported=None, chal=None):
        from ctfsolve.play.db import DB
        from ctfsolve.play.types import Chal
        db = DB(self.out / "new" / ".ctfsolve" / "state.sqlite")
        db.put_chal(chal or Chal("1", "n"))
        db.set("1", status=status)
        for model, i, w, r, o in calls:
            db.add_usage("1", 1, "claude", model, turns=1, input=i, cache_write=w, cache_read=r, output=o, cost=0)
        if won:
            db.put_submission("1", "x", "correct")
        if unreported:
            db.reserve("1/2/abc", unreported)
            db.settle("1/2/abc")
        db.close()

    def report(self):
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.m.report(self.out)
        return said.getvalue()

    def test_equal_usage_costs_the_same_whatever_was_recorded(self):
        calls = ((HAIKU, 150_000, 0, 0, 10), ("claude-sonnet-5", 1000, 0, 0, 10))
        self.old(calls=calls)
        self.new(calls=calls)
        self.report()
        c, = json.loads((self.out / "result.json").read_text())["challenges"]
        self.assertEqual(c["old"]["usd"], c["new"]["usd"])
        self.assertGreater(c["old"]["usd"], 0.07, "the long prompt price of Haiku applies to both")

    def test_a_failed_measurement_gives_no_totals(self):
        self.old(status=None)
        self.new(status="waiting", won=False)
        text = self.report()
        self.assertIn("old: INCOMPLETE", text)
        self.assertIn("new: INCOMPLETE", text)

    def test_a_solve_must_be_its_own_and_within_the_limits(self):
        fine, opus = ((HAIKU, 1, 1, 1, 1),), "claude-opus-5-6"
        cases = {"fine": (fine, True, 1), "not its own": (fine, False, 0), "turns": (fine * 31, True, 0),
                 "tokens": (((HAIKU, 1, 0, 300_000, 0),), True, 0), "dollars": (((opus, 0, 0, 0, 60_000),), True, 0)}
        base = self.out
        for name, (calls, won, solved) in cases.items():
            with self.subTest(name):
                self.out = base / name
                self.out.mkdir()
                for f in ("sample.json", "new.wall.txt"):
                    (self.out / f).write_text((base / f).read_text())
                self.old(calls=calls, won=won)
                self.new(calls=calls, won=won)
                text = self.report()
                for arm in ("old", "new"):
                    self.assertIn(f"{arm}: {solved}/1 solved", text)

    def test_both_get_the_same_input_or_there_is_no_report(self):
        from ctfsolve.play.types import Chal
        src = self.out / "a.bin"
        src.write_bytes(b"x")
        c = Chal("1", "n", "misc", 1, "Find it", connection_info="nc h 1", files=[src],
                 hints=[{"content": "look"}, {"content": None}])
        out = self.out / "run"
        with mock.patch.object(self.m, "_listing", mock.AsyncMock(return_value=[c])), \
                mock.patch.object(self.m, "QUOTA", {"misc": 1}), mock.patch.object(self.m, "ROOT", self.out), \
                contextlib.redirect_stdout(io.StringIO()):
            self.m.select(out)
        given = out / "challenges" / "c1"
        self.assertEqual((given / self.m.TEXT).read_text(), "Find it\n\nConnection: nc h 1\n\nHint: look\n")
        self.assertEqual(json.loads((given / "challenge.json").read_text())["files"], [self.m.TEXT, "a.bin"])
        entry, = json.loads((out / "sample.json").read_text())
        for name, digest in entry["inputs"].items():
            self.assertEqual(hashlib.sha256((given / name).read_bytes()).hexdigest(), digest)
        self.assertEqual(set(entry["inputs"]), {self.m.TEXT, "a.bin"})
        self.out = out
        (out / "new.wall.txt").write_text("1")
        self.old()
        self.new(chal=c)
        self.assertIn("new: 1/1 solved", self.report())
        src.write_bytes(b"changed on the platform")
        with self.assertRaisesRegex(SystemExit, "same input"):
            self.report()

    def test_unresolved_spending_is_shown(self):
        self.old(calls=(("some-model", 1, 1, 1, 1),))
        self.new(unreported=0.5)
        text = self.report()
        self.assertIn("1 turns of a model without a price", text)
        self.assertIn("up to $0.500 more was spent and never reported by 1/2", text)

    def test_only_a_fresh_player_may_run(self):
        def api(config=403, solves=(), me=5):
            answers = {"/api/v1/configs": (config, {}), "/api/v1/users/me": (200, {"data": {"id": me}}),
                       "/api/v1/users/me/solves": (200, {"data": list(solves)})}
            return mock.patch.object(self.m, "_api", answers.get)
        for bad in ({"config": 200}, {"config": 500}, {"config": 404}, {"solves": [1]}):
            with self.subTest(bad), api(**bad), self.assertRaises(SystemExit):
                self.m._fresh_player(self.out, "old")
        with api():
            self.m._fresh_player(self.out, "old")
            with self.assertRaises(SystemExit):
                self.m._fresh_player(self.out, "new")
        with api(me=6):
            self.m._fresh_player(self.out, "new")


if __name__ == "__main__":
    unittest.main()
