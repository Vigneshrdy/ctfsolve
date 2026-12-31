"""Writeups from a recorded run, with a scripted model."""

import asyncio
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.play import engine as engine_mod
from ctfsolve.play import memory, writeup
from ctfsolve.play.backends import RateLimited
from ctfsolve.play.config import PlayConfig, Stage
from ctfsolve.play.db import DB
from ctfsolve.play.engine import Engine
from ctfsolve.play.gate import Gate
from ctfsolve.play.mcp import ToolServer
from ctfsolve.play.types import Chal

from .fakes import FakeBox, FakePlatform, FakeSession

FLAG, OTHER = "ctf{r3al_answer}", "ctf{an0ther_one}"
MODEL = "claude-sonnet-5-6"
GOOD = "Here it is:\n\n" + "\n\n".join(f"## {h}\nText about it." for h in (
    "Summary", "Challenge", "First look", "The weakness", "Solution", "What did not work", "Takeaways"))
NOTES = "\n\n".join(f"## {h}\nText about it." for h in (
    "Status", "Challenge", "What is known", "What was tried", "Where it is stuck", "How to continue"))
SCRIPT = "cat > /work/solve.py <<'E'\nprint(pow(c, d, n))\nE"


class WriteupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.replies, self.sessions = {writeup.SOLVED: ("say", GOOD), writeup.OPEN: ("say", NOTES)}, []
        self.cfg = PlayConfig()
        self.out = self.dir / "out"

    def session(self, stage, system, url):
        s = FakeSession(stage, system, url, [self.replies[system]])
        self.sessions.append(s)
        return s

    def event(self):
        """1 solved, 2 parked, 3 never tried, 4 solved by a teammate."""
        db = DB(self.dir / "ev" / ".ctfsolve" / "state.sqlite")
        self.addCleanup(db.close)
        db.put("event", "http://ctf.invalid")
        for i, name in enumerate(("Easy | RSA", "Hard/../one", "Untouched", "Theirs"), 1):
            db.put_chal(Chal(str(i), name, "crypto", 100 * i, solves=7, description="Read it. Flag format: ctf{...}"))
        n = 0
        for cid, commands in (("1", [(SCRIPT, ""), ("ls", "a b"), ("cd /work && python3 solve.py", f"out: {FLAG}")]),
                              ("2", [("strings f", f"nothing, but {OTHER}"), ("binwalk f", "```\nfake fence")]),
                              ("4", [("echo", "try")])):
            for cmd, out in commands:
                n += 1
                path = self.dir / f"{n}.txt"
                path.write_text(out)
                db.add_run(cid, db.next_run(cid), 1, cmd, 0, path)
            db.add_usage(cid, 1, "claude", MODEL, turns=3, input=10, cache_write=0, cache_read=0, output=5, cost=0.01)
        db.put_submission("1", FLAG, "correct", f"claude:{MODEL}")
        db.put_submission("2", OTHER, "wrong", f"claude:{MODEL}")
        for cid, status, reason in (("1", "solved", ""), ("2", "parked", f"no idea; {OTHER} is wrong"), ("3", "skipped", ""), ("4", "solved", "")):
            db.set(cid, status=status, reason=reason, note="the key is short")
        return db

    async def folder(self, make=True, only=()):
        server = ToolServer()
        server.start()
        try:
            return await writeup.write_folder(self.dir / "ev", self.out, self.cfg, self.session if make else None, server, only)
        finally:
            server.stop()

    def text(self, name):
        return next(self.out.glob(f"crypto/{name}.md")).read_text()

    async def test_every_challenge_gets_one(self):
        self.event()
        done = await self.folder()
        self.assertEqual((done["model"], done["plain"], done["kept"]), (3, 1, 0))
        self.assertGreater(done["usd"], 0)
        won, lost, none, theirs = (self.text(n) for n in ("Easy_RSA", "Hard_.._one", "Untouched", "Theirs"))
        self.assertTrue(won.startswith("# Easy \\| RSA\n"))
        self.assertLess(won.index("## Summary"), won.index("## Full solve script"))
        self.assertNotIn("Here it is", won)
        self.assertIn(f"| Flag | `{FLAG}` |", won)
        self.assertEqual(won.count(FLAG), 1, "only in the header")
        self.assertIn("print(pow(c, d, n))", won[won.index("## Full solve script"):won.index("## Command log")])
        self.assertIn("## How to continue", lost)
        self.assertIn("NOT solved: no idea", lost)
        self.assertIn("````", lost, "output with a fence cannot end ours")
        self.assertNotIn("| Flag |", lost + none + theirs)
        self.assertIn("not attempted", none)
        self.assertIn("NOT solved by us", theirs)
        self.assertNotIn(OTHER, won + lost + none + theirs)
        for s in self.sessions:
            self.assertNotIn(FLAG, s.messages[0])
            self.assertNotIn(OTHER, s.messages[0])
            self.assertEqual(s.stage.model, self.cfg.stages[0].model, "the writeup uses the cheapest stage")
        index = (self.out / "README.md").read_text()
        self.assertIn("1 solved, 3 not solved", index)
        self.assertNotIn(FLAG, index)
        self.assertLess(index.index("Easy"), index.index("Hard"))
        for path in self.out.rglob("*.md"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertTrue(path.resolve().is_relative_to(self.out.resolve()))

    async def test_written_again_only_when_there_is_news(self):
        db = self.event()
        await self.folder(make=False)
        self.assertEqual(self.sessions, [])
        self.assertIn("the key is short", self.text("Easy_RSA"))
        self.assertEqual((await self.folder())["model"], 3, "a model improves what was written without one")
        self.assertEqual((await self.folder())["kept"], 4)
        mine = self.out / "crypto" / "Hard_.._one.md"
        db.add_run("1", db.next_run("1"), 1, "ls", 0, self.dir / "none")
        db.add_run("2", db.next_run("2"), 1, "ls", 0, self.dir / "none")
        mine.write_text("my own words\n" + mine.read_text())
        done = await self.folder()
        self.assertEqual((done["model"], done["kept"]), (1, 3))
        self.assertTrue(mine.read_text().startswith("my own words"))

    async def test_a_bad_reply_leaves_the_record(self):
        self.event()
        self.replies[writeup.SOLVED] = ("say", "I cannot help with that.")
        self.replies[writeup.OPEN] = ("say", NOTES + "\n![x](http://evil.invalid/a.png)\n```python\nopen")
        done = await self.folder(only=("1", "2"))
        self.assertEqual((done["model"], done["plain"]), (1, 1))
        self.assertIn("## First look" if "## First look" in self.text("Easy_RSA") else "## Notes", self.text("Easy_RSA"))
        lost = self.text("Hard_.._one")
        self.assertNotIn("![", lost)
        self.assertIn("open\n```\n\n## Command log", lost)

    async def test_a_usage_limit_is_reported_and_keeps_the_rest(self):
        self.event()
        self.replies[writeup.OPEN] = RateLimited(None, "limit")
        with self.assertRaises(memory.Busy):
            await self.folder()
        self.assertIn("## Summary", self.text("Easy_RSA"))
        self.assertTrue((self.out / "README.md").exists())

    async def test_engine_writes_solved_and_parked(self):
        def model(stage, system, url):
            if system in self.replies:
                return self.session(stage, system, url)
            return FakeSession(stage, system, url, [("run", "find"), ("submit", FLAG)])
        chals = [Chal(str(i), f"chal{i}", "misc", 100, description="Flag format: ctf{...}") for i in (1, 2)]
        self.cfg.stages = [Stage("claude", MODEL, "", 4)]
        e = Engine(self.dir / "run", self.cfg, FakePlatform(chals, {"1": FLAG}), make_gate=Gate, make_session=model,
                   make_box=lambda c, work, services: FakeBox(work, {"find": f"{FLAG}\n".encode()}), parse_services=lambda c: ([], []))
        with mock.patch.object(engine_mod, "LEARN_EVERY", 0.02):
            await e.start()
            try:
                await asyncio.wait_for(e.idle.wait(), 20)
            finally:
                await e.stop()
        folder = self.dir / "run" / "writeups"
        self.assertIn("## Takeaways", (folder / "misc" / "chal1.md").read_text())
        self.assertEqual(e.db.state("2")["status"] in writeup.ENDED, True)
        self.assertIn("## How to continue", (folder / "misc" / "chal2.md").read_text())
        self.assertIn("1 solved, 1 not solved", (folder / "README.md").read_text())
        self.assertEqual(len(self.sessions), 2, "each is written once")
        e.db.close()


if __name__ == "__main__":
    unittest.main()
