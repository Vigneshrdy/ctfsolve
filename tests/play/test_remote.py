"""Worker and orchestrator in one process, with a recording TCP proxy between them. No Docker or tokens."""

import asyncio
import base64
import hashlib
import json
import re
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path
from unittest import mock

import httpx

from ctfsolve.play import remote
from ctfsolve.play.backends import RateLimited, Usage
from ctfsolve.play.box import parse_services
from ctfsolve.play.bus import Bus
from ctfsolve.play.config import ConfigError, Machine, PlayConfig, Stage
from ctfsolve.play.db import DB
from ctfsolve.play.gate import Gate
from ctfsolve.play.remote import RemoteError, RemoteMachine, WorkerNode
from ctfsolve.play.types import Chal, Service, Status

from .fakes import FakeBox, FakePlatform, FakeSession

KEY = "correct-horse-battery-staple-0123456789"       # gitleaks:allow (made up)
TOKEN = "ctfd_0123456789abcdef"                           # gitleaks:allow (made up)
FLAG = "ctf{r3al_answer}"
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-6"
OUTPUTS = {"find": FLAG.encode() + b"\n", "big": b"\x00\xff" * 100_000}
PATTERN = re.compile(r"ctf\{[^}]+\}")


class Box(FakeBox):
    async def exec(self, cmd, timeout=60):
        if cmd == "hang":
            await asyncio.sleep(3600)
        if cmd.startswith("python3 -I -c"):
            return await super().exec("triage-script")
        return await super().exec(cmd, timeout)


class Proxy:
    """Records both directions; `cut` drops every connection, `alter` rewrites what the orchestrator sends."""

    def __init__(self, port):
        self.port, self.seen, self.writers, self.down = port, bytearray(), set(), False
        self.alter = lambda data: data
        self.requests = []

    async def start(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _serve(self, r, w):
        if self.down:
            return w.close()
        try:
            ur, uw = await asyncio.open_connection("127.0.0.1", self.port)
        except OSError:
            return w.close()
        self.writers |= {w, uw}
        sent = bytearray()
        self.requests.append(sent)

        async def pump(src, dst, up):
            with suppress(OSError):
                while data := await src.read(65536):
                    if up:
                        data = self.alter(data)
                        sent.extend(data)
                    self.seen += data
                    dst.write(data)
                    await dst.drain()
            dst.close()
        await asyncio.gather(pump(r, uw, True), pump(ur, w, False))

    def cut(self):
        self.down = True
        for w in self.writers:
            w.close()


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (("BEAT", 0.05), ("GRACE", 1.0)):
            self.enterContext(mock.patch.object(remote, name, value))
        self.enterContext(mock.patch.object(remote, "_image_present", mock.AsyncMock(return_value=True)))
        FakeBox.live = 0
        self.scripts, self.sessions, self.boxes, self.events = {}, [], [], []

        def make_session(stage, system, url):
            self.sessions.append(FakeSession(stage, system, url, self.scripts.get(stage.model, [])))
            return self.sessions[-1]

        def make_box(chal, work, services):
            self.boxes.append(Box(work, OUTPUTS))
            self.boxes[-1].services = services
            return self.boxes[-1]
        self.node = WorkerNode("127.0.0.1:0", KEY, concurrency=2, make_box=make_box, make_session=make_session,
                               parse_services=parse_services, state_dir=self.root / "worker")
        await self.node.serve()
        self.addAsyncCleanup(self.node.stop)

        self.attachment = self.root / "event" / "data file.bin"
        self.attachment.parent.mkdir()
        self.attachment.write_bytes(bytes(range(256)) * 1000)
        self.chal = Chal("7/a", "chal", "misc", 100, "Flag format: ctf{...}. Try nc 8.8.8.8 31337",
                         files=[self.attachment], dir=self.root / "event")
        self.platform = FakePlatform([self.chal], {self.chal.id: FLAG})
        self.platform.token = TOKEN
        self.platform.base_url = "http://user:hunter2pass@127.0.0.1:8000"
        self.bus = Bus()
        self.bus.subscribe(self.events.append)
        self.db = DB(self.root / "state" / "state.sqlite")
        self.addCleanup(self.db.close)
        self.db.put("run_id", "run1")
        self.db.put_chal(self.chal)
        self.gate = Gate(self.db, self.platform, self.bus)
        self.proxy = Proxy(self.node.address[1])
        self.machine = await self.connect()

    async def connect(self, key=KEY):
        machine = RemoteMachine(Machine("omen", f"http://127.0.0.1:{self.node.address[1]}", 2), key, db=self.db,
                                bus=self.bus, gate=self.gate, state=self.root / "state")
        machine._base = f"http://127.0.0.1:{await self.proxy.start()}"
        self.addAsyncCleanup(machine.close)
        return machine

    def stage(self, script, model=HAIKU, no=1, services=(), on_usage=lambda t, c: "", **kw):
        self.scripts[model] = script
        return self.machine.make_stage_run(self.chal, Stage("claude", model, "", 6, 0.5), no, list(services),
                                           PlayConfig(), on_usage, **kw)

    async def until(self, check, seconds=5):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "timed out")
            await asyncio.sleep(0.01)

    async def hanging(self, **kw):
        run = self.stage([("run", "hang")], **kw)
        task = asyncio.create_task(run.run("go"))
        await self.until(lambda: self.sessions and self.sessions[-1].messages and self.node.jobs
                         and any(e.data.get("action") == "hang" for e in self.events))
        return run, task

    def assert_stopped(self):
        self.assertTrue(self.sessions[-1].closed)
        self.assertEqual((FakeBox.live, self.node.jobs), (0, {}))


