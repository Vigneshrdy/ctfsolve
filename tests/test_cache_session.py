"""Cache accounting and CLI session isolation, with mocked CLI output. No live calls."""

import json
import subprocess
import unittest
from unittest import mock

from ctfsolve import cli_backends
from ctfsolve.budget import Limits, Meter
from ctfsolve.models import Usage

USER = [{"role": "user", "content": [{"type": "text", "text": "FIRST-TURN"}]}]


def claude_reply(sid: str, *, inp=10, cread=0, cwrite=0, out=7) -> subprocess.CompletedProcess:
    body = {"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "uuid": "u" * 8,
            "structured_output": {"tool": "bash", "cmd": "ls"}, "num_turns": 1, "duration_ms": 5,
            "total_cost_usd": 0.0, "modelUsage": {"claude-haiku-5-5": {}},
            "usage": {"input_tokens": inp, "cache_read_input_tokens": cread,
                      "cache_creation_input_tokens": cwrite, "output_tokens": out}}
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(body).encode(), stderr=b"")


class CacheAccountingTest(unittest.TestCase):
    def test_claude_cache_fields_map_to_usage(self):
        # Claude's input_tokens excludes cache; cache read and write are separate fields
        p = cli_backends.ClaudeCLIProvider("claude-haiku-5-5", session="stateless")
        with mock.patch.object(cli_backends, "_run", return_value=claude_reply("s1", inp=10, cread=80, cwrite=5)):
            turn = p.turn("sys", USER, [{"name": "bash"}])
        u = turn.usage
        self.assertEqual((u.input, u.cached, u.cache_write, u.output), (10, 80, 5, 7))

    def test_budget_counts_each_billed_token_once(self):
        meter = Meter(Limits(max_tokens=10**6), {})
        meter.charge("m", Usage(input=10, cached=80, cache_write=5, output=7))
        self.assertEqual(meter.tokens, 102)

    def test_reasoning_tokens_are_not_in_the_budget_total(self):
        meter = Meter(Limits(max_tokens=10**6), {})
        meter.charge("m", Usage(input=1, output=1, reasoning=999))
        self.assertEqual(meter.tokens, 2)


class SessionIsolationTest(unittest.TestCase):
    def test_second_provider_never_resumes_the_first_session(self):
        a = cli_backends.ClaudeCLIProvider("m", session="resume")
        b = cli_backends.ClaudeCLIProvider("m", session="resume")
        replies = [claude_reply("SID-A"), claude_reply("SID-B")]
        with mock.patch.object(cli_backends, "_run", side_effect=replies) as run:
            a.turn("sys", USER, [{"name": "bash"}])
            b.turn("sys", USER, [{"name": "bash"}])
            argv_b = run.call_args_list[1].args[0]
        self.assertNotIn("--resume", argv_b)   # b opens its own session, not a's
        self.assertEqual((a._sid, b._sid), ("SID-A", "SID-B"))

    def test_resume_sends_only_new_messages_with_its_own_session_id(self):
        p = cli_backends.ClaudeCLIProvider("m", session="resume")
        m2 = USER + [{"role": "assistant", "content": [{"type": "text", "text": "a"}]},
                     {"role": "user", "content": [{"type": "text", "text": "TWO-NEW"}]}]
        with mock.patch.object(cli_backends, "_run", return_value=claude_reply("SID-X")) as run:
            p.turn("sys", USER, [{"name": "bash"}])
            p.turn("sys", m2, [{"name": "bash"}])
            argv = run.call_args_list[1].args[0]
        self.assertEqual(argv[argv.index("--resume") + 1], "SID-X")
        prompt = argv[-1]
        self.assertIn("TWO-NEW", prompt)
        self.assertNotIn("FIRST-TURN", prompt)  # earlier turns are already in the resumed session


if __name__ == "__main__":
    unittest.main()
