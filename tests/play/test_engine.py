"""Scheduler, stage caps, ladder, budget, resume, polling and operator actions, with a fake platform, box and model."""

import asyncio
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.play import engine as engine_mod
from ctfsolve.play import prompts, worker
from ctfsolve.play.backends import Done, Failed, RateLimited, Turn, Usage
from ctfsolve.play.config import PlayConfig, Stage
from ctfsolve.play.control import ConnectError
from ctfsolve.play.engine import Engine
from ctfsolve.play.gate import Gate
from ctfsolve.play.triage import TriageResult
from ctfsolve.play.types import Chal

from .fakes import FakeBox, FakePlatform, FakeSession

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"
FLAG = "ctf{r3al_answer}"
FIND = {"find": FLAG.encode() + b"\n"}
WIN = [("run", "find"), ("submit", FLAG)]


def chal(cid, **kw):
    kw.setdefault("description", "Flag format: ctf{...}")
    return Chal(cid, kw.pop("name", f"chal{cid}"), kw.pop("category", "misc"), kw.pop("points", 100), **kw)


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sessions: list[FakeSession] = []
        self.events = []
        self.candidates: list[str] = []
        self.briefed: list[str] = []
        FakeBox.live = 0

        async def fake_triage(c, box, db, **kw):
            self.briefed.append(c.id)
            return TriageResult("brief of " + c.name, list(self.candidates))
        self.enterContext(mock.patch.object(engine_mod, "triage", fake_triage))

    def config(self, **limits):
        cfg = PlayConfig()
        cfg.stages = [Stage("claude", HAIKU, "", 6, 0.05), Stage("claude", SONNET, "medium", 6, 0.5),
                      Stage("claude", OPUS, "high", 6, 2.0)]
        cfg.limits.global_usd = 0
        for k, v in limits.items():
            setattr(cfg.limits, k, v)
        return cfg

    def engine(self, platform, scripts, cfg=None, resume=False, gate=Gate, outputs=FIND):
        """`scripts` maps a model to its steps, or is a function (model) -> steps."""
        def make_session(stage, system, url):
            steps = scripts(stage.model) if callable(scripts) else scripts.get(stage.model, [])
            s = FakeSession(stage, system, url, steps)
            self.sessions.append(s)
            return s
        e = Engine(self.root, cfg or self.config(), platform, resume=resume, make_gate=gate,
                   make_box=lambda c, work, services: FakeBox(work, outputs), make_session=make_session,
                   parse_services=lambda c: ([], []))
        e.bus.subscribe(self.events.append)
        return e

    async def finish(self, e, timeout=15):
        await e.start()
        try:
            await asyncio.wait_for(e.idle.wait(), timeout)
        finally:
            await e.stop()

    def status(self, e, cid):
        return e.db.state(cid)["status"]

    def models(self):
        return [s.stage.model for s in self.sessions]