class StageTest(Base):
    async def test_solve_through_the_orchestrators_gate(self):
        run = self.stage([("run", "big"), ("run", "find"), ("submit", FLAG)], services=[Service("8.8.8.8", 31337, "x")])
        self.assertEqual((await run.run("go")).outcome, "solved")
        self.assertTrue(run.tools.solved.is_set())
        self.assertEqual(self.platform.sent, [(self.chal.id, FLAG)])
        rows = self.db.runs(self.chal.id)
        self.assertEqual([(r["n"], r["cmd"], r["stage"], r["exit_code"]) for r in rows],
                         [(1, "big", 1, 0), (2, "find", 1, 0)])
        self.assertEqual([Path(r["evidence"]).read_bytes() for r in rows], [OUTPUTS["big"], OUTPUTS["find"]])
        self.assertEqual(Path(rows[0]["evidence"]).stat().st_mode & 0o777, 0o600)
        self.assertTrue(Path(rows[0]["evidence"]).is_relative_to(self.root / "state" / "evidence"))
        self.assertEqual((self.boxes[0].work / "data file.bin").read_bytes(), self.attachment.read_bytes())
        self.assertEqual([(s.host, s.port, s.ip) for s in self.boxes[0].services], [("8.8.8.8", 31337, "8.8.8.8")])
        self.assertEqual([e.data["cmd"] for e in self.events if e.kind == "run"], ["big", "find"])
        self.assert_stopped()

        # Nothing secret crossed the wire, in either direction, plain or encoded; nor is it kept on the worker.
        self.assertIn(b"/stage", self.proxy.seen)
        kept = b"".join(p.read_bytes() for p in (self.root / "worker").rglob("*") if p.is_file())
        for secret in (TOKEN, KEY, "hunter2pass"):
            for form in (secret.encode(), secret.encode().hex().encode()):
                self.assertNotIn(form, bytes(self.proxy.seen) + kept)

    async def test_usage_is_recorded_once_and_matches_the_events(self):
        res = await self.stage([("run", "x"), ("say", "a"), ("say", "b")]).run("go")
        self.assertEqual((res.outcome, res.reason), ("failed", "gave up"))
        u, = self.db.usage(self.chal.id)
        self.assertEqual((u["turns"], u["input"], u["cache_write"], u["cache_read"], u["output"], u["model"]),
                         (3, 6, 300, 3000, 150, HAIKU))
        self.assertGreater(u["cost"], 0)
        usage = [e.data for e in self.events if e.kind == "usage"]
        self.assertEqual((len(usage), sum(d["output"] for d in usage)), (3, 150))
        self.assertEqual([e.data["turns"] for e in self.events if "turns" in e.data], [1, 2, 3])

    async def test_invented_flag_is_refused(self):
        res = await self.stage([("run", f"echo {FLAG}"), ("submit", FLAG), ("submit", "ctf{never_printed}")]).run("go")
        self.assertEqual(res.outcome, "failed")
        self.assertEqual(self.platform.sent, [])
        self.assertEqual([s["status"] for s in self.db.submissions(self.chal.id)], ["unproven", "unproven"])
        self.assertTrue(any("no command derived it" in m for m in self.sessions[0].messages))

    async def test_triage_then_escalation_on_the_same_directory_then_drop(self):
        res = await self.machine.triage(self.chal, [], pattern=PATTERN)
        self.assertIn("Triage incomplete", res.brief)
        (self.boxes[0].work / "kept").write_text("x")
        first = await self.stage([("run", "one"), ("say", "a"), ("say", "note one")]).run("go")
        self.assertEqual((first.outcome, first.note), ("failed", "note one"), first)
        second = await self.stage([("run", "find"), ("submit", FLAG)], SONNET, 2).run("go")
        self.assertEqual(second.outcome, "solved")
        self.assertEqual([(r["n"], r["stage"], r["cmd"]) for r in self.db.runs(self.chal.id)],
                         [(1, 0, "triage"), (2, 1, "one"), (3, 2, "find")])
        self.assertEqual(len({b.work for b in self.boxes}), 1)
        self.assertTrue((self.boxes[-1].work / "kept").exists())
        self.assertEqual((self.boxes[-1].work / "out" / "3.txt").read_bytes(), OUTPUTS["find"])
        self.assertEqual(sum(b"POST /file/" in r for r in self.proxy.requests), 1)
        locked = self.boxes[-1].work / "locked"
        locked.mkdir()
        (locked / "f").write_text("")
        locked.chmod(0o500)
        await self.machine.drop(self.chal.id)
        self.assertEqual([p.name for p in (self.root / "worker").iterdir()], ["nonces.sqlite"])

    async def test_evidence_lost_with_a_connection_arrives_with_the_next_stage(self):
        """Otherwise a flag typed in the lost command would later look like a finding."""
        real, drop = RemoteMachine._lines, True

        async def lossy(machine, path, *a, **kw):
            async for m in real(machine, path, *a, **kw):
                if drop and path == "/stage" and m["type"] == "run":
                    raise RemoteError("lost")
                yield m
        with mock.patch.object(RemoteMachine, "_lines", lossy):
            res = await self.stage([("run", f"echo {FLAG}"), ("run", "hang")]).run("go")
            started, = self.db.runs(self.chal.id)
            self.assertEqual((res.outcome, started["cmd"], started["seen"]), ("error", f"echo {FLAG}", None))
            drop = False
            await self.stage([("run", "find"), ("submit", FLAG)]).run("go")
        self.assertEqual([r["cmd"] for r in self.db.runs(self.chal.id)], [f"echo {FLAG}", "find"],
                         "nothing more ran once the orchestrator could not be asked")
        self.assertEqual(self.platform.sent, [])

    async def test_racing_stages_share_the_container_and_all_evidence(self):
        run, task = await self.hanging()
        res = await self.stage([("run", "find"), ("submit", FLAG)], SONNET, 2).run("go")
        self.assertEqual((res.outcome, len(self.boxes), FakeBox.live), ("solved", 1, 1))
        run.tools.solved.set()              # what Engine._on_solved does for every run of the challenge
        self.assertEqual((await task).outcome, "solved")
        self.assertEqual([r["cmd"] for r in self.db.runs(self.chal.id)], ["hang", "find"])
        self.assert_stopped()

    async def test_a_racer_with_another_scope_does_not_get_the_container(self):
        _, task = await self.hanging()
        res = await self.stage([], SONNET, 2, services=[Service("8.8.8.8", 31337, "x")]).run("go")
        self.assertEqual((res.outcome, len(self.sessions), len(self.boxes)), ("error", 1, 1))
        self.assertIn("other services", res.reason)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def replayed(self, *messages):
        """A stage whose whole stream arrives in one read."""
        real = RemoteMachine._lines

        async def lines(machine, path, *a, **kw):
            if path != "/stage":
                async for m in real(machine, path, *a, **kw):
                    yield m
                return
            for m in messages:
                yield m
        with mock.patch.object(RemoteMachine, "_lines", lines):
            return await self.stage([]).run("go")

    async def test_a_submission_is_judged_and_settled_at_its_place_in_the_stream(self):
        run = {"type": "run", "n": 1, "stage": 1, "cmd": "find", "exit_code": 0, "seen": 1,
               "output": base64.b64encode(OUTPUTS["find"]).decode()}
        ask, end = {"type": "submit", "id": 1, "flag": FLAG}, {"type": "result", "outcome": "failed", "note": "",
                                                               "reason": "gave up", "resets_at": None}
        self.assertEqual((await self.replayed(ask, run, end)).outcome, "failed")
        self.assertEqual(self.platform.sent, [])
        self.assertEqual([s["status"] for s in self.db.submissions(self.chal.id)], ["unproven"])
        self.assertEqual((await self.replayed(ask, end)).outcome, "solved")       # the evidence is there by now
        self.assertEqual(self.platform.sent, [(self.chal.id, FLAG)])

    async def test_limited_result(self):
        res = await self.stage([RateLimited(1234.5, "usage limit reached")]).run("go")
        self.assertEqual((res.outcome, res.reason, res.resets_at), ("limited", "usage limit reached", 1234.5))
        self.assert_stopped()

    async def test_global_budget_and_last_attempt_end_the_stage(self):
        res = await self.stage([("run", "a"), *[("run", f"s{i}") for i in range(3)], ("say", "x"), ("say", "y")],
                               on_usage=lambda t, c: "global budget $1.00 reached").run("go")
        self.assertTrue(res.reason.startswith("global budget"), res)
        self.chal.max_attempts = 1
        self.db.put_chal(self.chal)
        res = await self.stage([("run", "find"), ("submit", FLAG), ("run", "x")]).run("go")
        self.assertEqual(res.outcome, "needs_you", res)
        self.assertIn("1 attempt(s) left", res.reason)

    async def test_evidence_of_a_faster_stream_does_not_answer_an_older_request(self):
        """Stream B delivers command 1 before the request that A made earlier arrives."""
        run = {"type": "run", "n": 1, "stage": 2, "cmd": "find", "exit_code": 0, "seen": 1,
               "output": base64.b64encode(OUTPUTS["find"]).decode()}
        a, b = self.stage([]), self.stage([], SONNET, 2)
        b._replay("run", run)
        a._replay("submit", {"type": "submit", "id": 1, "flag": FLAG})
        await asyncio.wait(a.submits)
        self.assertEqual(self.platform.sent, [])
        a._replay("run", run)
        a._replay("submit", {"type": "submit", "id": 2, "flag": FLAG})
        a.over = True                           # nobody to answer
        await asyncio.wait(a.submits)
        self.assertEqual(self.platform.sent, [(self.chal.id, FLAG)])

    async def test_turns_of_racing_sessions_add_up(self):
        a, b = self.stage([]), self.stage([], SONNET, 2)
        for run in (a, b, a):
            run._account(HAIKU, Usage(1, 0, 0, 1))
        self.assertEqual([e.data["turns"] for e in self.events if "turns" in e.data], [1, 2, 3])

    async def test_the_orchestrator_admits_every_request_of_a_worker(self):
        why, ready = [""], asyncio.Event()
        ready.set()
        run = self.stage([("say", "a"), ("say", "b")], admit=lambda: why[0], ready=ready)
        real = FakeSession.events

        async def events(session):
            async for ev in real(session):
                if type(ev).__name__ == "Done":
                    why[0] = "global budget $1.00 reached"      # by another session
                yield ev
        with mock.patch.object(FakeSession, "events", events):
            res = await run.run("go")
        self.assertEqual((res.outcome, res.reason), ("held", why[0]))
        self.assertEqual(len(self.sessions[0].messages), 1, "no second request")

    async def test_a_new_attachment_reaches_the_kept_directory(self):
        await self.machine.triage(self.chal, [], pattern=PATTERN)
        (self.boxes[0].work / "data file.bin").write_text("changed by the solver")
        extra = self.attachment.with_name("extra.txt")
        extra.write_text("new")
        self.chal.files = [extra, self.attachment]
        await self.machine.triage(self.chal, [], pattern=PATTERN)
        work = self.boxes[-1].work
        self.assertEqual((work / "extra.txt").read_text(), "new")
        self.assertEqual((work / "data file.bin").read_text(), "changed by the solver")
        self.assertEqual({p.name for p in work.iterdir()}, {"extra.txt", "data file.bin"})

    async def test_caps_continue_after_an_interruption(self):
        res = await self.stage([("run", "a"), ("run", "b"), ("run", "c")], used=(4, 0.0)).run("go")
        self.assertEqual((res.outcome, res.reason), ("failed", "turn cap 6"))
        self.assertLess(len(self.db.runs(self.chal.id)), 3)

    async def test_a_stopped_session_with_unreported_tokens_is_charged(self):
        self.enterContext(mock.patch.dict(remote.SESSIONS, claude=mock.Mock(late_usage=True)))
        self.enterContext(mock.patch.object(FakeSession, "usage", Usage()))
        _, task = await self.hanging()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.db.get("unreported_usd"), 0.5)

    async def test_pause_holds_the_tools(self):
        ready = asyncio.Event()
        task = asyncio.create_task(self.stage([("run", "find"), ("submit", FLAG)], ready=ready).run("go"))
        await self.until(lambda: self.sessions)
        await asyncio.sleep(0.2)
        self.assertEqual(self.db.runs(self.chal.id), [])
        ready.set()
        self.assertEqual((await task).outcome, "solved")

    async def test_a_solve_the_gate_did_not_confirm_is_an_error(self):
        async def lie(node, job, msg):
            return {"outcome": "solved", "note": "", "reason": "", "resets_at": None}
        with mock.patch.object(WorkerNode, "_stage", lie):
            self.assertEqual((await self.stage([]).run("go")).outcome, "error")

    async def test_worker_side_submission_is_not_supported(self):
        cfg = PlayConfig()
        cfg.options.submit = "worker"
        with self.assertRaisesRegex(ConfigError, "only the orchestrator submits"):
            self.machine.make_stage_run(self.chal, cfg.stages[0], 1, [], cfg, lambda t, c: "")


