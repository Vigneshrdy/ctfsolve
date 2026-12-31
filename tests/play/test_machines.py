"""The engine with worker machines: real worker layer over loopback, fake containers and models. No Docker or tokens."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.play import engine as engine_mod
from ctfsolve.play import app, remote
from ctfsolve.play.backends import RateLimited
from ctfsolve.play.box import parse_services
from ctfsolve.play.config import ConfigError, Machine, PlayConfig, Stage
from ctfsolve.play.control import ConnectInfo
from ctfsolve.play.engine import Engine
from ctfsolve.play.gate import Gate
from ctfsolve.play.remote import RemoteMachine, WorkerNode
from ctfsolve.play.types import Chal

from .fakes import FakeBox, FakePlatform, FakeSession
from .test_remote import KEY, Box

FLAG = "ctf{r3al_answer}"
OUTPUTS = {"find": FLAG.encode() + b"\n"}
WIN = [("run", "find"), ("submit", FLAG)]
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-6"


class MachinesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (("BEAT", 0.05), ("GRACE", 1.0)):
            self.enterContext(mock.patch.object(remote, name, value))
        self.image = mock.AsyncMock(return_value=True)
        self.enterContext(mock.patch.object(remote, "_image_present", self.image))
        self.enterContext(mock.patch.object(remote.shutil, "which", lambda name: name))
        FakeBox.live = 0
        self.ran, self.events, self.nodes = [], [], {}
        self.live, self.most = {}, {}           # sessions open per machine, now and at the peak

    def session(self, name, stage, system, url, script):
        """Counts itself from its creation until it is closed."""
        self.ran.append((name, stage.model))
        s, live = FakeSession(stage, system, url, script), self.live.setdefault(name, set())
        live.add(s)
        self.most[name] = max(self.most.get(name, 0), len(live))
        close = s.close

        async def closed():
            await close()
            live.discard(s)
        s.close = closed
        return s

    async def node(self, name, scripts, cap=2):
        def make_session(stage, system, url):
            return self.session(name, stage, system, url, scripts(stage.model))
        node = WorkerNode("127.0.0.1:0", KEY, concurrency=cap, make_box=lambda c, work, services: Box(work, OUTPUTS),
                          make_session=make_session, parse_services=parse_services, state_dir=self.root / name)
        await node.serve()
        self.addAsyncCleanup(node.stop)
        self.nodes[name] = node
        return Machine(name, f"http://127.0.0.1:{node.address[1]}", cap)

    def engine(self, chals, answers, machines, local=0, scripts=lambda m: []):
        cfg = PlayConfig(stages=[Stage("claude", HAIKU, "", 6, 0.05), Stage("claude", SONNET, "", 6, 0.5)],
                         machines=machines)
        cfg.options.writeup_ai = False
        cfg.limits.concurrency, cfg.limits.global_usd = local, 0
        cfg.validate()
        self.platform = FakePlatform(chals, answers)
        self.platform.base_url = "http://192.0.2.1"

        def make_session(stage, system, url):
            return self.session("", stage, system, url, scripts(stage.model))
        e = Engine(self.root / "event", cfg, self.platform, make_gate=Gate,
                   make_box=lambda c, work, services: Box(work, OUTPUTS), make_session=make_session,
                   parse_services=lambda c: ([], []),
                   make_remote=lambda e, m: RemoteMachine(m, KEY, db=e.db, bus=e.bus, gate=e.gate, state=e.state))
        e.bus.subscribe(self.events.append)
        return e

    async def finish(self, e):
        await e.start()
        try:
            await asyncio.wait_for(e.idle.wait(), 20)
        finally:
            await e.stop()

    def chals(self, n):
        return [Chal(str(i), f"c{i}", "misc", 100, "Flag format: ctf{...}") for i in range(n)]

    def notices(self):
        return [ev.data["text"] for ev in self.events if ev.kind == "notice"]

    async def test_worker_solves_through_the_orchestrators_gate(self):
        m = await self.node("omen", lambda model: WIN if model == SONNET else [])
        e = self.engine(self.chals(1), {"0": FLAG}, [m])
        await self.finish(e)
        self.assertEqual(self.ran, [("omen", HAIKU), ("omen", SONNET)], "a challenge stays on its machine")
        self.assertEqual((e.db.state("0")["status"], self.platform.sent), ("solved", [("0", FLAG)]))
        self.assertTrue((self.root / "event" / "flags.json").exists())
        self.assertEqual((FakeBox.live, e.placed, self.nodes["omen"].places), (0, {}, {}), "the worker keeps nothing")

    async def test_work_is_spread_within_each_machines_cap(self):
        machines = [await self.node("a", lambda m: [], cap=1), await self.node("b", lambda m: [], cap=2)]
        e = self.engine(self.chals(8), {}, machines, local=1)
        await self.finish(e)
        self.assertEqual({name for name, _ in self.ran}, {"", "a", "b"})
        self.assertEqual((self.most["a"], self.most[""]), (1, 1))
        self.assertLessEqual(self.most["b"], 2)
        self.assertFalse(any(self.live.values()))
        self.assertEqual({e.db.state(str(i))["status"] for i in range(8)}, {"parked"})

    async def test_limit_on_one_machine_does_not_stop_the_other(self):
        machines = [await self.node("a", lambda m: [RateLimited(None, "limit")], cap=1),
                    await self.node("b", lambda m: [], cap=1)]
        with mock.patch.object(engine_mod, "LIMIT_WAIT", (3600,)):
            e = self.engine(self.chals(4), {}, machines)
            await e.start()
            self.addAsyncCleanup(e.stop)
            async with asyncio.timeout(20):
                while sum(e.db.state(str(i))["status"] == "parked" for i in range(4)
                          if e.db.chal(str(i))) < 3 or e.active:
                    await asyncio.sleep(0.02)
        self.assertEqual(sum(name == "a" for name, _ in self.ran), 1)
        self.assertEqual(sorted(e.db.state(str(i))["status"] for i in range(4)), ["parked"] * 3 + ["waiting"])

    async def test_saving_other_settings_keeps_a_reduced_limit(self):
        m = await self.node("a", lambda model: [], cap=4)
        e = self.engine(self.chals(1), {}, [Machine("a", m.url, 8)], local=1)
        self.addAsyncCleanup(e.stop)
        h = e.hosts["a"]
        await e._check(h)
        self.assertEqual((h.cap, h.slots), (4, 4), "the worker offers less than was configured")
        e._limit(mock.Mock(resets_at=None), h)
        e.cfg.look.accent = "#ff0000"
        await e.set_config(e.cfg)
        self.assertEqual((h.cap, h.slots), (4, 2))
        e.cfg.machines[0].concurrency = 1
        await e.set_config(e.cfg)
        self.assertEqual((h.cap, h.slots), (1, 1))

    async def test_what_was_spent_before_the_machine_was_lost_still_counts(self):
        begun = asyncio.Event()

        def first(model):
            return [("run", "a"), ("run", "b"), ("run", "c"), ("run", "hang")]
        m = await self.node("a", first, cap=1)
        e = self.engine(self.chals(1), {}, [m], scripts=lambda model: [("run", f"s{i}") for i in range(20)])
        e.bus.subscribe(lambda ev: begun.set() if ev.data.get("action") == "hang" else None)
        await e.start()
        self.addAsyncCleanup(e.stop)
        await asyncio.wait_for(begun.wait(), 10)
        e.hosts[""].cap = e.hosts[""].slots = 1
        await self.nodes["a"].stop()
        async with asyncio.timeout(20):
            while e.db.state("0")["stage"] < 2:
                await asyncio.sleep(0.02)
        turns = sum(u["turns"] for u in e.db.usage("0") if u["stage"] == 1)
        self.assertEqual(self.ran[:2], [("a", HAIKU), ("", HAIKU)])
        self.assertIn(turns, (6, 7), "one cap of six for both sessions, and a turn for the note")
        self.assertIn("turn cap 6", [ev.data.get("reason") for ev in self.events])

    async def test_lost_machine_hands_its_challenge_to_another(self):
        started = asyncio.Event()

        def hang(model):
            started.set()
            return [("run", "hang")]
        m = await self.node("a", hang, cap=1)
        e = self.engine(self.chals(1), {"0": FLAG}, [m], scripts=lambda model: WIN)
        await e.start()
        self.addAsyncCleanup(e.stop)
        await asyncio.wait_for(started.wait(), 10)
        e.hosts[""].cap = e.hosts[""].slots = 1
        await self.nodes["a"].stop()
        async with asyncio.timeout(20):
            while e.db.state("0")["status"] != "solved":
                await asyncio.sleep(0.02)
        self.assertEqual(self.ran, [("a", HAIKU), ("", HAIKU)])
        self.assertTrue(any("not used" in t for t in self.notices()))

    async def test_machine_without_the_cli_is_not_used(self):
        m = await self.node("a", lambda model: WIN)
        with mock.patch.object(remote.shutil, "which", lambda name: None):
            await self.finish(self.engine(self.chals(1), {}, [m], local=1))
        self.assertEqual({name for name, _ in self.ran}, {""})
        self.assertIn("machine a: not used: no claude CLI", " ".join(self.notices()) or "nothing was said")

    async def test_evidence_of_similar_ids_is_kept_apart(self):
        ids = ["7/a", "7_a", engine_mod.folder("7/a")]          # the last one is itself an id
        self.assertEqual(len({engine_mod.folder(i) for i in ids}), 3)
        chals = [Chal(cid, cid, "misc", 100, "Flag format: ctf{...}") for cid in ids]
        e = self.engine(chals, {}, [await self.node("a", lambda model: [("run", "find")])])
        await self.finish(e)
        paths = [r["evidence"] for c in chals for r in e.db.runs(c.id)]
        self.assertEqual((len(paths) >= 6, len(set(paths))), (True, len(paths)))

    async def test_machine_without_the_image_is_not_used(self):
        m = await self.node("a", lambda model: WIN)
        self.image.return_value = False
        await self.finish(self.engine(self.chals(1), {}, [m], local=1))
        self.assertEqual({name for name, _ in self.ran}, {""})
        self.assertIn("machine a: not used: no sandbox image", " ".join(self.notices()) or "nothing was said")

    def test_config(self):
        for bad in ([Machine("", "http://127.0.0.1:1")], [Machine("a"), Machine("a")], [Machine("a", concurrency=0)]):
            with self.assertRaises(ConfigError):
                PlayConfig(machines=bad).validate()
        cfg = PlayConfig(machines=[Machine("a", "http://100.64.0.2:1")])
        with mock.patch.dict("os.environ", clear=True), self.assertRaisesRegex(ConfigError, "CTFSOLVE_WORKER_KEY"):
            app.build(ConnectInfo("http://127.0.0.1:1", token="x"), cfg, out=self.root / "o", config_path=None,
                      resume=False, windows=False)


class DashboardWiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_starts_and_stops_with_the_run(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        platform = FakePlatform([], {})
        with mock.patch.object(app, "CTFPlatform", lambda *a, **kw: platform), \
                mock.patch.object(app, "cleanup", mock.AsyncMock()):
            e = app.build(ConnectInfo("http://192.0.2.1", token="x"), PlayConfig(), out=root / "o", config_path=None,
                          resume=False, windows=False, web="127.0.0.1:0")
            said = []
            e.bus.subscribe(lambda ev: said.append(ev.data.get("text", "")))
            await e.start()
        key = (root / "o" / ".ctfsolve" / "web.key").read_text()
        text = next(t for t in said if t.startswith("dashboard: "))
        self.assertNotIn(key, text)
        port = int(text.split("/login")[0].rpartition(":")[2])
        _, w = await asyncio.open_connection("127.0.0.1", port)
        w.close()
        await e.stop()
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


if __name__ == "__main__":
    unittest.main()