class SolveTest(Base):
    async def test_solve_records_flag_writeup_and_stops_everything(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        e = self.engine(p, {HAIKU: WIN})
        await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertEqual(p.sent, [("1", FLAG)])
        entry, = json.loads((self.root / "flags.json").read_text())
        self.assertEqual((entry["flag"], entry["model"], entry["category"]), (FLAG, HAIKU, "misc"))
        self.assertGreater(entry["tokens"], 0)
        self.assertEqual(stat.S_IMODE((self.root / "flags.json").stat().st_mode), 0o600)
        self.assertIn(FLAG, (self.root / "misc" / "chal1" / "writeup.md").read_text())
        self.assertTrue(self.sessions[0].closed and p.closed)
        self.assertEqual(FakeBox.live, 0)

    async def test_one_triage_flag_is_submitted_without_a_model(self):
        self.candidates = [FLAG]
        real = Gate.submit

        async def with_evidence(gate, cid, raw, *, source, manual=False):
            return await real(gate, cid, raw, source=source, manual=True)
        with mock.patch.object(Gate, "submit", with_evidence):
            e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {})
            await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertEqual(self.sessions, [])

    async def test_several_triage_flags_are_not_guessed(self):
        self.candidates = [FLAG, "ctf{other_one}"]
        p = FakePlatform([chal("1")], {"1": FLAG})
        await self.finish(self.engine(p, {}))
        self.assertEqual(p.sent, [])
        self.assertTrue(self.sessions)

    async def test_wrong_flag_continues_in_the_same_session(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        outputs = {"a": b"ctf{looks_right}", **FIND}
        e = self.engine(p, {HAIKU: [("run", "a"), ("submit", "ctf{looks_right}"), ("run", "find"), ("submit", FLAG)]},
                        outputs=outputs, gate=lambda *a: Gate(*a, sleep=lambda s: asyncio.sleep(0)))
        await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertEqual(len(self.sessions), 1)

    async def test_invented_flag_is_never_sent(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        e = self.engine(p, {HAIKU: [("submit", FLAG), ("run", f"echo {FLAG}"), ("submit", FLAG)]})
        await self.finish(e)
        self.assertEqual(p.sent, [])
        self.assertEqual(self.status(e, "1"), "needs_you", "the proposal is kept for the operator")


class LadderTest(Base):
    async def test_escalates_with_note_then_parks(self):
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", "echo a")]})
        await self.finish(e)
        self.assertEqual(self.models(), [HAIKU, SONNET, OPUS])
        self.assertEqual(self.status(e, "1"), "parked")
        second = self.sessions[1].messages[0]
        self.assertIn(FakeSession.note, second)
        self.assertIn("brief of chal1", second)
        self.assertNotIn("echo a", second, "the transcript is not carried over")
        self.assertEqual(len({s.system for s in self.sessions}), 1, "the system prompt must stay byte-identical")
        self.assertEqual(self.briefed, ["1"], "triage runs once")

    async def test_turn_cap_stops_tools_and_asks_for_note(self):
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", f"echo {i}") for i in range(30)]})
        await self.finish(e)
        self.assertEqual(e.db.usage("1")[0]["turns"], 7, "six capped turns and one for the note")
        self.assertIn("turn cap 6", [ev.data.get("reason") for ev in self.events])

    async def test_budget_cap_ends_stage(self):
        with mock.patch.object(FakeSession, "usage", Usage(2, 200_000, 0, 0)):      # $0.04 x 5 on Haiku's long tier
            e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", f"echo {i}") for i in range(30)]})
            await self.finish(e)
        self.assertLessEqual(e.db.usage("1")[0]["turns"], 2)

    async def test_same_command_three_times_ends_stage(self):
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", "echo a")] * 5})
        await self.finish(e)
        self.assertIn("same command 3 times", [ev.data.get("reason") for ev in self.events])

    async def test_no_new_information_ends_stage(self):
        cfg = self.config()
        cfg.stages[0].max_turns = 30
        steps = [("run", f"x{i}") for i in range(20)]      # different commands, same output
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: steps}, cfg)
        await self.finish(e)
        self.assertIn("no new information in 5 turns", [ev.data.get("reason") for ev in self.events])

    async def test_last_stage_waits_for_all_earlier_stages(self):
        e = self.engine(FakePlatform([chal(str(i)) for i in range(4)], {}), {}, self.config(concurrency=2))
        await self.finish(e)
        models = self.models()
        self.assertEqual(len(models), 12)
        self.assertEqual(set(models[-4:]), {OPUS})

    async def test_order_prefers_many_solves_then_few_points(self):
        chals = [chal("1", solves=2, points=50), chal("2", solves=90, points=400), chal("3", solves=90, points=100)]
        e = self.engine(FakePlatform(chals, {}), {}, self.config(concurrency=1))
        await self.finish(e)
        self.assertEqual(self.briefed, ["3", "2", "1"])

    async def test_refusal_is_recorded_and_not_retried(self):
        refusal = [Turn(Usage(1, 1, 1, 1), HAIKU, "", "refusal"), Done("no", refused=True)]
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: refusal})
        await self.finish(e)
        self.assertEqual((self.status(e, "1"), len(self.sessions)), ("refused", 1))

    async def test_parallel_up_to_the_cap(self):
        peak = 0

        class Slow(FakeBox):
            async def exec(self, cmd, timeout=60):
                nonlocal peak
                peak = max(peak, FakeBox.live)
                await asyncio.sleep(0.05)
                return await super().exec(cmd, timeout)
        cfg = self.config(concurrency=3)
        cfg.stages = cfg.stages[:1]
        e = self.engine(FakePlatform([chal(str(i)) for i in range(8)], {}), {HAIKU: [("run", "echo a")]}, cfg)
        e.make_box = lambda c, work, services: Slow(work, {})
        await self.finish(e)
        self.assertEqual(peak, 3)