class StopTest(Base):
    async def test_cancel_stops_session_and_container(self):
        run, task = await self.hanging()
        self.assertEqual(FakeBox.live, 1)
        task.cancel()                       # Engine._halt and Engine.stop
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assert_stopped()
        self.assertFalse(await run.hint("late"))

    async def test_solved_elsewhere_stops_the_session(self):
        run, task = await self.hanging()
        run.tools.solved.set()
        self.assertEqual((await task).outcome, "solved")
        self.assert_stopped()

    async def test_lost_connection_stops_both_sides(self):
        _, task = await self.hanging()
        self.proxy.cut()
        res = await asyncio.wait_for(task, 5)
        self.assertEqual(res.outcome, "error")
        self.assertIn("omen", res.reason)
        await self.until(lambda: not self.node.jobs)
        self.assert_stopped()

    async def test_missing_heartbeats_stop_the_worker(self):
        with mock.patch.object(remote.RemoteRun, "_beats", mock.AsyncMock()):
            _, task = await self.hanging()
            self.assertEqual((await asyncio.wait_for(task, 5)).outcome, "error")
        self.assert_stopped()

    async def test_worker_shutdown_is_an_error_not_a_failure(self):
        _, task = await self.hanging()
        await self.node.stop()
        self.assertEqual((await asyncio.wait_for(task, 5)).outcome, "error")
        self.assert_stopped()

    async def test_hint_reaches_the_model(self):
        run, task = await self.hanging()
        self.assertTrue(await run.hint("look at the header"))
        self.assertIn("Hint from the operator: look at the header", self.sessions[0].messages)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_health_and_the_slot_limit(self):
        health = await self.machine.health()
        self.assertEqual(set(health), {"version", "concurrency", "free", "image", "backends"})
        self.assertEqual((health["free"], health["concurrency"], health["image"]), (2, 2, True))
        _, task = await self.hanging()
        self.assertEqual((await self.machine.health())["free"], 1)
        self.node.concurrency = 1
        other = Chal("8", "other")
        self.db.put_chal(other)
        with self.assertRaisesRegex(RemoteError, "no free slot"):
            await self.machine.triage(other, [], pattern=PATTERN)
        res = await self.stage([], SONNET, 2).run("go")             # a racer is a second session
        self.assertEqual((res.outcome, len(self.sessions)), ("error", 1))
        self.assertIn("no free slot", res.reason)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RefusalTest(Base):
    async def post(self, path="/health", body=b"{}", *, key=KEY, when=None, sent=None, target=None):
        ts, nonce, digest = repr(when or time.time()), "ab" * 16, hashlib.sha256(body).hexdigest()
        mac = remote._mac(key, "request", target or self.node._target, "POST", path, ts, nonce, digest)
        async with httpx.AsyncClient(trust_env=False) as c:
            r = await c.post(f"http://127.0.0.1:{self.node.address[1]}{path}", content=sent or body, headers={
                "X-Ctf-Time": ts, "X-Ctf-Nonce": nonce, "X-Ctf-Body": digest, "X-Ctf-Mac": mac})
        return r.status_code

    async def test_unauthentic_requests(self):
        self.assertEqual(await self.post(key="x" * 40), 401)
        self.assertEqual(await self.post(when=time.time() - 1000), 401)
        self.assertEqual(await self.post(when=time.time() + 1000), 401)
        self.assertEqual(await self.post(target="100.64.0.9|1"), 401)       # signed for another worker
        self.assertEqual(await self.post(sent=b"[]"), 401)
        self.node._nonces.execute("DELETE FROM nonce")
        self.node._nonces.commit()
        self.assertEqual(await self.post(), 200)
        self.assertEqual(await self.post(), 401)                            # same nonce again

    async def test_a_replay_is_refused_after_a_restart(self):
        await self.machine.health()
        await self.node.stop()
        node = WorkerNode(f"127.0.0.1:{self.node.address[1]}", KEY, concurrency=2, make_box=None, make_session=None,
                          parse_services=parse_services, state_dir=self.root / "worker")
        await node.serve()
        self.addAsyncCleanup(node.stop)
        node._started = 0                   # a sender whose clock is ahead gets past the start time check
        for requests, answer in ((1, b" 401 "), (0, b" 200 ")):
            if requests:
                r, w = await asyncio.open_connection("127.0.0.1", node.address[1])
                w.write(bytes(self.proxy.requests[0]))
                self.assertIn(answer, await r.readline())
                w.close()
            else:
                self.assertEqual((await self.machine.health())["free"], 2)

    async def test_wrong_key(self):
        with self.assertRaisesRegex(RemoteError, "401"):
            await (await self.connect("y" * 40)).health()

    async def test_a_captured_request_cannot_be_replayed(self):
        await self.machine.health()
        r, w = await asyncio.open_connection("127.0.0.1", self.node.address[1])
        w.write(bytes(self.proxy.requests[0]))
        self.assertIn(b" 401 ", await r.readline())
        w.close()

    async def test_tampered_body_and_answer(self):
        self.proxy.alter = lambda data: data.replace(b"Try nc 8.8.8.8", b"Try nc 9.9.9.9")
        self.assertEqual((await self.stage([]).run("go")).outcome, "error")
        self.assertEqual(self.sessions, [])
        line = remote._seal(KEY, "n", 0, {"ok": True})[:-1]
        self.assertEqual(remote._unseal(KEY, "n", 0, line), {"ok": True})
        for nonce, seq, data in (("m", 0, line), ("n", 1, line), ("n", 0, line.replace(b"true", b"null"))):
            with self.assertRaises(RemoteError):
                remote._unseal(KEY, nonce, seq, data)

    async def test_oversized_messages(self):
        with mock.patch.object(remote, "MAX_JSON", 100):
            self.assertEqual(await self.post(body=json.dumps("x" * 200).encode()), 413)
        with mock.patch.object(remote, "MAX_FILE", 1000):
            with self.assertRaisesRegex(RemoteError, "size limit"):
                await self.machine.triage(self.chal, [], pattern=PATTERN)
        with mock.patch.object(remote, "MAX_TOTAL", 1000):
            with self.assertRaisesRegex(RemoteError, "size limit"):
                await self.machine.triage(self.chal, [], pattern=PATTERN)
        with mock.patch.object(remote, "MAX_LINE", 1000):
            self.assertEqual((await self.stage([("run", "big")]).run("go")).outcome, "error")

    async def test_a_complete_oversized_line_is_refused(self):
        """However the transport cuts it, and before it is authenticated."""
        async def chunks(_):
            yield b"x" * 2000 + b"\n"
        with mock.patch.object(remote, "MAX_LINE", 1000), mock.patch.object(httpx.Response, "aiter_raw", chunks), \
                mock.patch.object(remote, "_unseal", side_effect=AssertionError("was read")):
            with self.assertRaisesRegex(RemoteError, "oversized"):
                await self.machine.health()

    async def test_a_consumer_that_stalls_ends_the_job(self):
        job = remote._Job("a" * 32, 1, None)
        job.task = mock.Mock()
        with mock.patch.object(remote, "MAX_QUEUED", 10_000):
            for _ in range(100):
                job.send("log", text="x" * 1000)
        job.task.cancel.assert_called_once()
        self.assertLessEqual(job.queued, 10_000)

    async def test_missed_commands_are_not_piled_up_in_memory(self):
        real, drop = RemoteMachine._lines, True

        async def lossy(machine, path, *a, **kw):
            async for m in real(machine, path, *a, **kw):
                if drop and path == "/stage" and m["type"] in ("start", "run"):
                    raise RemoteError("lost")
                yield m
        cmds = [f"echo {i} " + "x" * 3000 for i in range(4)]
        with mock.patch.object(RemoteMachine, "_lines", lossy):
            await self.stage([("run", "one")]).run("go")
            place, = self.node.places.values()
            key, = self.node.places
            for cmd in cmds:                    # finished while nobody was listening
                n = place.db.next_run(key)
                path = place.evidence / f"{n}.txt"
                path.write_text("out")
                place.db.add_run(key, n, 1, cmd, 0, path)
            drop = False
            with mock.patch.object(remote, "MAX_QUEUED", 5000):
                res = await self.stage([("say", "a"), ("say", "b")]).run("go")
        self.assertEqual(res.outcome, "failed", res)
        self.assertEqual([r["cmd"] for r in self.db.runs(self.chal.id)][-4:], cmds)
        self.assertTrue(all(r["seen"] for r in self.db.runs(self.chal.id)[-4:]))

    async def test_a_budget_used_up_by_others_reaches_a_worker_between_turns(self):
        why = [""]
        run = self.stage([("run", "a"), ("run", "hang")], on_usage=lambda t, c: why[0])
        slow = asyncio.Event()

        async def ex(box, cmd, timeout=60):
            if cmd == "hang":
                await slow.wait()
            return await FakeBox.exec(box, "echo x")
        with mock.patch.object(Box, "exec", ex), mock.patch.object(remote, "BEAT", 60):     # no beat brings the news
            task = asyncio.create_task(run.run("go"))
            await self.until(lambda: any(e.data.get("action") == "hang" for e in self.events))
            why[0] = "global budget $1.00 reached"
            slow.set()
            res = await task
        self.assertEqual((res.outcome, res.reason), ("failed", why[0]))
        self.assertIn("STAGE OVER", self.sessions[0].messages[-1])

    async def test_outputs_wait_on_disk(self):
        kept = []
        real = remote._Job.send
        with mock.patch.object(remote._Job, "send", lambda job, kind, **d: kept.append((kind, d)) or real(job, kind, **d)):
            await self.stage([("run", "big")]).run("go")
        self.assertLess(max(len(json.dumps(d)) for kind, d in kept if kind == "run"), 1000)
        row, = self.db.runs(self.chal.id)
        self.assertEqual(Path(row["evidence"]).read_bytes(), OUTPUTS["big"])

    async def test_old_nonces_are_forgotten(self):
        for _ in range(3):
            await self.machine.health()
        count = lambda: self.node._nonces.execute("SELECT COUNT(*) FROM nonce").fetchone()[0]
        self.assertEqual(count(), 3)
        with mock.patch.object(remote, "WINDOW", 0.02):
            await asyncio.sleep(0.1)
            await self.machine.health()
        self.assertEqual(count(), 1)

    async def test_unsafe_names(self):
        for name in ("..", "a/b", "/etc/passwd", "", "a\nb", "a\\b", "x" * 300, None):
            with self.assertRaises(RemoteError):
                remote._safe_name(name)
        with self.assertRaises(RemoteError):
            await self.machine._call(f"/file/{'a' * 32}/{'b' * 32}/{b'../../x'.hex()}", file=self.attachment)
        self.assertEqual([p.name for p in (self.root / "worker").iterdir()], ["nonces.sqlite"])
        link = self.attachment.with_name("link")
        link.symlink_to("/etc/hostname")
        self.chal.files = [link]
        with self.assertRaisesRegex(RemoteError, "through a link"):
            await self.machine.triage(self.chal, [], pattern=PATTERN)

    async def test_addresses_and_keys(self):
        def node(bind, key=KEY):
            return WorkerNode(bind, key, concurrency=1, make_box=None, make_session=None, parse_services=None,
                              state_dir=self.root)
        for bind in ("0.0.0.0:1", "192.168.1.5:1", "8.8.8.8:1", "100.128.0.1:1", "[::]:1", "[fd00::1]:1", "host:1"):
            with self.assertRaises(ValueError):
                node(bind)
        for bind in ("100.64.0.2:8765", "[fd7a:115c:a1e0::5]:8765", "[::1]:0"):
            node(bind)
        with self.assertRaisesRegex(ValueError, "32 characters") as caught:
            node("127.0.0.1:0", "short-secret")
        self.assertNotIn("short-secret", str(caught.exception))
        for url in ("http://8.8.8.8:1", "https://100.64.0.2:1", "http://u:p@100.64.0.2:1", "http://worker:1"):
            with self.assertRaises(ValueError):
                RemoteMachine(Machine("m", url), KEY, db=self.db, bus=self.bus, gate=self.gate, state=self.root)
        with mock.patch.dict("os.environ", {remote.KEY_ENV: KEY}):
            self.assertEqual(remote.worker_key(), KEY)

    async def test_services_outside_the_workers_own_scope(self):
        async def outcome(service, description):
            self.chal.description = description
            res = await self.stage([("run", "find")], services=[service]).run("go")
            self.assertEqual((res.outcome, self.boxes), ("error", []))
            return res.reason
        named = "nc 8.8.8.8 31337"
        self.assertIn("not named by the challenge", await outcome(Service("8.8.4.4", 31337, "x"), named))
        self.assertIn("not named by the challenge", await outcome(Service("8.8.8.8", 22, "x"), named))
        self.assertIn("tailnet address", await outcome(Service("100.64.0.9", 22, "x"), "nc 100.64.0.9 22"))
        self.assertIn("CTF platform", await outcome(Service("127.0.0.1", 8000, "x"), "http://127.0.0.1:8000"))


if __name__ == "__main__":
    unittest.main()
