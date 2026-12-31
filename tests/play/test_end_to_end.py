"""The real program (platform, triage, Docker sandbox, gate, engine, TUI) against a mock CTFd. Only the model is scripted,
so this costs no tokens."""

import asyncio
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from textual.widgets import DataTable

from ctfsolve.play import app, backends, box, memory, tui
from ctfsolve.play.config import PlayConfig, Stage
from ctfsolve.play.control import ConnectInfo

from .fakes import FakeSession
from .mock_ctfd import MockCTFd
from .test_box import PROBE, Listener, docker, host_addresses, image_ok

PLAIN, HIDDEN = "ctf{pl41n_in_the_file}", "ctf{x0r_with_0x2a_was_enough}"
FORMAT = "Flag format: ctf{...}"
DECODE = "python3 -c \"print(bytes(b ^ 42 for b in open('/work/secret.bin', 'rb').read()).decode())\""


@unittest.skipUnless(image_ok(), f"docker daemon or {box.IMAGE} image not available")
class EndToEndTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # On the bridge's address, so containers with an outside network can reach the platform.
        self.ctfd = self.enterContext(MockCTFd(host=docker("network", "inspect", "bridge", "-f",
                                                          "{{(index .IPAM.Config 0).Gateway}}")))
        host, port = self.ctfd.url.removeprefix("http://").split(":")
        others = [a for a in host_addresses() if ":" not in a and not a.startswith("127.") and a != host]
        if not others:
            self.skipTest("needs a second address for the challenge service")
        address = others[0]
        service = Listener(b"hello")
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        # Platform and service share this machine here, which is refused otherwise (see test_box).
        self.enterContext(mock.patch.object(box, "_is_this_machine", lambda ip: False))
        self.plain = str(self.ctfd.add_challenge("Plain", description=FORMAT, flag=PLAIN,
                                                 files={"note.txt": f"well done: {PLAIN}\n".encode()}))
        self.hidden = str(self.ctfd.add_challenge("Hidden", description=FORMAT, flag=HIDDEN, value=200,
                                                  connection_info=f"nc {address} {service.port}",
                                                  files={"secret.bin": bytes(b ^ 42 for b in HIDDEN.encode())}))
        self.hard = str(self.ctfd.add_challenge("Hard", description=FORMAT, flag="ctf{never_found}", value=300))
        self.info = ConnectInfo(self.ctfd.url, token=self.ctfd.token, rules_ok=True)
        self.cfg = PlayConfig()
        self.cfg.options.writeup_ai = False
        self.cfg.options.local_lab = True          # the service has a private address
        self.cfg.limits.auto = False
        self.cfg.stages = [Stage("claude", "claude-haiku-5-5", "", 6, 0.05)]
        self.sessions = []
        self.enterContext(mock.patch.dict(backends.SESSIONS, claude=self.session))
        self.control = []
        self.connect = f"import socket; s = socket.socket(); s.settimeout(3); print('errno', s.connect_ex(('{host}', {port})))"
        self.reach = f'python3 -c "{self.connect}"'
        self.ask = f"python3 - svc-{address.replace('.', '-')} {service.port} <<'EOF'\n{PROBE}\nEOF"

    def session(self, stage, system, url):
        session = FakeSession(stage, system, url, [])
        start = session.start

        async def scripted(message):
            if "Hidden" in message and system != memory.SYSTEM:
                session.script = [("submit", "ctf{invented_by_the_model}"), ("run", self.reach), ("run", DECODE),
                                  ("run", self.ask), ("submit", HIDDEN)]
                self.control.append(await asyncio.to_thread(
                    docker, "exec", f"{self.engine.boxes[self.hidden].name}-fwd0", "python3", "-c", self.connect))
            await start(message)
        session.start = scripted
        self.sessions.append(session)
        return session

    def build(self, info, cfg):
        self.engine = app.build(info, cfg, out=self.root / "event", config_path=None, resume=False, windows=False,
                                login=self.root / "login")
        return self.engine

    def check(self, db):
        sent = [flag for flag in (PLAIN, HIDDEN, "ctf{invented_by_the_model}")
                if any(s["flag"] == flag and s["status"] == "correct" for c in db.chals() for s in db.submissions(c.id))]
        self.assertEqual(sent, [PLAIN, HIDDEN])
        self.assertEqual(self.ctfd.count("POST", "/api/v1/challenges/attempt"), 2, "one request per real flag")
        self.assertEqual({c.name: db.state(c.id)["status"] for c in db.chals()},
                         {"Plain": "solved", "Hidden": "solved", "Hard": "parked"})
        self.assertEqual(sum(u["turns"] for u in db.usage(self.plain)), 0, "triage alone solved the plain one")
        self.assertGreater(sum(u["turns"] for u in db.usage(self.hidden)), 0)

    async def test_headless(self):
        engine = self.build(self.info, self.cfg)
        await engine.start()
        try:
            self.assertEqual(app.read_login(self.root / "login")["CTF_URL"], self.info.url)
            await asyncio.wait_for(engine.idle.wait(), 60)
            self.check(engine.db)
        finally:
            await engine.stop()
        replies = [m for s in self.sessions for m in s.messages]
        self.assertEqual(self.control, ["errno 0"], "the forwarder itself can reach the platform")
        self.assertTrue(any(m.startswith("GOT hello") for m in replies), "the solver reaches its service")
        tried = [m for m in replies if m.startswith("errno")]
        self.assertEqual(len(tried), 1)
        self.assertRegex(tried[0], "^errno [1-9]", "the platform is out of reach for the solver")
        flags = self.root / "event" / "flags.json"
        self.assertEqual(stat.S_IMODE(flags.stat().st_mode), 0o600)
        self.assertEqual({e["flag"] for e in json.loads(flags.read_text())}, {PLAIN, HIDDEN})
        self.assertEqual(len(list((self.root / "event").glob("writeups/*/*.md"))), 3, "also for the unsolved one")
        self.assertTrue(all(s.closed for s in self.sessions))
        for kind in ("container", "network"):
            left = await asyncio.create_subprocess_exec(
                "docker", kind, "ls", "-q", "--filter", f"label={box.RUN_LABEL}={engine.run_id}",
                *(["-a"] if kind == "container" else []), stdout=asyncio.subprocess.PIPE)
            self.assertEqual((await left.communicate())[0], b"", f"a {kind} was left behind")

    async def test_tui_drives_the_real_engine(self):
        program = tui.PlayApp(self.build, self.cfg, None, self.info)
        async with program.run_test(size=(160, 50)) as pilot:
            async with asyncio.timeout(60):
                while not (isinstance(program.screen, tui.Dashboard) and self.engine.idle.is_set()):
                    await pilot.pause(0.1)
            await pilot.pause(1)
            self.assertEqual(program.screen.query_one(DataTable).row_count, 3)
            rows = program.screen.rows
            self.assertEqual({r.name: r.status.value for r in rows.values()},
                             {"Plain": "solved", "Hidden": "solved", "Hard": "parked"})
            self.assertGreater(rows[self.hidden].tokens, 0)
            self.check(self.engine.db)
