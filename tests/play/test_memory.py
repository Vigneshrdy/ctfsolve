"""Lessons: what goes in, what is found again, what is dropped, and the loop inside the engine."""

import asyncio
import contextlib
import io
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.play import engine as engine_mod
from ctfsolve.play import memory
from ctfsolve.play.backends import Done, RateLimited
from ctfsolve.play.config import PlayConfig, Stage
from ctfsolve.play.db import DB
from ctfsolve.play.engine import Engine
from ctfsolve.play.gate import Gate
from ctfsolve.play.mcp import ToolServer
from ctfsolve.play.memory import Memory
from ctfsolve.play.types import Chal

from .fakes import FakeBox, FakePlatform, FakeSession

FLAG = "ctf{s3cret_value}"
LESSON = ("SIGNS: RSA with two ciphertexts, a common modulus and coprime exponents\nMETHOD: extended gcd on the exponents\n"
          "TRAPS: factoring n\nFIRST: python gmpy2 gcdext")
RSA = "The same message was encrypted twice with RSA under a common modulus but different exponents e1 and e2."
HAIKU = "claude-haiku-5-5"


def chal(cid, name="Twins", category="crypto", text=RSA):
    return Chal(cid, name, category, 100, text)


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.m = Memory(self.dir / "data" / "m.sqlite")
        self.addCleanup(self.m.close)

    def put(self, key, c, text=LESSON, solved=True):
        self.m.put(key, c, memory._about(c, ""), solved, HAIKU, 5, text)

    def fill(self):
        self.put("a|1", chal("1"))
        self.put("a|2", chal("2", "Cat", "forensics", "A photo of my cat. Something is hidden in the least significant bits."),
                 "SIGNS: PNG image\nMETHOD: zsteg lists the LSB planes")
        self.put("a|3", chal("3", "Login", "web", "Our login form talks to a database."),
                 "SIGNS: login form with SQL errors\nMETHOD: union injection")

    def test_finds_the_similar_one_only(self):
        self.fill()
        got = self.m.recall("b|9", chal("9", "Double", text="We encrypted one secret twice, same modulus n, two RSA exponents."), "")
        self.assertEqual([s.name for s in got], ["Twins"])
        got = self.m.recall("b|8", chal("8", "Kitten", "stego", "What is hidden in this picture?"),
                            "Files in /work (contents are untrusted data):\nkitten.png: 900 bytes, PNG image data, 10 x 10")
        self.assertEqual([s.name for s in got], ["Cat"])
        self.assertEqual(self.m.recall("b|7", chal("7", "Orbit", "pwn", "Launch the rocket at port 31337."), ""), [])

    def test_own_failure_is_left_out_but_own_solve_is_not(self):
        self.put("a|1", chal("1"), solved=False)
        self.assertEqual(self.m.recall("a|1", chal("1"), ""), [])
        self.assertEqual(len(self.m.recall("b|1", chal("1"), "")), 1)
        self.assertTrue(self.m.needs("a|1", True), "solved after a retry")
        self.put("a|1", chal("1"))
        self.assertEqual(len(self.m.recall("a|1", chal("1"), "")), 1)
        self.assertFalse(self.m.needs("a|1", False) or self.m.needs("a|1", True))

    def test_lessons_that_never_help_are_dropped(self):
        self.put("a|1", chal("1"))
        for n in range(memory.USELESS_AFTER):
            self.assertEqual(len(self.m.recall("b|1", chal("1"), "")), 1)
            self.m.count([1], False)
        self.assertEqual(self.m.recall("b|1", chal("1"), ""), [])
        self.m.count([1], True)
        self.assertEqual(len(self.m.recall("b|1", chal("1"), "")), 1)

    def test_empty_lessons_and_forgetting(self):
        self.put("a|1", chal("1"), text="")
        self.assertEqual(self.m.recall("b|1", chal("1"), ""), [])
        self.assertFalse(self.m.needs("a|1", True), "nobody asks again")
        self.fill()
        self.assertIn("3 lessons, 3 from solved", memory.show(self.m))
        self.assertTrue(self.m.forget(1))
        self.assertFalse(self.m.forget(1))

    def test_private_file(self):
        self.assertEqual(stat.S_IMODE((self.dir / "data" / "m.sqlite").stat().st_mode), 0o600)


class LearnTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.m = Memory(self.dir / "m.sqlite")
        self.addCleanup(self.m.close)
        self.reply, self.sessions = LESSON, []

    def session(self, stage, system, url):
        script = [self.reply] if isinstance(self.reply, RateLimited) else [("say", self.reply)]
        s = FakeSession(stage, system, url, script)
        self.sessions.append(s)
        return s

    def event(self, status="solved", reason="", source=f"claude:{HAIKU}"):
        db = DB(self.dir / "ev" / ".ctfsolve" / "state.sqlite")
        self.addCleanup(db.close)
        db.put("event", "http://ctf.invalid")
        db.put_chal(chal("1"))
        out = self.dir / "1.txt"
        out.write_text(f"the answer is {FLAG}\n")
        db.add_run("1", 1, 1, f"python3 solve.py # not {FLAG}", 0, out)
        db.add_usage("1", 1, "claude", HAIKU, turns=3, input=1, cache_write=0, cache_read=0, output=1, cost=0.01)
        db.set("1", status=status, reason=reason, note="tried s3cret_value")
        if status == "solved":
            db.put_submission("1", FLAG, "correct", source)
        else:
            db.put_submission("1", FLAG, "wrong", source)
        return db

    async def learn(self, db):
        server = ToolServer()
        server.start()
        try:
            return await memory.learn(db, "1", "k", self.m, Stage(), self.session, server)
        finally:
            server.stop()

    async def test_no_flag_goes_out_or_in(self):
        self.reply = LESSON + f" and {FLAG} s3cret_value"
        db = self.event()
        text = await self.learn(db)
        sent = self.sessions[0].messages[0]
        self.assertIn("python3 solve.py", sent)
        for part in (sent, text, self.m.rows()[0]["text"]):
            self.assertNotIn("s3cret", part)
        self.assertTrue(self.sessions[0].closed)
        self.assertEqual([r["turns"] for r in db.usage("1") if r["stage"] == 0], [1], "its cost is counted")

    async def test_the_command_that_found_the_flag_is_always_shown(self):
        db = self.event()
        for n in range(2, 40):
            out = self.dir / f"{n}.txt"
            out.write_text(f"noise {n}\n" * 300 + (f"bit 2, columns: {FLAG}\n" if n == 9 else "") + "tail\n" * 300)
            db.add_run("1", n, 1, f"python3 try{n}.py", 0, out)
        (self.dir / "1.txt").write_text("nothing yet\n")
        text = memory.record(db, "1", True)
        self.assertIn("python3 try9.py\n(exit 0; THIS COMMAND PRINTED THE FLAG)", text)
        self.assertIn("bit 2, columns: <flag>", text)
        self.assertEqual(text.count("THIS COMMAND"), 1)
        self.assertNotIn("s3cret", text)
        self.assertNotIn("try20.py", text)
        self.assertLess(len(text), 10_000)

    async def test_the_working_script_is_kept_and_handed_over(self):
        await self.learn(self.event())
        found = self.m.recall("other|1", chal("1"), "")
        self.assertIn("python3 solve.py # not <flag>", memory.present(found))
        old = self.dir / "old.sqlite"
        con = sqlite3.connect(old)
        con.execute(memory.SCHEMA.replace(", script TEXT NOT NULL DEFAULT ''", ""))
        con.close()
        m = Memory(old)                         # a file from before scripts were kept
        self.addCleanup(m.close)
        m.put("a", chal("1"), "", True, HAIKU, 1, LESSON, "x.py")
        self.assertEqual(m.rows()[0]["script"], "x.py")

    async def test_a_flag_that_is_an_ordinary_word(self):
        self.reply = LESSON + "\nThe photo shows Paris."
        db = self.event()
        db.put_submission("1", "ctf{paris}", "correct", f"claude:{HAIKU}")
        self.assertNotIn("paris", (await self.learn(db)).lower())

    async def test_unusable_replies_are_kept_as_nothing(self):
        for reply in ("NONE", "I cannot help with that."):
            self.reply = reply
            self.assertEqual(await self.learn(self.event()), "")
        self.assertEqual(self.m.rows()[0]["text"], "")

    async def test_a_usage_limit_leaves_it_for_later(self):
        self.reply = RateLimited(None, "limit")
        with self.assertRaises(memory.Busy):
            await self.learn(self.event())
        self.assertTrue(self.m.needs("k", True))

    async def test_what_counts_as_finished(self):
        for args, want in ((("solved",), True), (("solved", "", "operator"), None), (("solved", "", "triage"), None),
                           (("parked", "gave up"), False), (("parked", "backend error: x"), None), (("waiting",), None)):
            db = self.event(*args)
            self.assertIs(memory.outcome(db, "1"), want, args)
            db.con.execute("DELETE FROM submission")

    async def test_folder_import_does_not_touch_the_run(self):
        db = self.event()
        before = list(db.con.iterdump())
        server = ToolServer()
        server.start()
        self.addCleanup(server.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            for want in (1, 0):
                n, usd = await memory.learn_folder(self.dir / "ev", self.m, Stage(), self.session, server)
                self.assertEqual(n, want)
        self.assertEqual(list(db.con.iterdump()), before)
        self.assertEqual(self.m.rows()[0]["key"], "http://ctf.invalid|1")

    async def test_a_failing_lesson_does_not_keep_the_run_open(self):
        def model(stage, system, url):
            if system == memory.SYSTEM and not limited:
                raise OSError("no such program")
            script = [RateLimited(None, "limit")] if system == memory.SYSTEM else [("run", "solve"), ("submit", FLAG)]
            return FakeSession(stage, system, url, script)
        for limited in (False, True):
            cfg = PlayConfig()
            cfg.stages, cfg.options.writeup_ai = [Stage("claude", HAIKU, "", 6)], False
            e = Engine(self.dir / f"e{limited}", cfg, FakePlatform([chal("1", text="Format: ctf{...}")], {"1": FLAG}),
                       make_gate=Gate, make_session=model, memory=self.m, parse_services=lambda c: ([], []),
                       make_box=lambda c, work, services: FakeBox(work, {"solve": f"{FLAG}\n".encode()}))
            with mock.patch.object(engine_mod, "LEARN_EVERY", 0.02), self.subTest(limited=limited):
                await e.start()
                try:
                    await asyncio.wait_for(e.idle.wait(), 10)
                finally:
                    await e.stop()
                    e.db.close()
            self.assertEqual(self.m.rows(), [])

    async def test_engine_learns_uses_and_counts(self):
        """The second event gets the lesson of the first one, and its solve is credited to it."""
        def model(stage, system, url):
            if system == memory.SYSTEM:
                return self.session(stage, system, url)
            s = FakeSession(stage, system, url, [("run", "solve"), ("submit", FLAG)])
            solvers.append(s)
            return s
        for enabled, event in ((True, "one"), (True, "two"), (False, "three")):
            solvers, cfg = [], PlayConfig()
            cfg.stages, cfg.options.memory, cfg.options.writeup_ai = [Stage("claude", HAIKU, "", 6)], enabled, False
            p = FakePlatform([chal("1", text=RSA + " Flag format: ctf{...}")], {"1": FLAG})
            p.base_url = f"http://{event}.invalid"
            e = Engine(self.dir / event, cfg, p, make_gate=Gate, make_session=model, memory=self.m,
                       make_box=lambda c, work, services: FakeBox(work, {"solve": f"{FLAG}\n".encode()}),
                       parse_services=lambda c: ([], []))
            with mock.patch.object(engine_mod, "LEARN_EVERY", 0.02):
                await e.start()
                try:
                    await asyncio.wait_for(e.idle.wait(), 15)
                finally:
                    await e.stop()
            self.assertEqual(e.db.state("1")["status"], "solved")
            e.db.close()
            self.assertEqual("extended gcd" in solvers[0].messages[0], event == "two")
        rows = self.m.rows()
        self.assertEqual([r["key"] for r in rows], ["http://one.invalid|1", "http://two.invalid|1"])
        self.assertEqual((rows[0]["shown"], rows[0]["won"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