class LimitsTest(Base):
    async def test_usage_limit_lowers_concurrency_and_keeps_the_stage(self):
        left = [1]

        def scripts(model):
            return [RateLimited(None, "limit")] if left and left.pop() else WIN
        with mock.patch.object(engine_mod, "LIMIT_WAIT", (0.2,)):
            e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), scripts)
            await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertEqual(self.models(), [HAIKU, HAIKU])
        self.assertEqual(e.slots, 3)

    async def test_global_budget_stops_new_work_but_keeps_polling(self):
        cfg = self.config(concurrency=1, global_tokens=1000)
        p = FakePlatform([chal("1"), chal("2")], {})
        e = self.engine(p, {HAIKU: [("run", "echo a"), ("run", "echo b")]}, cfg)
        await self.finish(e)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.status(e, "1"), "waiting")
        self.assertEqual(self.status(e, "2"), "new")
        self.assertTrue(any("still polling" in ev.data.get("text", "") for ev in self.events))

    async def test_backend_errors_are_retried_then_parked(self):
        with mock.patch.object(engine_mod, "ERROR_LIMIT", 2), mock.patch.object(engine_mod, "ERROR_WAIT", 0.05):
            e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [Failed("boom")]})
            await self.finish(e)
        self.assertEqual((self.status(e, "1"), len(self.sessions)), ("parked", 2))


class ResumeTest(Base):
    async def test_resume_continues_the_stage_and_never_resubmits(self):
        class Hang(FakeBox):
            async def exec(self, cmd, timeout=60):
                if cmd == "hang":
                    await asyncio.sleep(3600)
                return await super().exec(cmd, timeout)
        p = FakePlatform([chal("1"), chal("2")], {"1": FLAG})
        cfg = self.config(concurrency=1)
        steps = [WIN, [("run", "echo a")], [("run", "hang")]]
        e = self.engine(p, lambda m: steps[len(self.sessions)], cfg)
        e.make_box = lambda c, work, services: Hang(work, FIND)
        await e.start()
        while len(self.sessions) < 3:                       # 1 solved, 2 now at its second stage
            await asyncio.sleep(0.01)
        await e.stop()
        self.assertEqual(self.status(e, "2"), "solving")
        self.assertEqual(FakeBox.live, 0)
        e.db.close()
        with self.assertRaises(ConnectError):
            self.engine(p, {}, cfg)
        self.sessions.clear()
        sent = list(p.sent)
        e = self.engine(p, {}, cfg, resume=True)
        await self.finish(e)
        self.assertEqual(self.models(), [SONNET, OPUS])
        self.assertEqual(self.briefed.count("2"), 1)
        self.assertEqual(p.sent, sent)

    async def test_unanswered_flag_is_settled_without_a_model(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        e = self.engine(p, {})
        e.db.put_chal(p.chals["1"])
        e.db.set("1", status="solving", stage=2)
        e.db.put_submission("1", FLAG, "queued", "claude:" + HAIKU)
        await self.finish(e)
        self.assertEqual((self.status(e, "1"), self.sessions), ("solved", []))
        self.assertEqual(json.loads((self.root / "flags.json").read_text())[0]["model"], HAIKU)


class PollTest(Base):
    async def start(self, p, scripts, **limits):
        cfg = self.config(**limits)
        e = self.engine(p, scripts, cfg)
        cfg.limits.poll_seconds = 0.05
        await e.start()
        self.addAsyncCleanup(e.stop)
        return e

    async def until(self, check, timeout=10):
        async def wait():
            while not check():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(), timeout)

    async def test_teammate_solve_stops_the_solver(self):
        p = FakePlatform([chal("1")], {})
        gate = asyncio.Event()

        class Stuck(FakeBox):
            async def exec(self, cmd, timeout=60):
                gate.set()
                await asyncio.sleep(3600)
        e = self.engine(p, {HAIKU: [("run", "x")]})
        e.make_box = lambda c, work, services: Stuck(work, {})
        e.cfg.limits.poll_seconds = 0.05
        await e.start()
        self.addAsyncCleanup(e.stop)
        await gate.wait()
        p.chals["1"].solved = True
        await self.until(lambda: self.sessions[0].closed and FakeBox.live == 0)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertFalse((self.root / "flags.json").exists())

    async def test_new_challenge_and_new_hint_reopen_work(self):
        p = FakePlatform([chal("1", hints=[{"id": 1, "cost": 0, "content": None}])], {})
        e = await self.start(p, {})
        await self.until(lambda: e.db.chal("1") and self.status(e, "1") == "parked")
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.sessions), 3, "a parked challenge stays parked")
        p.chals["1"].hints = [{"id": 1, "cost": 0, "content": "look at byte 7"}]
        p.chals["2"] = chal("2")
        await self.until(lambda: len(self.sessions) >= 9 and self.status(e, "2") == "parked")
        self.assertTrue(any("look at byte 7" in s.messages[0] for s in self.sessions))


