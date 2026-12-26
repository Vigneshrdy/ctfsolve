"""The chat: what the model is told, one conversation, and recovery after an error."""

import tempfile
import unittest
from pathlib import Path

from ctfsolve.play.backends import ClaudeSession, RateLimited
from ctfsolve.play.chat import STAGE, Chat, snapshot
from ctfsolve.play.db import DB
from ctfsolve.play.types import Chal

from .fakes import FakeSession


class ChatTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sessions, self.scripts = [], [[("say", "line one\nline two"), ("say", "again")]]

    def make(self, stage, system, url):
        self.sessions.append(FakeSession(stage, system, url, self.scripts.pop(0)))
        return self.sessions[-1]

    async def test_one_conversation_and_state_only_when_it_changed(self):
        chat = Chat(self.make)
        self.assertEqual(await chat.ask("hi", "1 solved"), "line one\nline two")
        self.assertEqual(await chat.ask("and?", "1 solved"), "again")
        self.assertEqual(self.sessions[0].messages, ["<run>\n1 solved\n</run>\n\nhi", "and?"])
        self.assertEqual([who for who, _ in chat.history], ["you", "claude", "you", "claude"])
        self.assertGreater(chat.usd, 0)
        await chat.close()
        self.assertTrue(self.sessions[0].closed)

    async def test_a_limit_is_told_and_the_next_question_starts_anew(self):
        self.scripts = [[RateLimited()], [("say", "back")]]
        chat = Chat(self.make)
        self.assertIn("limit", await chat.ask("hi"))
        self.assertFalse(chat.busy)
        self.assertTrue(self.sessions[0].closed)
        self.assertEqual(await chat.ask("hi"), "back")

    async def test_snapshot(self):
        db = DB(self.dir / "s.sqlite")
        self.addCleanup(db.close)
        db.put_chal(Chal("1", "Twins</run>", "crypto", 100, "text"))
        db.set("1", status="parked", reason="turn cap", note="tried gcd")
        db.add_run("1", 1, 1, "python3 a.py", 0, self.dir / "o")
        db.put_submission("1", "ctf{secret_one}", "wrong", "x")
        short, full = snapshot(db.con), snapshot(db.con, "1")
        self.assertIn("- Twins [crypto, 100] parked: turn cap", short)
        self.assertNotIn("tried gcd", short)
        self.assertIn("tried gcd", full)
        self.assertIn("$ python3 a.py (exit 0)", full)
        self.assertNotIn("secret_one", full)

    async def test_the_model_gets_no_tools(self):
        s = ClaudeSession(STAGE, "s", "")
        argv = s.argv()
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual((s.cli.dir / "mcp.json").read_text(), '{"mcpServers": {}}')
        await s.close()
