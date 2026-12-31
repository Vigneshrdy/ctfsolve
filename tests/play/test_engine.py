"""Scheduler, stage caps, ladder, budget, resume, polling and operator actions, with a fake platform, box and model."""

import asyncio
import contextlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.play import app, backends, box
from ctfsolve.play import engine as engine_mod
from ctfsolve.play import prompts, worker
from ctfsolve.play.backends import CodexSession, Done, Failed, RateLimited, Turn, Usage
from ctfsolve.play.config import PlayConfig, Stage
from ctfsolve.play.control import ConnectError
from ctfsolve.play.db import DB
from ctfsolve.play.engine import Engine
from ctfsolve.play.gate import Gate
from ctfsolve.play.platform import AuthError, PlatformError
from ctfsolve.play.prices import cost_usd
from ctfsolve.play.triage import TriageResult
from ctfsolve.play.types import Chal, Service, Submit, SubmitResult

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

        self.proof = True           # triage recorded the output its candidates came from

        async def fake_triage(c, box, db, *, evidence_dir, **kw):
            self.briefed.append(c.id)
            path = evidence_dir / "triage.txt"
            path.write_text("\n".join(self.candidates) if self.proof else "")
            db.add_run(c.id, db.next_run(c.id), 0, "triage", 0, path)
            return TriageResult("brief of " + c.name, list(self.candidates))
        self.enterContext(mock.patch.object(engine_mod, "triage", fake_triage))

    async def until(self, check, timeout=10):
        async def wait():
            while not check():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(), timeout)

    def config(self, **limits):
        cfg = PlayConfig()
        cfg.stages = [Stage("claude", HAIKU, "", 6, 0.05), Stage("claude", SONNET, "medium", 6, 0.5),
                      Stage("claude", OPUS, "high", 6, 2.0)]
        cfg.limits.global_usd = 0
        cfg.options.writeup_ai = False          # these tests count the sessions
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
        row = e.db.state(cid)
        return row and row["status"]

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
        self.assertIn(FLAG, (self.root / "writeups" / "misc" / "chal1.md").read_text())
        self.assertTrue(self.sessions[0].closed and p.closed)
        self.assertEqual(FakeBox.live, 0)

    async def test_one_triage_flag_is_submitted_without_a_model(self):
        self.candidates = [FLAG]
        p = FakePlatform([chal("1")], {"1": FLAG})
        e = self.engine(p, {})
        await self.finish(e)
        self.assertEqual((self.status(e, "1"), p.sent, self.sessions), ("solved", [("1", FLAG)], []))

    async def test_triage_flag_without_recorded_output_is_not_sent(self):
        self.candidates, self.proof = [FLAG], False
        p = FakePlatform([chal("1")], {"1": FLAG})
        await self.finish(self.engine(p, {}))
        self.assertEqual(p.sent, [])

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
        with mock.patch.object(FakeSession, "usage", Usage(2, 100, 0, 100_000)):      # $0.05 of output, small context
            e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", f"echo {i}") for i in range(30)]})
            await self.finish(e)
        self.assertLessEqual(e.db.usage("1")[0]["turns"], 2)
        self.assertIn("budget cap $0.05", [ev.data.get("reason") for ev in self.events])

    async def test_context_cap_ends_stage(self):
        with mock.patch.object(FakeSession, "usage", Usage(2, 0, 85_000, 0)):         # $0.0009, above 80k tokens
            e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", f"echo {i}") for i in range(30)]})
            await self.finish(e)
        self.assertLessEqual(e.db.usage("1")[0]["turns"], 2)
        self.assertIn("context cap 80000", [ev.data.get("reason") for ev in self.events])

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

    async def test_errors_as_the_cli_reports_them(self):
        parse = lambda error: CodexSession(Stage("codex", "x"), "", "u/k").parse({"type": "turn.failed", "error": error})
        for error, status in (({"status": 429, "data": {}, "message": "slow"}, "waiting"),
                              ({"status": 500, "request_id": "429", "message": "server error"}, "parked")):
            with self.subTest(error=error), mock.patch.object(engine_mod, "ERROR_LIMIT", 1), \
                    mock.patch.object(engine_mod, "LIMIT_WAIT", (3600,)):
                self.root = self.root / "x"
                e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [parse(error)]})
                await e.start()
                self.addAsyncCleanup(e.stop)
                await self.until(lambda: self.briefed and self.status(e, "1") == status and not e.active)
                self.assertEqual(e.slots, 3 if status == "waiting" else 6)

    async def test_global_budget_stops_new_work_but_keeps_polling(self):
        cfg = self.config(concurrency=1, global_tokens=1000)
        p = FakePlatform([chal("1"), chal("2")], {})
        e = self.engine(p, {HAIKU: [("run", "echo a"), ("run", "echo b")]}, cfg)
        await self.finish(e)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.status(e, "1"), "waiting")
        self.assertEqual(self.status(e, "2"), "new")
        self.assertTrue(any("still polling" in ev.data.get("text", "") for ev in self.events))

    async def test_polling_goes_on_after_the_budget_stop(self):
        cfg = self.config(concurrency=1, global_tokens=1000)
        p = FakePlatform([chal("1"), chal("2")], {})
        e = self.engine(p, {HAIKU: [("run", "echo a")]}, cfg)
        cfg.limits.poll_seconds = 0.05
        await e.start()
        self.addAsyncCleanup(e.stop)
        await asyncio.wait_for(e.idle.wait(), 10)
        p.chals["2"].solved = True
        async with asyncio.timeout(5):
            while self.status(e, "2") != "solved":
                await asyncio.sleep(0.01)
        self.assertEqual(len(self.sessions), 1)

    async def test_no_session_starts_if_the_budget_ran_out_during_triage(self):
        cfg = self.config(global_tokens=1000)
        slow = asyncio.Event()

        class Late(FakeBox):
            async def start(box):
                if box.cid == "2":
                    await slow.wait()
                await super().start()
        e = self.engine(FakePlatform([chal("1"), chal("2")], {}), {HAIKU: [("run", "echo a")]}, cfg)

        def make(c, work, services):
            box = Late(work, {})
            box.cid = c.id
            return box
        e.make_box = make
        await e.start()
        self.addAsyncCleanup(e.stop)
        async with asyncio.timeout(10):
            while not self.sessions or "1" in e.active:
                await asyncio.sleep(0.01)
            slow.set()
            await e.idle.wait()
        self.assertEqual((len(self.sessions), self.status(e, "2")), (1, "waiting"))

    async def test_tokens_reported_after_the_solve_are_counted(self):
        with mock.patch.object(FakeSession, "late_usage", True):
            e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {HAIKU: WIN})
            await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertEqual(e.spent()[0], FakeSession.usage.total)
        self.assertEqual(e.db.get("unreported_usd", 0), 0)

    async def test_tokens_never_reported_count_against_the_budget(self):
        with mock.patch.object(FakeSession, "late_usage", True):
            e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", "echo a"), Failed("killed")]})
            with mock.patch.object(engine_mod, "ERROR_LIMIT", 1):
                await self.finish(e)
        self.assertAlmostEqual(e.db.get("unreported_usd"), 0.05)

    async def test_reservation_of_a_killed_process_counts_against_the_budget(self):
        cfg = self.config(global_usd=0.04)
        p = FakePlatform([chal("1")], {})
        hung = asyncio.Event()
        with mock.patch.object(FakeSession, "late_usage", True):
            e = self.engine(p, {HAIKU: [("run", "hang")]}, cfg)

            class Hang(FakeBox):
                async def exec(self, cmd, timeout=60):
                    hung.set()
                    await asyncio.sleep(3600)
            e.make_box = lambda c, work, services: Hang(work, {})
            await e.start()
            self.addAsyncCleanup(e.stop)
            await asyncio.wait_for(hung.wait(), 10)
            self.assertEqual(e._budget_reason(), "", "a running session does not stop itself")
            killed = self.root / "killed"           # what the disk holds at this moment
            (killed / ".ctfsolve").mkdir(parents=True)
            with sqlite3.connect(killed / ".ctfsolve" / "state.sqlite") as copy:
                e.db.con.backup(copy)
        self.root = killed
        self.sessions.clear()
        e = self.engine(p, {}, cfg, resume=True)
        await self.finish(e)
        self.assertEqual(self.sessions, [])
        self.assertAlmostEqual(e.db.get("unreported_usd"), 0.05)
        self.assertIn("global budget", e._budget_reason())

    async def test_pause_or_budget_during_the_setup_holds_the_session(self):
        for what in ("budget", "pause"):
            with self.subTest(what):
                self.root = self.root / "x"
                self.sessions.clear()
                e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {HAIKU: WIN}, self.config(global_usd=1))
                setup = asyncio.Event()
                go = asyncio.Event()

                async def slow(c, services, box=e._box):
                    if self.briefed.count("1") and e.db.state("1")["stage"]:
                        setup.set()
                        await go.wait()
                    return await box(c, services)
                self.briefed.clear()
                e._box = slow
                await e.start()
                self.addAsyncCleanup(e.stop)
                await asyncio.wait_for(setup.wait(), 10)
                if what == "pause":
                    await e.pause(True)
                else:
                    e.db.put("unreported_usd", 5)
                go.set()
                await asyncio.sleep(0.1)
                self.assertEqual(self.sessions, [])
                if what == "pause":
                    await e.pause(False)
                    async with asyncio.timeout(10):
                        while self.status(e, "1") != "solved":
                            await asyncio.sleep(0.01)
                else:
                    self.assertEqual(self.status(e, "1"), "waiting")

    async def test_pause_or_budget_after_the_last_check_of_the_engine_holds_the_session(self):
        for what in ("budget", "pause"):
            with self.subTest(what):
                self.root = self.root / "x"
                started, real = [], worker.StageRun.run
                e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {HAIKU: WIN}, self.config(global_usd=1))

                async def start(session, message):
                    started.append(message)
                    await session.send(message)

                async def run(stage_run, message):          # between the engine's check and the session's start
                    asyncio.get_running_loop().call_soon(
                        e.ready.clear if what == "pause" else lambda: e.db.put("unreported_usd", 5))
                    return await real(stage_run, message)
                with mock.patch.object(FakeSession, "start", start), mock.patch.object(worker.StageRun, "run", run):
                    await e.start()
                    self.addAsyncCleanup(e.stop)
                    await asyncio.sleep(0.3)
                    self.assertEqual(started, [])
                if what == "budget":
                    self.assertEqual(self.status(e, "1"), "waiting")
                else:
                    await e.pause(False)
                    await self.until(lambda: self.status(e, "1") == "solved")

    async def test_usage_and_its_reservation_change_together(self):
        """Whatever a crash leaves on disk holds the reservation or the usage, never neither."""
        seen, real = [], DB.add_usage

        def add(db, *a, **kw):
            with sqlite3.connect(self.root / ".ctfsolve" / "state.sqlite") as other:         # what survives if the process dies right here
                held = json.loads(other.execute("SELECT value FROM kv WHERE key='reserved'").fetchone()[0])
                seen.append((len(held), other.execute("SELECT COUNT(*) FROM usage").fetchone()[0]))
            real(db, *a, **kw)
        with mock.patch.object(FakeSession, "late_usage", True), mock.patch.object(DB, "add_usage", add):
            cfg = self.config()
            cfg.stages = cfg.stages[:1]
            await self.finish(self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("say", "a")]}, cfg))
        self.assertTrue(seen)
        self.assertEqual({held for held, _ in seen}, {1})

    async def test_idle_containers_are_limited_and_dropped_when_solved(self):
        p = FakePlatform([chal(str(i)) for i in range(4)], {})
        with mock.patch.object(engine_mod, "IDLE_BOXES", 2), mock.patch.object(engine_mod, "LIMIT_WAIT", (60,)):
            cfg = self.config()
            e = self.engine(p, {HAIKU: [RateLimited(None, "limit")]}, cfg)
            cfg.limits.poll_seconds = 0.05
            await e.start()
            self.addAsyncCleanup(e.stop)
            async with asyncio.timeout(10):
                while len(self.sessions) < 4 or e.active or FakeBox.live != 2:
                    await asyncio.sleep(0.01)
                for c in p.chals.values():
                    c.solved = True
                while FakeBox.live:
                    await asyncio.sleep(0.01)

    async def test_reported_model_without_a_price_stops_the_stage(self):
        steps = [Turn(FakeSession.usage, "some-other-model", "", "tool_use"), ("run", "echo a"), ("run", "echo b")]
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: steps})
        await self.finish(e)
        self.assertEqual((self.status(e, "1"), len(self.sessions)), ("needs_you", 1))
        self.assertIn("some-other-model", e.db.state("1")["reason"])
        self.assertGreater(e.db.usage("1")[-1]["cost"], 0)
        self.assertEqual(sum(r["turns"] for r in e.db.usage("1")), 1, "no further turn at an unknown price")

    def test_a_model_without_a_price_costs_what_the_configured_one_does(self):
        u = Usage(150_000, 0, 0, 0)
        self.assertEqual(cost_usd("odd", u, configured=HAIKU), cost_usd(HAIKU, u))
        self.assertEqual(cost_usd("my-haiku-odd", u, configured=SONNET), cost_usd(SONNET, u))

    async def test_a_raced_model_without_a_price_is_reported(self):
        cfg = self.config()
        cfg.options.race = True
        odd = Turn(FakeSession.usage, "some-other-model", "", "tool_use")
        go = asyncio.Event()

        class Slow(FakeBox):
            async def exec(self, cmd, timeout=60):
                await go.wait()
                return await super().exec(cmd, timeout)
        e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {HAIKU: WIN, SONNET: [odd] * 3}, cfg)
        e.make_box = lambda c, work, services: Slow(work, FIND)
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: e.active and e.active["1"].runs)
        await e.race("1")
        await self.until(lambda: e.active["1"].racer.done())
        self.assertTrue(any("some-other-model" in ev.data["text"] for ev in self.events if ev.kind == "notice"))
        go.set()
        await self.until(lambda: self.status(e, "1") == "solved")

    async def test_session_that_ignores_an_early_stop_gets_two_more_turns(self):
        cfg = self.config()
        cfg.stages = [Stage("claude", HAIKU, "", 15, 0.05)]
        costly = Turn(Usage(0, 0, 0, 100_000), HAIKU, "", "tool_use")
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [costly] * 12}, cfg)
        await self.finish(e)
        self.assertEqual(sum(r["turns"] for r in e.db.usage("1")), 3)

    async def test_without_a_dollar_limit_only_the_turns_count(self):
        cfg = self.config()
        cfg.stages = [Stage("claude", HAIKU, "", 5)]
        costly = Turn(Usage(0, 0, 0, 100_000), HAIKU, "", "tool_use")
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [costly] * 12}, cfg)
        await self.finish(e)
        self.assertGreaterEqual(sum(r["turns"] for r in e.db.usage("1")), 5)
        self.assertEqual([(s.budget_usd, PlayConfig().limits.global_usd) for s in PlayConfig().stages], [(0, 0)] * 3)

    async def test_repeated_unproven_flags_end_the_stage(self):
        cfg = self.config()
        cfg.stages = cfg.stages[:1]
        p = FakePlatform([chal("1")], {"1": FLAG})
        e = self.engine(p, {HAIKU: [("submit", FLAG)] * 5}, cfg)
        await self.finish(e)
        self.assertEqual((p.sent, self.status(e, "1")), ([], "needs_you"))
        self.assertEqual(sum(r["turns"] for r in e.db.usage("1")), 4)

    async def test_output_that_looks_like_the_handoff_request_does_not_hide_the_budget(self):
        for output in (prompts.HANDOFF, f"x {prompts.HANDOFF} y"):
            tools = mock.AsyncMock(return_value=output, ready=None, solved=asyncio.Event())
            tools.end = mock.Mock()
            run = worker.StageRun(chal("1"), Stage("claude", HAIKU), 1, tools, None, None, None, None,
                                  lambda tokens, usd: "global budget reached")
            self.assertTrue((await run._tool("run", {})).endswith(prompts.HANDOFF))
            tools.end.assert_called_once_with("global budget reached")

    async def test_one_submission_is_possible_after_a_cap(self):
        c = chal("1")
        gate = mock.Mock(submit=mock.AsyncMock(return_value=mock.Mock(status="wrong", text="Wrong flag.")))
        db = mock.Mock(runs=lambda cid: [])
        tools = worker.Tools(c, None, db, gate, None, self.config(), self.root, 1, "x")
        tools.end("turn cap")
        self.assertEqual(await tools("submit", {"flag": "a"}), "Wrong flag.")
        self.assertEqual(await tools("submit", {"flag": "b"}), prompts.HANDOFF)
        self.assertEqual(gate.submit.await_count, 1)

    async def test_crash_of_the_main_worker_ends_its_racer(self):
        p = FakePlatform([chal("1")], {})
        go = asyncio.Event()

        class Stuck(FakeBox):
            async def exec(self, cmd, timeout=60):
                await go.wait() if cmd == "wait" else await asyncio.sleep(3600)
        e = self.engine(p, {HAIKU: [("run", "wait")], SONNET: [("run", "forever")]})
        e.cfg.options.race = True
        e.make_box = lambda c, work, services: Stuck(work, {})
        e._apply = mock.AsyncMock(side_effect=RuntimeError("bug"))
        await e.start()
        self.addAsyncCleanup(e.stop)
        async with asyncio.timeout(10):
            while not (e.active and e.active["1"].runs):
                await asyncio.sleep(0.01)
            await e.race("1")
            while len(self.sessions) < 2:
                await asyncio.sleep(0.01)
            racer = e.active["1"].racer
            with self.assertLogs("ctfsolve.play.engine"), mock.patch.object(engine_mod, "ERROR_LIMIT", 1):
                go.set()
                while "1" in e.active:
                    await asyncio.sleep(0.01)
        self.assertTrue(racer.done() and self.sessions[1].closed)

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


    async def test_retry_goes_on_without_the_answers_lost_so_far_only(self):
        p = FakePlatform([chal("1", max_attempts=5)], {})
        e = self.engine(p, {HAIKU: [RateLimited(None, "limit")]})
        e.db.put_chal(p.chals["1"])
        e.db.set("1", status="needs_you", stage=1)
        e.db.put_submission("1", FLAG, "unknown", "claude:" + HAIKU)
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: e._listed)
        await e.retry("1")
        self.assertEqual(e.db.submission("1", FLAG)["status"], "abandoned")
        await self.until(lambda: self.status(e, "1") == "waiting" and not e.active)
        later = FLAG[:-1] + "x}"
        e.db.put_submission("1", later, "unknown", "claude:" + HAIKU)
        e.hosts[""].slots, e.hosts[""].limited_until = 1, 0
        await e._work_inner("1")
        self.assertEqual((self.status(e, "1"), e.db.submission("1", later)["status"]), ("needs_you", "unknown"))
        self.assertEqual(p.sent, [])

    async def test_a_linked_handout_that_was_not_attached_costs_no_tokens(self):
        texts = {"1": "Get the [handout](/hvm/handout/x)", "2": '<a href="/files/a1/chal.zip">here</a>',
                 "3": "Read the [rules](/rules)", "4": "Optional: [the rules](/files/rules.pdf)",
                 "5": "Decode ![this](/files/logo.png)"}
        fine = "345"
        e = self.engine(FakePlatform([chal(k, description=v) for k, v in texts.items()], dict.fromkeys(fine, FLAG)),
                        {HAIKU: WIN})
        await self.finish(e)
        self.assertEqual([self.status(e, k) for k in texts], ["needs_you"] * 2 + ["solved"] * 3)
        self.assertIn("/files/a1/chal.zip", e.db.state("2")["reason"])
        self.assertEqual({u["chal_id"] for u in e.db.usage()}, set(fine))

    async def test_missing_material_stops_the_ladder_at_the_second_opinion(self):
        gone = [("say", "MISSING: the capture file")]
        e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {HAIKU: gone, SONNET: gone, OPUS: WIN})
        await self.finish(e)
        self.assertEqual((self.status(e, "1"), e.db.state("1")["reason"]), ("needs_you", "missing: the capture file"))
        self.assertEqual([(u["model"], u["turns"]) for u in e.db.usage("1")], [(HAIKU, 1), (SONNET, 1)])
        e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), {OPUS: WIN}, resume=True)
        await e.retry("1")                              # the operator disagrees
        await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")

    async def test_missing_material_needs_two_models_that_miss_the_same(self):
        cases = {"one had not said so": [("run", "x")], "another thing": [("say", "MISSING: the key file")]}
        for n, (name, first) in enumerate(cases.items()):
            with self.subTest(name):
                self.root, self.sessions = self.root / str(n), []
                scripts = {HAIKU: first, SONNET: [("say", "MISSING: the capture file")], OPUS: WIN}
                e = self.engine(FakePlatform([chal("1")], {"1": FLAG}), scripts)
                await self.finish(e)
                self.assertEqual((self.status(e, "1"), self.models()), ("solved", [HAIKU, SONNET, OPUS]))

    async def test_a_filter_change_does_not_reopen_a_withdrawn_challenge(self):
        p = FakePlatform([], {"1": FLAG})
        e = self.engine(p, {HAIKU: WIN})
        e.db.put_chal(chal("1"))
        e.db.set("1", status="skipped", reason="")      # by a filter, before it disappeared
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: e._listed is not None)
        await e.set_config(e.cfg)
        await asyncio.sleep(0.2)
        self.assertEqual((self.sessions, self.briefed, FakeBox.live), ([], [], 0))

    async def test_a_waiting_hint_is_not_sent_after_the_budget_or_during_a_pause(self):
        """The real callbacks, with a session that starts one process per message."""
        for case in ("budget", "pause"):
            with self.subTest(case):
                self.root = self.root / case
                spawned, hint = [], asyncio.Event()

                async def spawn(cli, argv, env, stdin=False):
                    spawned.append(argv)
                    cli.proc = mock.Mock(wait=mock.AsyncMock(return_value=0))
                    cli.proc.stdin.drain = mock.AsyncMock()

                async def lines(cli):
                    if len(spawned) == 1:
                        await hint.wait()
                        if case == "pause":
                            await e.pause(True)
                    yield {"type": "turn.completed", "usage": {"input_tokens": 20_000, "output_tokens": 100}}
                cfg = self.config(global_usd=0.1 if case == "budget" else 0)
                cfg.stages = [Stage("codex", "gpt-6.2-astra", "", 6, 5.0)]
                e = self.engine(FakePlatform([chal("1")], {}), {}, cfg)
                e.make_session = lambda stage, system, url: CodexSession(stage, system, url)
                with mock.patch.object(backends.CLIProcess, "spawn", spawn), \
                        mock.patch.object(backends.CLIProcess, "lines", lines):
                    await e.start()
                    self.addAsyncCleanup(e.stop)
                    await self.until(lambda: spawned)
                    self.assertEqual(await e.hint("1", "look closer"), "sent to the solver")
                    hint.set()
                    await self.until(lambda: e.db.usage("1"))
                    await asyncio.sleep(0.2)
                    self.assertEqual((len(spawned), e.db.get("reserved")), (1, {}))
                    if case == "pause":
                        await e.pause(False)
                        await self.until(lambda: len(spawned) > 1)
                    else:
                        self.assertEqual((self.status(e, "1"), e.db.get("unreported_usd")), ("waiting", None))

    async def test_a_pause_that_begins_while_the_process_starts_holds_the_request(self):
        for backend, model in (("claude", HAIKU), ("codex", "gpt-6.2-astra")):
            with self.subTest(backend):
                self.root = self.root / backend
                spawned, stdin = [], []

                async def spawn(cli, argv, env, stdin_=False, **kw):
                    spawned.append(argv)
                    cli.proc = mock.Mock(wait=mock.AsyncMock(return_value=0))
                    cli.proc.stdin.write = stdin.append
                    cli.proc.stdin.drain = mock.AsyncMock()
                    if len(spawned) == 1:
                        await e.pause(True)

                async def write_json(cli, data):
                    stdin.append(data)

                async def lines(cli):
                    await asyncio.sleep(3600)
                    yield {}
                cfg = self.config()
                cfg.stages = [Stage(backend, model, "", 6, 5.0)]
                e = self.engine(FakePlatform([chal("1")], {}), {}, cfg)
                e.make_session = lambda stage, system, url: backends.SESSIONS[backend](stage, system, url)
                with mock.patch.multiple(backends.CLIProcess, spawn=spawn, lines=lines, write_json=write_json):
                    await e.start()
                    self.addAsyncCleanup(e.stop)
                    await self.until(lambda: spawned)
                    await asyncio.sleep(0.2)
                    self.assertEqual(stdin, [])
                    await e.pause(False)
                    await self.until(lambda: stdin)

    async def test_a_hint_during_a_pause_is_delivered_afterwards(self):
        e = self.engine(FakePlatform([chal("1")], {}), {HAIKU: [("run", "a"), ("run", "b")]})
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: self.sessions and self.sessions[0].messages)
        await e.pause(True)
        self.assertEqual(await e.hint("1", "look closer"), "sent to the solver")
        await asyncio.sleep(0.05)
        said = lambda: any("look closer" in m for s in self.sessions for m in s.messages)
        self.assertFalse(said())
        await e.pause(False)
        await self.until(said)

    async def test_withdrawn_challenges_are_neither_resumed_nor_retried(self):
        p = FakePlatform([], {"1": FLAG})
        e = self.engine(p, {HAIKU: WIN})
        for cid, status in (("1", "solving"), ("2", "parked")):
            e.db.put_chal(chal(cid))
            e.db.set(cid, status=status, stage=1)
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: e._listed is not None)
        for cid in "12":
            self.assertIn("no longer lists", await e.retry(cid))
        await asyncio.sleep(0.2)
        self.assertEqual((self.status(e, "1"), self.status(e, "2")), ("skipped", "parked"))
        self.assertEqual((self.sessions, FakeBox.live), ([], 0))

    async def test_poll_asks_for_the_details_of_kept_containers(self):
        p, asked = FakePlatform([chal("1"), chal("2")], {}), []
        cfg = self.config()
        cfg.limits.poll_seconds = 0.05
        cfg.filters.only = ["1"]
        real = p.poll
        p.poll = lambda fresh=(): asked.append(list(fresh)) or real()
        with mock.patch.object(engine_mod, "LIMIT_WAIT", (3600,)):
            e = self.engine(p, {HAIKU: [RateLimited(None, "limit")]}, cfg)
            await e.start()
            self.addAsyncCleanup(e.stop)
            await self.until(lambda: self.status(e, "1") == "waiting" and not e.active)
            asked.clear()
            await self.until(lambda: asked)
        self.assertEqual(asked[-1], ["1"])

    async def test_lost_answer_is_not_resent_when_attempts_are_limited(self):
        for limit, sent in ((5, []), (0, [("1", FLAG)])):
            with self.subTest(limit=limit):
                self.root = self.root / "x"
                p = FakePlatform([chal("1", max_attempts=limit)], {})
                e = self.engine(p, {})
                e.db.put_chal(p.chals["1"])
                e.db.set("1", status="solving", stage=3)
                e.db.put_submission("1", FLAG, "pending", "claude:" + HAIKU)
                await self.finish(e)
                self.assertEqual(p.sent, sent)
                self.assertEqual(self.status(e, "1"), "needs_you" if limit else "parked")

    async def test_interrupted_stage_keeps_what_it_has_spent(self):
        for turns, models in ((5, [HAIKU]), (6, [])):
            with self.subTest(turns=turns):
                self.sessions.clear()
                self.root = self.root / "x"
                cfg = self.config()
                cfg.stages = cfg.stages[:1]
                p = FakePlatform([chal("1")], {})
                e = self.engine(p, {HAIKU: [("run", f"echo {i}") for i in range(9)]}, cfg)
                e.db.put_chal(p.chals["1"])
                e.db.set("1", status="solving", stage=1)
                e.db.add_usage("1", 1, "claude", HAIKU, turns=turns, input=1, cache_write=0, cache_read=0, output=1,
                               cost=0.001)
                await self.finish(e)
                self.assertEqual(self.models(), models)
                self.assertEqual(e.db.usage("1")[0]["turns"], 7 if models else 6)
                self.assertEqual(self.status(e, "1"), "parked")

    async def test_state_belongs_to_one_event_and_one_process(self):
        p = FakePlatform([], {})
        e = self.engine(p, {})
        with self.assertRaisesRegex(ConnectError, "in use"):
            self.engine(p, {}, resume=True)
        await self.finish(e)
        other = FakePlatform([], {})
        other.base_url = "http://ctf.invalid/other-event"
        cleaned = []

        async def cleanup(run_id):
            cleaned.append(run_id)
        e = self.engine(other, {}, resume=True)
        e._cleanup = cleanup
        with self.assertRaisesRegex(ConnectError, "choose another"):
            await e.start()
        await e.stop()
        other = FakePlatform([], {})
        other.account = "user 2, team -"
        e = self.engine(other, {}, resume=True)
        e._cleanup = cleanup
        with self.assertRaisesRegex(ConnectError, "choose another"):
            await e.start()
        await e.stop()
        other.identity = mock.AsyncMock(side_effect=OSError())
        e = self.engine(other, {}, resume=True)
        e._cleanup = cleanup
        with self.assertRaisesRegex(ConnectError, "which account"):
            await e.start()
        await e.stop()
        e = self.engine(p, {}, resume=True)
        e.db.put_chal(chal("1"))
        e.db.put("account", "")
        e._cleanup = cleanup
        with self.assertRaisesRegex(ConnectError, "whose run"):
            await e.start()
        await e.stop()
        self.assertEqual(cleaned, [])

    async def test_confirmed_flag_is_exported_after_a_crash_before_the_status_update(self):
        p = FakePlatform([chal("1", solved=True)], {"1": FLAG})
        e = self.engine(p, {})
        e.db.put_chal(p.chals["1"])
        e.db.set("1", status="solving", stage=1)
        e.db.put_submission("1", FLAG, "correct", "claude:" + HAIKU)
        await e.stop()
        c = p.chals["1"]                            # as a download before the crash left it
        c.dir = self.root / "misc" / "chal1"
        c.dir.mkdir(parents=True)
        db = DB(self.root / ".ctfsolve" / "state.sqlite")
        db.put_chal(c)
        db.put("account", p.account)
        db.close()
        e = self.engine(p, {}, resume=True)
        await self.finish(e)
        self.assertIn(FLAG, (self.root / "writeups" / "misc" / "chal1.md").read_text())
        self.assertEqual((p.sent, self.sessions), ([], []))
        self.assertEqual(json.loads((self.root / "flags.json").read_text())[0]["flag"], FLAG)

    async def test_crash_at_the_end_of_a_stage_does_not_grant_it_again(self):
        e = self.engine(FakePlatform([chal("1")], {}), {})
        self.addAsyncCleanup(e.stop)
        e.db.put_chal(chal("1"))
        e.db.set("1", status="solving", stage=1)
        e.db.add_usage("1", 1, "claude", HAIKU, turns=6, input=1, cache_write=0, cache_read=0, output=1, cost=0.05)
        run = mock.Mock(stage=e.cfg.stages[0])
        with mock.patch.object(e, "_emit_status", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            await e._apply("1", 1, run, worker.StageResult("failed", "", "turn cap"))
        self.assertEqual((e._attempt_used("1", 1), e.db.state("1")["stage"]), ((6, 0.05), 1))
        await e._apply("1", 1, run, worker.StageResult("failed", "", "turn cap"))
        self.assertEqual((e._attempt_used("1", 1), e.db.state("1")["stage"]), ((0, 0.0), 2))


class PollTest(Base):
    async def start(self, p, scripts, **limits):
        cfg = self.config(**limits)
        e = self.engine(p, scripts, cfg)
        cfg.limits.poll_seconds = 0.05
        await e.start()
        self.addAsyncCleanup(e.stop)
        return e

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

    async def test_already_solved_answer_does_not_become_our_flag(self):
        p = FakePlatform([chal("1")], {})

        async def submit(cid, flag):
            p.chals["1"].solved = True
            return SubmitResult(Submit.ALREADY)
        p.submit = submit
        e = self.engine(p, {HAIKU: WIN})
        await self.finish(e)
        self.assertEqual(self.status(e, "1"), "solved")
        self.assertFalse((self.root / "flags.json").exists())
        text = (self.root / "writeups" / "misc" / "chal1.md").read_text()
        self.assertIn("NOT solved by us", text)
        self.assertNotIn(FLAG, text)

    async def test_poll_revokes_a_service_while_the_solver_runs(self):
        old, new = [Service("a.example", 1, "a.example")], [Service("a.example", 2, "a.example")]
        p = FakePlatform([chal("1", connection_info="nc a.example 1")], {})
        made = []

        class Stuck(FakeBox):
            async def exec(self, cmd, timeout=60):
                await asyncio.sleep(3600)

        def make(c, work, services):
            made.append((services, Stuck(work, {})))
            return made[-1][1]
        cfg = self.config()
        cfg.options.race = True
        e = self.engine(p, {HAIKU: [("run", "x")]}, cfg)
        e.make_box, e.parse_services = make, lambda c: (new if c.connection_info.endswith("2") else old, [])
        cfg.limits.poll_seconds = 0.05
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: e.active and e.active["1"].runs)
        p.chals["1"] = chal("1", connection_info="nc a.example 2")
        await self.until(lambda: len(made) == 2 and made[1][1].up)
        self.assertEqual(([s for s, _ in made], made[0][1].up), ([old, new], False))
        await self.until(lambda: e.active["1"].runs)
        e.active["1"].services = old                    # changed, but the poll has not acted yet
        self.assertEqual(await e.race("1"), f"racing {SONNET}")
        await self.until(lambda: e.active["1"].racer.done())
        self.assertEqual(self.models(), [HAIKU, HAIKU])

    async def test_poll_removes_an_idle_container_with_a_revoked_service(self):
        old, new = [Service("a.example", 1, "a.example")], []
        for gone in (False, True):
            with self.subTest(gone=gone), mock.patch.object(engine_mod, "LIMIT_WAIT", (3600,)):
                self.root = self.root / "x"
                p = FakePlatform([chal("1", connection_info="nc a.example 1")], {})
                cfg = self.config()
                e = self.engine(p, {HAIKU: [RateLimited(None, "limit")]}, cfg)
                e.parse_services = lambda c: (old if c.connection_info else new, [])
                cfg.limits.poll_seconds = 0.05
                await e.start()
                self.addAsyncCleanup(e.stop)
                await self.until(lambda: self.status(e, "1") == "waiting" and not e.active)
                await asyncio.sleep(0.2)
                self.assertEqual(FakeBox.live, 1, "kept for the next stage")
                listed = p.chals.pop("1")
                if not gone:
                    p.chals["1"] = chal("1")
                await self.until(lambda: FakeBox.live == 0)
                if gone:
                    self.assertEqual(self.status(e, "1"), "skipped")
                    p.chals["1"] = listed
                    await self.until(lambda: self.status(e, "1") == "waiting")

    async def test_changed_service_replaces_the_container(self):
        old, new = [Service("a.example", 1, "a.example")], [Service("a.example", 2, "a.example")]
        made, scopes = [], [old, old, new]
        e = self.engine(FakePlatform([chal("1")], {}), {})
        e.parse_services = lambda c: (scopes.pop(0) if scopes else new, [])

        def make(c, work, services):
            made.append(services)
            return FakeBox(work, {})
        e.make_box = make
        await self.finish(e)
        self.assertEqual(made, [old, new], "kept while the scope is the same")
        self.assertEqual(FakeBox.live, 0)

    async def test_skip_cancels_a_submission_that_waits(self):
        p = FakePlatform([chal("1")], {"1": FLAG})
        waiting = asyncio.Event()

        async def sleep(seconds):
            waiting.set()
            await asyncio.sleep(0.2)
        outputs = {"a": b"ctf{looks_right}", **FIND}
        steps = [("run", "a"), ("submit", "ctf{looks_right}"), ("run", "find"), ("submit", FLAG)]
        e = self.engine(p, {HAIKU: steps}, outputs=outputs, gate=lambda *a: Gate(*a, sleep=sleep))
        await e.start()
        self.addAsyncCleanup(e.stop)
        await asyncio.wait_for(waiting.wait(), 10)
        await e.skip("1")
        await asyncio.sleep(0.4)
        self.assertEqual(p.sent, [("1", "ctf{looks_right}")])
        self.assertEqual(self.status(e, "1"), "skipped")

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
        await self.until(lambda: len(self.sessions) > count and self.sessions[count].messages)
        self.assertIn("try xor", self.sessions[count].messages[0])
        self.assertEqual(await e.skip("1"), "skipped")
        await self.until(lambda: "1" not in e.active)
        self.assertEqual(self.status(e, "1"), "skipped")
        self.assertIn("Correct", await e.submit("1", FLAG))
        self.assertEqual(self.status(e, "1"), "solved")

    async def test_the_chat_works_in_the_sandbox(self):
        """Alone it gets a container of its own; beside a solver it shares that one. Its output proves nothing."""
        hold, made = asyncio.Event(), []

        class Slow(FakeBox):
            async def exec(self, cmd, timeout=60):
                if cmd == "slow":
                    await hold.wait()
                return await super().exec(cmd, timeout)

        def make(c, work, services):
            made.append(c.id)
            return Slow(work, FIND)
        e = self.engine(FakePlatform([chal("1"), chal("2")], {"1": FLAG}), lambda m: [("run", "slow")])
        e.make_box = make
        e.cfg.filters.categories = ["none"]
        await e.start()
        self.addAsyncCleanup(e.stop)
        await self.until(lambda: self.status(e, "2") == "skipped")
        self.assertEqual((await e.tool("1", "run", {"cmd": "echo hi"})).strip(), "hi")
        self.assertIn("hi", await e.tool("1", "run", {"cmd": "echo hi"}))
        self.assertEqual((made, FakeBox.live), (["1"], 1))
        await e.tool("2", "run", {"cmd": "echo hi"})
        self.assertEqual((made, FakeBox.live), (["1", "2"], 1), "only the last one is kept")
        self.assertEqual({r["stage"] for r in e.db.runs("1")}, {0})
        await e.retry("2")
        e.cfg.filters.categories = []
        await self.until(lambda: "2" in e.active and self.sessions and e.active["2"].runs)
        self.assertIn("hey", await e.tool("2", "run", {"cmd": "echo hey"}))
        self.assertEqual(made.count("2"), 1)
        hold.set()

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
        await e.pause(True)
        self.assertEqual(await e.race("1"), "paused")
        await e.pause(False)
        e.slots = 1
        self.assertEqual(await e.race("1"), "no free slot")
        e.slots = 6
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
        (self.dir / "new.bin").write_bytes(b"new")
        c.files.append(self.dir / "new.bin")
        worker.stage_files(c, work)
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["1_x.txt", "new.bin", "x.txt"])
        self.assertEqual((work / "x.txt").read_text(), "changed")

    def test_staging_survives_interruptions(self):
        src = self.dir / "a.bin"
        src.write_bytes(b"whole")
        c, work = chal("1", files=[src]), self.dir / "w"
        names = lambda: sorted(p.name for p in work.iterdir())
        with mock.patch.object(worker.os, "link", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            worker.stage_files(c, work)
        self.assertEqual(names(), [], "no incomplete file under any name")
        src.with_name(".part-real").write_bytes(b"attached")
        c.files.append(src.with_name(".part-real"))
        real = worker.os.unlink

        def killed(path, **kw):             # the process dies before it can remove or record anything
            if str(path).startswith(".part-"):
                raise KeyboardInterrupt
            return real(path, **kw)
        for step in ("before", "after"):
            work = self.dir / step
            work.mkdir()
            (work / ".part-mine").write_bytes(b"the solver's")
            dies = {"unlink": killed} | ({"link": mock.Mock(side_effect=KeyboardInterrupt)} if step == "before" else {})
            with self.subTest(step):
                with mock.patch.multiple(worker.os, **dies), self.assertRaises(KeyboardInterrupt):
                    worker.stage_files(c, work)
                self.assertEqual(len(names()), 2 if step == "before" else 3)
                for _ in range(2):
                    worker.stage_files(c, work)
                    self.assertEqual(names(), [".part-mine", ".part-real", "a.bin"])
                self.assertEqual([(work / n).read_bytes() for n in names()], [b"the solver's", b"attached", b"whole"])

    def test_staging_waits_for_a_copy_of_another_process(self):
        """The run was resumed while a thread of the stopped process was still copying."""
        src, work = self.dir / "a.bin", self.dir / "w"
        src.write_bytes(b"x")
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time\nf = open(sys.argv[1], 'w')\n"
                                   "fcntl.flock(f, fcntl.LOCK_EX)\nprint('locked', flush=True)\ntime.sleep(0.5)",
                                   f"{work}.lock"], stdout=subprocess.PIPE)
        with holder:
            holder.stdout.readline()
            worker.stage_files(chal("1", files=[src]), work)
            self.assertIsNotNone(holder.wait(5))
            self.assertEqual((work / "a.bin").read_bytes(), b"x")
        self.assertGreaterEqual((work / "a.bin").stat().st_ctime - Path(f"{work}.lock").stat().st_mtime, 0.3)

    def test_staging_keeps_the_disk_reserve(self):
        src = self.dir / "a.bin"
        src.write_bytes(b"x" * 10)
        with mock.patch.object(box, "MIN_FREE", 1 << 62), self.assertRaisesRegex(OSError, "almost full"):
            worker.stage_files(chal("1", files=[src]), self.dir / "w")
        self.assertEqual(list((self.dir / "w").iterdir()), [])

        order, real = [], worker._stage_files

        def slow(c, work):                  # its session was cancelled; the thread goes on
            order.append("start")
            time.sleep(0.05)
            real(c, work)
            order.append("end")
        with mock.patch.object(worker, "_stage_files", slow):
            threads = [threading.Thread(target=worker.stage_files, args=(chal("1", files=[src]), self.dir / "twice"))
                       for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual((order, len(list((self.dir / "twice").iterdir()))), (["start", "end"] * 3, 1))

        room, files = 3 << 20, []           # above the reserve, for eight writers with a MiB and a bit each
        for i in range(8):
            files.append(self.dir / f"f{i}")
            files[-1].write_bytes(b"x" * ((1 << 20) + 1))
        written = lambda: sum(p.stat().st_size for p in self.dir.glob("w[0-9]/*"))

        def usage(fd):
            free = box.MIN_FREE + room - written()
            time.sleep(0.01)                # long enough for another writer to see the same
            return mock.Mock(free=free)
        failed = []

        def copy(i):
            try:
                worker.stage_files(chal("1", files=[files[i]]), self.dir / f"w{i}")
            except OSError:
                failed.append(i)
        least = []
        with mock.patch.object(box.shutil, "disk_usage", usage), \
                mock.patch.object(worker, "write_reserved",
                                  lambda out, data: (box.write_reserved(out, data), least.append(room - written()))):
            threads = [threading.Thread(target=copy, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertGreaterEqual(min(least), 0)
        self.assertTrue(failed)

    def test_link_planted_after_the_check_is_not_followed(self):
        (self.dir / "host").mkdir()
        (self.dir / "host" / "a.txt").write_text("sentinel")
        (self.dir / "files").mkdir()
        (self.dir / "files" / "a.txt").write_text("real")
        first, real = [], worker.open_plain

        def swap(path):
            if first:
                (self.dir / "files").rename(self.dir / "moved")
                (self.dir / "files").symlink_to(self.dir / "host")
            first.append(path)
            return real(path)
        with mock.patch.object(worker, "open_plain", swap), self.assertRaises(ValueError):
            worker.stage_files(chal("1", files=[self.dir / "files" / "a.txt"]), self.dir / "w")
        self.assertEqual(list((self.dir / "w").iterdir()), [])
        os.mkfifo(self.dir / "pipe")
        with self.assertRaisesRegex(ValueError, "regular"):
            real(self.dir / "pipe")

    def test_staging_refuses_links_out_of_the_download_folder(self):
        (self.dir / "host").mkdir()
        (self.dir / "host" / "answers.json").write_text("sentinel")
        (self.dir / "files").symlink_to(self.dir / "host")
        with self.assertRaises(ValueError):
            worker.stage_files(chal("1", files=[self.dir / "files" / "answers.json"]), self.dir / "w")
        self.assertFalse((self.dir / "w").exists())


class OpeningTest(Base):
    """Waiting for the event to begin, with the clock of the test."""

    def setUp(self):
        super().setUp()
        self.now, self.asked, self.logins = 1_000_000.0, [], 0
        real = asyncio.sleep

        async def sleep(seconds):
            self.now += max(0, seconds)
            await real(0)
        self.enterContext(mock.patch.object(engine_mod, "time", mock.Mock(wraps=time, time=lambda: self.now)))
        self.sleep = mock.patch.object(engine_mod.asyncio, "sleep", sleep)

    async def opening(self, start, answers):
        """`answers(now)` is what the platform says: a list of challenges or an exception."""
        p = FakePlatform([], {})

        async def connect():
            self.logins += 1

        async def download(dest):
            self.asked.append(round(self.now - start))
            res = answers(self.now - start)
            if isinstance(res, Exception):
                raise res
            return res
        p.connect, p.download = connect, download
        e = self.engine(p, {})
        self.addAsyncCleanup(e.stop)
        e.opens_at = start
        with self.sleep:
            return e, await e._wait_open()

    async def test_asks_from_three_minutes_before_and_right_after_the_start(self):
        start = self.now + 7200
        e, got = await self.opening(start, lambda t: [chal("1")] if t >= 0 else PlatformError("HTTP 403 not started"))
        self.assertEqual((len(got), e.opens_at, self.logins), (1, 0, 1))
        self.assertEqual((self.asked[0], self.asked[-1]), (-170, 1))
        self.assertLessEqual(len(self.asked), 11, "gentle")
        self.assertEqual(sum("not open yet" in ev.data.get("text", "") for ev in self.events), 1)

    async def test_late_start_empty_list_rate_limit_and_expired_login(self):
        start = self.now + 60

        def answers(t):
            return [] if t < 0 else PlatformError("HTTP 429", 40) if t < 10 else AuthError("expired") if t < 50 \
                else PlatformError("HTTP 403") if t < 600 else [chal("1")]
        _, got = await self.opening(start, answers)
        self.assertEqual(len(got), 1)
        late = [t for t in self.asked if t >= 0]
        self.assertGreaterEqual(late[1] - late[0], 40, "the platform's own wait is respected")
        self.assertGreaterEqual(self.logins, 2)
        self.assertLessEqual(max(b - a for a, b in zip(late, late[1:])), 61)

    async def polling(self, waves, answers, until):
        """Run the poll loop until this time; returns the engine and when it asked."""
        p, t0 = FakePlatform([], {}), self.now
        e = self.engine(p, {})
        self.addAsyncCleanup(e.stop)
        e._keep_waves([t0 + w for w in waves])

        async def poll(fresh=()):
            self.asked.append(round(self.now - t0))
            if self.now - t0 > until:
                raise asyncio.CancelledError
            res = answers(self.now - t0)
            if isinstance(res, Exception):
                raise res
            return res
        p.poll = poll
        with self.sleep, contextlib.suppress(asyncio.CancelledError):
            await e._poll_loop()
        return e

    async def test_a_wave_is_looked_for_at_its_time(self):
        e = await self.polling([50, 500], lambda t: [chal("1")] if t >= 58 else [], 130)
        self.assertEqual(self.asked[:8], [20, 40, 50, 55, 60, 80, 100, 120])
        self.assertEqual((len(e.waves), e.db.get("waves")), (1, e.waves))

    async def test_a_wave_that_does_not_come_ends_the_frequent_requests(self):
        e = await self.polling([50], lambda t: [], 300)
        self.assertEqual(e.waves, [])
        self.assertLess(sum(50 <= t <= 300 for t in self.asked), 34)
        self.assertEqual(sum("did not come" in ev.data.get("text", "") for ev in self.events), 1)

    async def test_a_wave_respects_the_wait_the_platform_asks_for(self):
        await self.polling([30], lambda t: PlatformError("HTTP 429", 60) if t < 40 else [], 200)
        self.assertEqual(self.asked[:2], [20, 80])

    async def test_a_full_disk_is_reported_once(self):
        e = self.engine(FakePlatform([], {}), {})
        self.addAsyncCleanup(e.stop)
        for free in (4, 3, 50, 4):
            with mock.patch.object(engine_mod.shutil, "disk_usage", return_value=mock.Mock(free=free * 1024 ** 3)):
                e._check_disk()
        self.assertEqual(sum("disk almost full" in ev.data.get("text", "") for ev in self.events), 2)

    async def test_check_now(self):
        p = FakePlatform([chal("1")], {})
        e = self.engine(p, {})
        self.addAsyncCleanup(e.stop)
        with mock.patch.object(engine_mod, "time", time):
            await e.start()
            async with asyncio.timeout(10):
                while e.db.chal("1") is None or not any(t.get_name() == "poll" for t in e._loops):
                    await asyncio.sleep(0.01)
                self.assertEqual(await e.check_now(), "No new challenges")
                p.chals["2"] = chal("2")
                self.assertRegex(await e.check_now(), "^1 new: ")
                p.poll = mock.AsyncMock(side_effect=PlatformError("HTTP 429", 60))
                self.assertIn("Could not read", await e.check_now())
                self.assertIn("possible again in", await e.check_now())
            self.assertEqual(p.poll.await_count, 1)
            self.assertIn("Cannot use", await e.set_waves("soon"))
            self.assertTrue((await e.set_waves("2099-01-01 10:00")).startswith("Waves: "))
            self.assertEqual(len(e.db.get("waves")), 1)
            await e.set_waves("")
            self.assertEqual(e.waves, [])

    async def test_the_start_time_survives_a_restart(self):
        p, at = FakePlatform([], {}), time.time() + 5000
        for given, want in ((at, at), (None, at), (0.0, 0)):
            e = Engine(self.root, self.config(), p, resume=True, make_gate=Gate, make_box=None, make_session=None,
                       parse_services=None, start_at=given)
            with mock.patch.object(engine_mod, "time", time):
                self.assertEqual(e.opens_at, want)
            await e.stop()
            e.db.close()


class HeadlessTest(Base):
    async def test_fatal_error_is_not_success(self):
        p = FakePlatform([], {})

        async def download(dest):
            raise OSError("gone")
        p.download = download
        with self.assertLogs("ctfsolve.play.engine"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(await app.headless(self.engine(p, {}), True), 1)
            self.root = self.root / "ok"
            self.assertEqual(await app.headless(self.engine(FakePlatform([], {}), {}), True), 0)


if __name__ == "__main__":
    unittest.main()