class OperatorTest(PollTest):
    async def test_pause_skip_retry_hint(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        e = await self.start(p, lambda m: [("run", "echo a")])
        await self.until(lambda: e.db.chal("1") and self.status(e, "1") == "parked")
        await e.pause(True)
        self.assertTrue(e.paused())
        self.assertEqual(await e.hint("1", "try xor"), "saved; challenge reopened")
        count = len(self.sessions)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.sessions), count)
        await e.pause(False)
        await self.until(lambda: len(self.sessions) > count)
        self.assertIn("try xor", self.sessions[count].messages[0])
        self.assertEqual(await e.skip("1"), "skipped")
        await self.until(lambda: "1" not in e.active)
        self.assertEqual(self.status(e, "1"), "skipped")
        self.assertIn("Correct", await e.submit("1", FLAG))
        self.assertEqual(self.status(e, "1"), "solved")

    async def test_race_is_off_by_default_and_limited_to_two(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        hold = asyncio.Event()

        class Slow(FakeBox):
            async def exec(self, cmd, timeout=60):
                if cmd == "slow":
                    await hold.wait()
                return await super().exec(cmd, timeout)
        e = self.engine(p, lambda m: [("run", "slow")] if m == HAIKU else WIN)
        e.make_box = lambda c, work, services: Slow(work, FIND)
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: self.sessions)
        self.assertIn("off", await e.race("1"))
        e.cfg.options.race = True
        self.assertIn(SONNET, await e.race("1"))
        self.assertIn("already", await e.race("1"))
        await self.until(lambda: self.status(e, "1") == "solved" and not e.active)
        self.assertEqual(json.loads((self.root / "flags.json").read_text())[0]["model"], SONNET)


class IntakeTest(Base):
    async def test_challenges_that_need_a_person(self):
        chals = [chal("1", type="dynamic_docker"), chal("2", description="Click Start Instance to begin"),
                 chal("3", category="Web Exploitation", description="Report the page to the admin bot"),
                 chal("4", missing_files=["big.zip"])]
        e = self.engine(FakePlatform(chals, {}), {})
        await self.finish(e)
        self.assertEqual({self.status(e, c.id) for c in chals}, {"needs_you"})
        self.assertTrue(all(e.db.state(c.id)["reason"] for c in chals))
        self.assertEqual(self.sessions, [])

    async def test_filters_and_solved(self):
        cfg = self.config()
        cfg.filters.categories = ["crypto"]
        chals = [chal("1"), chal("2", category="Crypto"), chal("3", category="crypto", solved=True)]
        e = self.engine(FakePlatform(chals, {}), {}, cfg)
        await self.finish(e)
        self.assertEqual([self.status(e, i) for i in "123"], ["skipped", "parked", "solved"])


class PromptTest(unittest.TestCase):
    def test_system_prompt_is_short(self):
        self.assertLess(len(prompts.SYSTEM) / 3.5, 500)

    def test_hints_fit_their_category(self):
        for cat, want in (("Web Exploitation", "web"), ("PWN", "pwn"), ("Binary Exploitation", "pwn"),
                          ("Reverse Engineering", "rev"), ("Cryptography", "crypto"), ("Steganography", "stego"),
                          ("Digital Forensics", "forensics"), ("OSINT", "osint"), ("whatever", "misc")):
            self.assertEqual(prompts.kind(cat), want, cat)
        self.assertTrue(all(h.count("\n") < 5 for h in prompts.HINTS.values()))


class HostFilesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_container_symlinks_cannot_redirect_host_writes(self):
        victim = self.dir / "victim"
        victim.mkdir()
        (victim / "1.txt").write_text("keep")
        work = self.dir / "work"
        work.mkdir()
        (work / "out").symlink_to(victim)
        with self.assertRaises(OSError):
            worker.safe_write(work, "1.txt", b"x")
        (work / "out").unlink()
        (work / "out").mkdir()
        (work / "out" / "1.txt").symlink_to(victim / "1.txt")
        worker.safe_write(work, "1.txt", b"x")
        self.assertEqual((victim / "1.txt").read_text(), "keep")
        self.assertEqual((work / "out" / "1.txt").read_bytes(), b"x")

    def test_staging_keeps_same_named_files_and_solver_changes(self):
        for d in "ab":
            (self.dir / d).mkdir()
            (self.dir / d / "x.txt").write_text(d)
        c = chal("1", files=[self.dir / "a" / "x.txt", self.dir / "b" / "x.txt"])
        work = self.dir / "w"
        worker.stage_files(c, work)
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["1_x.txt", "x.txt"])
        (work / "x.txt").write_text("changed")
        worker.stage_files(c, work)
        self.assertEqual((work / "x.txt").read_text(), "changed")


if __name__ == "__main__":
    unittest.main()
