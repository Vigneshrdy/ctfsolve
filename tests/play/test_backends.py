"""CLI sessions against stub executables: flags, environment, usage parsing, limits, cleanup. No tokens."""

import asyncio
import base64
import json
import os
import stat
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from ctfsolve.play import backends
from ctfsolve.play.backends import (ClaudeSession, CodexSession, Done, Failed, OpenCodeSession, RateLimited, Turn,
                                    Usage)
from ctfsolve.play.config import Stage
from ctfsolve.play.mcp import TOOLS, ToolServer
from ctfsolve.play.prices import cost_usd, price
from ctfsolve.play.shape import shape

from .fakes import call_tool

STUB = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["HOME"]
with open(d + "/calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.listdir(".")}) + "\\n")
n = sum(1 for _ in open(d + "/calls.jsonl"))
READ
for line in open(d + f"/out{n}.jsonl"):
    print(line, end="", flush=True)
sys.stderr.write(open(d + "/err").read() if os.path.exists(d + "/err") else "")
sys.exit(int(open(d + "/code").read()) if os.path.exists(d + "/code") else 0)
"""


class SessionBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home), "ANTHROPIC_API_KEY": "sk-x",
                                                       "OPENAI_API_KEY": "sk-y", "CTF_TOKEN": "secret-token",
                                                       "CLAUDECODE": "1"}))

    def stub(self, read="sys.stdin.read()"):
        path = self.home / "cli"
        path.write_text(STUB.replace("READ", read))
        path.chmod(0o700)
        return str(path)

    def out(self, n, *events):
        (self.home / f"out{n}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    def calls(self):
        return [json.loads(x) for x in (self.home / "calls.jsonl").read_text().splitlines()]

    async def collect(self, session, count):
        got = []
        async with asyncio.timeout(20):
            async for ev in session.events():
                got.append(ev)
                if len(got) == count:
                    break
        await session.close()
        return got


class ClaudeTest(SessionBase):
    def stream(self, usage_out=40, stop="tool_use"):
        return [{"type": "stream_event", "event": e} for e in (
            {"type": "message_start", "message": {"model": "claude-haiku-5-5", "usage": {
                "input_tokens": 2, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 900,
                "output_tokens": 1}}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
            {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": usage_out}},
            {"type": "message_stop"})]

    async def start(self, *events, stage=None):
        self.out(1, *events)
        s = ClaudeSession(stage or Stage(effort="medium"), "SYSTEM", "http://127.0.0.1:1/secret-path",
                          self.stub("sys.stdin.readline()"))
        await s.start("first")
        return s

    async def test_a_message_the_cli_gave_up_is_still_paid(self):
        """It has no final usage, so the CLI's running estimate of the thinking and the text received count."""
        thinking = {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 900, "estimated_tokens_delta": 900}
        cut = [self.stream()[0], thinking, *self.stream()[1:2]]
        failed = {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "x"}
        got = await self.collect(await self.start(*cut, *self.stream(), *cut, failed), 4)
        self.assertEqual([(e.usage.output, e.stop_reason) for e in got[:3]], [(900, "aborted"), (40, "tool_use"), (900, "aborted")])
        self.assertEqual(got[0].usage.cache_read, 900)
        self.assertIsInstance(got[3], Failed)

    async def test_a_message_cut_off_by_the_end_of_the_process_is_counted(self):
        got = await self.collect(await self.start(*self.stream()[:2]), 2)
        self.assertEqual((got[0].usage.input, got[0].usage.cache_read, got[0].stop_reason), (2, 900, "aborted"))
        self.assertIsInstance(got[1], Failed)

    async def test_only_what_was_not_reported_counts_as_estimated(self):
        thinking = {"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 100}
        for reported, estimated in ((40, 60), (150, 0)):
            with self.subTest(reported):
                (self.home / "calls.jsonl").unlink(missing_ok=True)
                got = await self.collect(await self.start(self.stream()[0], thinking, *self.stream(reported)[2:3]), 2)
                self.assertEqual((got[0].usage.output, got[0].estimated), (max(100, reported), estimated))
        (self.home / "calls.jsonl").unlink()
        got = await self.collect(await self.start(*self.stream()), 2)
        self.assertEqual((got[0].usage.output, got[0].estimated), (40, 0))

    async def test_isolated_child_and_required_flags(self):
        s = await self.start(*self.stream())
        private = s.cli.dir
        self.assertEqual(stat.S_IMODE((private / "mcp.json").stat().st_mode), 0o600)
        await self.collect(s, 2)
        self.assertFalse(private.exists())
        call, = self.calls()
        argv = call["argv"]

        def value(flag):
            return argv[argv.index(flag) + 1]
        self.assertEqual((value("--tools"), value("--setting-sources")), ("", ""))
        self.assertEqual(value("--allowedTools"), "mcp__ctf__*")
        self.assertEqual((value("--effort"), value("--max-turns")), ("medium", "18"))
        self.assertNotIn("--max-budget-usd", argv, "no limit unless one is set")
        self.assertIn("--max-budget-usd", ClaudeSession(Stage(budget_usd=1), "", "").argv())
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("secret-path", " ".join(argv), "arguments are visible to other local users")
        self.assertEqual(call["cwd"], [])
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CTF_TOKEN", "CLAUDECODE"):
            self.assertNotIn(name, call["env"])

    async def test_usage_is_the_final_count_per_request(self):
        got = await self.collect(await self.start(*self.stream(), {"type": "result", "subtype": "success",
                                                                   "result": "hi"}), 2)
        self.assertEqual(got, [Turn(Usage(2, 100, 900, 40), "claude-haiku-5-5", "hi", "tool_use"), Done("hi")])

    async def test_limits_refusals_and_failures_are_told_apart(self):
        ok = {"type": "result", "subtype": "success", "result": "no"}
        cases = [
            (self.stream(stop="refusal") + [ok], Done("no", refused=True)),
            ([{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 99,
                                                               "rateLimitType": "five_hour"}}],
             RateLimited(99, "five_hour")),
            ([{"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "result": "slow"}],
             RateLimited(None, "slow")),
            ([{"type": "result", "subtype": "error_max_turns", "is_error": True}], Done("")),
            ([{"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401,
               "result": "login"}], Failed("success 401 login")),
        ]
        for events, want in cases:
            (self.home / "calls.jsonl").unlink(missing_ok=True)
            with self.subTest(want=want):
                got = await self.collect(await self.start(*events), 2 if len(events) > 2 else 1)
                self.assertEqual(got[-1], want)

    async def test_allowed_rate_limit_event_is_not_a_limit(self):
        got = await self.collect(await self.start(
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
            {"type": "result", "subtype": "success", "result": "x"}), 1)
        self.assertEqual(got, [Done("x")])


class CodexTest(SessionBase):
    async def test_continues_the_same_thread(self):
        def turn(text):
            return [{"type": "item.completed", "item": {"type": "mcp_tool_call"}},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                    {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 60,
                                                         "output_tokens": 5}}]
        self.out(1, {"type": "thread.started", "thread_id": "T1"}, *turn("a"))
        self.out(2, *turn("b"))
        s = CodexSession(Stage("codex", "gpt-x", "low"), "SYSTEM", "http://127.0.0.1:1/secret-path", self.stub())
        await s.start("one")
        got = []
        async with asyncio.timeout(20):
            async for ev in s.events():
                got.append(ev)
                if isinstance(ev, Done):
                    if ev.text == "b":
                        break
                    await s.send("two")
        await s.close()
        self.assertEqual(got[1], Turn(Usage(40, 0, 60, 5), "gpt-x", "a", "end_turn"))
        first, second = (c["argv"] for c in self.calls())
        self.assertEqual(second[:3], ["exec", "resume", "T1"])
        for argv in (first, second):
            self.assertIn('sandbox_mode="read-only"', argv)
            self.assertIn("features.shell_tool=false", argv)
            self.assertIn("--ignore-user-config", argv)
            self.assertNotIn("secret-path", " ".join(argv), "arguments are visible to other local users")
        self.assertEqual(self.calls()[1]["env"][CodexSession.KEY], "secret-path")

    def test_other_errors_are_not_usage_limits(self):
        for error in ({"status": 500, "request_id": "429", "message": "server error"},
                      {"data": {"statusCode": 503, "message": "overloaded"}, "id": "429"},
                      {"message": "boom, request 429"}, "exit after 429 lines"):
            self.assertFalse(backends._is_limit(error), error)
        self.assertTrue(backends._is_limit("unexpected status 429 from the server"))
        self.assertTrue(backends._is_limit({"status": 429, "data": {}}))
        self.assertTrue(backends._is_limit({"status": 429, "data": {"message": "x"}}))
        self.assertFalse(backends._is_limit({"status": 500, "data": {"message": "rate limit"}}))
        self.assertTrue(backends._is_limit({"code": 1, "data": {"statusCode": 429}}))
        self.assertFalse(backends._is_limit({"code": 429, "data": {"statusCode": 500}}))
        self.assertTrue(backends._is_limit({"message": "x", "data": {"message": "rate limit"}}))

    async def test_every_request_is_announced_before_it_starts(self):
        """A hint that waited for the answer is a second paid request."""
        done = {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}
        self.out(1, {"type": "thread.started", "thread_id": "T1"}, done)
        self.out(2, done)
        s = CodexSession(Stage("codex", "gpt-x"), "S", "http://x/k", self.stub())
        seen = []
        s.sending = mock.AsyncMock(side_effect=lambda: seen.append("sending") or True)
        await s.start("one")
        await s.send("hint")
        async with asyncio.timeout(20):
            async for ev in s.events():
                seen.append(type(ev).__name__)
                if seen[-1] == "Done":
                    break
        await s.close()
        self.assertEqual(seen, ["sending", "sending", "Turn"] * 2 + ["Done"], "asked again once the process runs")

    async def test_a_request_that_may_not_be_paid_is_not_sent(self):
        self.out(1, {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
        s = CodexSession(Stage("codex", "gpt-x"), "S", "http://x/k", self.stub())
        allowed, seen = [True, True, False], []
        s.sending = mock.AsyncMock(side_effect=lambda: allowed.pop(0))
        await s.start("one")
        await s.send("hint")
        async with asyncio.timeout(20):
            async for ev in s.events():
                seen.append(type(ev).__name__)
        await s.close()
        self.assertEqual((seen, allowed), (["Turn", "Done"], []))

    async def test_usage_limit(self):
        codex = [{"message": "You've hit your usage limit."}, {"message": "slow down", "status": 429},
                 {"code": "rate_limit_exceeded", "message": "later"}]
        cases = [(CodexSession, {"type": "turn.failed", "error": e}) for e in codex]
        cases.append((OpenCodeSession, {"type": "error", "error": {"data": {"statusCode": 429}}}))
        for cls, event in cases:
            with self.subTest(event=event):
                (self.home / "calls.jsonl").unlink(missing_ok=True)
                self.out(1, event)
                s = cls(Stage("codex", "gpt-x"), "S", "http://x/k", self.stub())
                await s.start("one")
                self.assertIsInstance((await self.collect(s, 1))[0], RateLimited)


class OpenCodeTest(SessionBase):
    async def test_only_our_tools_and_session_reuse(self):
        self.out(1, {"type": "text", "sessionID": "S1", "part": {"text": "42"}},
                 {"type": "step_finish", "sessionID": "S1", "part": {"reason": "stop", "tokens": {
                     "input": 38, "output": 5, "reasoning": 2, "cache": {"read": 1160, "write": 0}}}})
        s = OpenCodeSession(Stage("opencode", "openai/gpt-x", "low"), "SYSTEM", "http://127.0.0.1:1/k", self.stub())
        await s.start("one")
        got = await self.collect(s, 2)
        self.assertEqual(got, [Turn(Usage(38, 0, 1160, 7), "openai/gpt-x", "42", "stop"), Done("42")])
        self.assertIn("S1", s.command()[0])
        call, = self.calls()
        config = json.loads(call["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(config["agent"]["ctf"]["tools"], {"*": False, "ctf_*": True})
        self.assertIn("openai/gpt-x#low", call["argv"])

    async def test_exit_code_is_a_failure(self):
        self.out(1)
        (self.home / "code").write_text("3")
        s = OpenCodeSession(Stage("opencode", "a/b"), "S", "http://x/k", self.stub())
        await s.start("one")
        self.assertIsInstance((await self.collect(s, 1))[0], Failed)


class ToolServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.srv = ToolServer()
        self.srv.start()
        self.addCleanup(self.srv.stop)

    async def test_sessions_are_separate_and_revocable(self):
        async def a(name, args): return "a:" + args["cmd"]
        async def b(name, args): raise RuntimeError("secret detail")
        key, url_a = self.srv.register(a)
        _, url_b = self.srv.register(b)
        self.assertEqual(await asyncio.to_thread(call_tool, url_a, "run", {"cmd": "x"}), "a:x")
        with self.assertLogs("ctfsolve.play.mcp", "ERROR"):
            self.assertEqual(await asyncio.to_thread(call_tool, url_b, "run", {"cmd": "x"}), "tool error: RuntimeError")
        await self.srv.unregister(key)
        with self.assertRaises(urllib.error.HTTPError):
            await asyncio.to_thread(call_tool, url_a, "run", {"cmd": "x"})

    async def test_key_as_bearer_token(self):
        async def a(name, args): return "ok"
        key, url = self.srv.register(a)
        body = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
        for token, works in ((key, True), ("x", False), ("", False)):
            req = urllib.request.Request(url.rpartition("/")[0] + "/mcp", body, {"Authorization": f"Bearer {token}"})
            if works:
                self.assertIn(b"submit", await asyncio.to_thread(lambda: urllib.request.urlopen(req).read()))
            else:
                with self.assertRaises(urllib.error.HTTPError):
                    await asyncio.to_thread(urllib.request.urlopen, req)

    async def test_revoking_stops_a_call_that_is_running(self):
        started, after = asyncio.Event(), []

        async def slow(name, args):
            started.set()
            await asyncio.sleep(0.3)
            after.append("side effect")
            return "late"
        key, url = self.srv.register(slow)
        call = asyncio.create_task(asyncio.to_thread(call_tool, url, "submit", {"flag": "x"}))
        await started.wait()
        await self.srv.unregister(key)
        self.assertEqual(await call, "stopped")
        await asyncio.sleep(0.4)
        self.assertEqual(after, [])

    async def test_binds_to_loopback_and_survives_junk(self):
        async def a(name, args): return "ok"
        _, url = self.srv.register(a)
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        self.assertEqual([t["name"] for t in TOOLS], ["run", "view", "submit"])

    async def test_a_picture_is_sent_as_an_image(self):
        server = ToolServer()
        server.start()
        self.addCleanup(server.stop)

        async def handler(name, args):
            return b"\xff\xd8\xffpicture"
        _, url = server.register(handler)
        body = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"view","arguments":{"path":"a"}}}'
        reply = await asyncio.to_thread(lambda: json.loads(urllib.request.urlopen(url, body, timeout=5).read()))
        content, = reply["result"]["content"]
        self.assertEqual((content["type"], content["mimeType"]), ("image", "image/jpeg"))
        self.assertEqual(base64.b64decode(content["data"]), b"\xff\xd8\xffpicture")
        for body in (b"[]", b"{", b'{"id":1}'):
            with self.assertRaises(urllib.error.HTTPError) as e:
                await asyncio.to_thread(urllib.request.urlopen, urllib.request.Request(url, body))
            self.assertEqual(e.exception.code, 400)


class ShapeTest(unittest.TestCase):
    def test_short_output_is_unchanged(self):
        self.assertEqual(shape(b"a\nb\n", 3000, "f"), "a\nb")

    def test_long_output_keeps_head_and_tail(self):
        out = shape(b"".join(b"line %d\n" % i for i in range(5000)), 3000, "/work/out/1.txt")
        self.assertLess(len(out), 3200)
        self.assertTrue(out.startswith("line 0\n") and out.endswith("line 4999"))
        self.assertIn("/work/out/1.txt", out)

    def test_ansi_repeats_and_binary(self):
        self.assertEqual(shape(b"\x1b[31mred\x1b[0m\x1b]0;title\x07", 100, "f"), "red")
        self.assertEqual(shape("флаг где-то здесь".encode(), 100, "f"), "флаг где-то здесь")
        self.assertIn("repeated 99 more times", shape(b"same\n" * 100, 3000, "f"))
        self.assertTrue(shape(bytes(range(256)) * 9, 3000, "f").startswith("[binary, 2304 bytes"))


class PriceTest(unittest.TestCase):
    def test_matches_a_cost_the_cli_reported(self):
        self.assertAlmostEqual(cost_usd("claude-haiku-5-5", Usage(10, 11780, 20835, 225)), 0.00267785, places=8)

    def test_haiku_long_prompt_tier_and_unknown_model(self):
        self.assertAlmostEqual(cost_usd("claude-haiku-5-5", Usage(100_001, 0, 0, 0)), 5 * 0.0100001)
        self.assertEqual(price("claude-haiku-5-5-20251001"), price("claude-haiku-5-5"))
        self.assertIsNone(price("claude-haiku-5-5-turbo"), "another model, not a snapshot")
        self.assertAlmostEqual(cost_usd("openai/gpt-6-luna", Usage(1_000_000, 0, 0, 1_000_000)), 0.6)
        self.assertAlmostEqual(cost_usd("mine", Usage(10**6, 10**6, 10**6, 10**6), {"mine": [1, 2, 3, 4]}), 10)


if __name__ == "__main__":
    unittest.main()
