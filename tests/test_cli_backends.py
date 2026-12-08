"""CLI backend tests with fake `claude` / `codex` executables. No subscription quota is spent here.

Each fake records its argv and environment, then replays the next canned output (out0, out1, ...).
"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.cli_backends import (ClaudeCLIProvider, CodexCLIProvider, build_action_schema, detect,
                                   render_messages)
from ctfsolve.models import ProviderError

FAKE = '''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_DIR"]
with open(os.path.join(d, "argv.jsonl"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
with open(os.path.join(d, "env.json"), "w") as f:
    json.dump(dict(os.environ), f)
n_path = os.path.join(d, "n")
n = int(open(n_path).read()) if os.path.exists(n_path) else 0
open(n_path, "w").write(str(n + 1))
sys.stdout.write(open(os.path.join(d, f"out{n}")).read())
rc = os.path.join(d, f"rc{n}")
sys.exit(int(open(rc).read()) if os.path.exists(rc) else 0)
'''

CLAUDE_BASH = {"type": "result", "subtype": "success", "is_error": False, "session_id": "S1",
               "uuid": "abcdef12-0000-0000-0000-000000000000", "duration_ms": 1200,
               "total_cost_usd": 0.01, "num_turns": 2,
               "usage": {"input_tokens": 2, "output_tokens": 50,
                         "cache_read_input_tokens": 900, "cache_creation_input_tokens": 100},
               "modelUsage": {"claude-test-model": {}},
               "structured_output": {"tool": "bash", "cmd": "ls /challenge", "sha256": "", "start": 0,
                                     "end": 0, "kind": "", "summary": "", "flag": "", "reason": ""}}

CODEX_SUBMIT = "\n".join([
    json.dumps({"type": "thread.started", "thread_id": "T1"}),
    json.dumps({"type": "item.completed", "item": {"id": "i0", "type": "command_execution", "command": "ls"}}),
    json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": json.dumps(
        {"tool": "submit_flag", "cmd": "", "sha256": "", "start": 0, "end": 0, "kind": "", "summary": "",
         "flag": "CTF{x}", "reason": ""})}}),
    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400,
                                                     "cache_write_input_tokens": 0, "output_tokens": 30,
                                                     "reasoning_output_tokens": 5}}),
]) + "\n"


class FakeCLI(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.state = self.dir / "state"
        self.state.mkdir()
        self.claude = self._script("claude")
        self.codex = self._script("codex")
        self.env = mock.patch.dict(os.environ, {"FAKE_DIR": str(self.state)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def _script(self, name):
        p = self.bin / name
        p.write_text(FAKE)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return str(p)

    def reply(self, i, text, rc=0):
        (self.state / f"out{i}").write_text(text)
        if rc:
            (self.state / f"rc{i}").write_text(str(rc))

    def calls(self):
        return [json.loads(l) for l in (self.state / "argv.jsonl").read_text().splitlines()]

    def last_env(self):
        return json.loads((self.state / "env.json").read_text())


BASE_MSGS = [{"role": "user", "content": [{"type": "text", "text": "Begin."}]}]


class ClaudeBackendTest(FakeCLI):
    def test_stateless_call_disables_tools_and_parses_action(self):
        self.reply(0, json.dumps(CLAUDE_BASH))
        p = ClaudeCLIProvider("", session="stateless", binary=self.claude)
        turn = p.turn("SYS", BASE_MSGS, [{"name": "bash"}, {"name": "submit_flag"}])
        argv = self.calls()[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--setting-sources", argv)
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        self.assertEqual(schema["properties"]["tool"]["enum"], ["bash", "submit_flag", "give_up"])
        self.assertEqual(turn.tool_calls[0].name, "bash")
        self.assertEqual(turn.tool_calls[0].args, {"cmd": "ls /challenge"})
        self.assertEqual((turn.usage.input, turn.usage.output, turn.usage.cached, turn.usage.cache_write),
                         (2, 50, 900, 100))
        self.assertEqual(turn.model, "claude-test-model")
        self.assertEqual(turn.meta["reported_cost_usd"], 0.01)
        self.assertEqual(turn.meta["source"], "claude-cli")

    def test_resume_sends_session_id_and_only_new_results(self):
        self.reply(0, json.dumps(CLAUDE_BASH))
        self.reply(1, json.dumps(dict(CLAUDE_BASH, session_id="S1")))
        p = ClaudeCLIProvider("", session="resume", binary=self.claude)
        msgs = list(BASE_MSGS)
        p.turn("SYS", msgs, [{"name": "bash"}])
        msgs = msgs + [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "bash",
                                               "input": {"cmd": "ls"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                          "content": "flag.txt"}]},
        ]
        p.turn("SYS", msgs, [{"name": "bash"}])
        first, second = self.calls()
        self.assertNotIn("--resume", first)
        self.assertIn("--system-prompt", first)
        self.assertEqual(second[second.index("--resume") + 1], "S1")
        self.assertNotIn("--system-prompt", second)
        prompt = second[-1]
        self.assertIn("RESULT t1: flag.txt", prompt)
        self.assertNotIn("ACTION bash", prompt)  # the CLI already holds its own action

    def test_is_error_raises(self):
        self.reply(0, json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}))
        p = ClaudeCLIProvider("", binary=self.claude)
        with self.assertRaises(ProviderError):
            p.turn("SYS", BASE_MSGS, [{"name": "bash"}])

    def test_give_up_maps_to_text_without_tool_call(self):
        out = dict(CLAUDE_BASH)
        out["structured_output"] = {"tool": "give_up", "cmd": "", "sha256": "", "start": 0, "end": 0,
                                    "kind": "", "summary": "", "flag": "", "reason": "no path left"}
        self.reply(0, json.dumps(out))
        turn = ClaudeCLIProvider("", binary=self.claude).turn("SYS", BASE_MSGS, [{"name": "bash"}])
        self.assertEqual(turn.tool_calls, ())
        self.assertEqual(turn.text, "GIVE_UP: no path left")

    def test_api_key_is_stripped_from_child_environment(self):
        self.reply(0, json.dumps(CLAUDE_BASH))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "SHOULD-NOT-LEAK"}):
            ClaudeCLIProvider("", binary=self.claude).turn("SYS", BASE_MSGS, [{"name": "bash"}])
        self.assertNotIn("ANTHROPIC_API_KEY", self.last_env())


class CodexBackendTest(FakeCLI):
    def test_stateless_call_is_ephemeral_read_only_and_tools_off(self):
        self.reply(0, CODEX_SUBMIT)
        p = CodexCLIProvider("", session="stateless", binary=self.codex)
        turn = p.turn("SYS", BASE_MSGS, [{"name": "bash"}, {"name": "submit_flag"}])
        argv = self.calls()[0]
        self.assertIn("--ephemeral", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        for feature in ("shell_tool", "unified_exec", "view_image"):
            self.assertIn(feature, argv)
        self.assertIn("--output-schema", argv)
        self.assertEqual(turn.tool_calls[0].name, "submit_flag")
        self.assertEqual(turn.tool_calls[0].args, {"flag": "CTF{x}"})
        # input_tokens includes cached tokens on the Codex side; our uncached input is the difference.
        self.assertEqual((turn.usage.input, turn.usage.cached, turn.usage.output), (600, 400, 30))
        self.assertEqual(turn.meta["backend_tool_calls"], 1)

    def test_resume_uses_thread_id_and_no_sandbox_flag(self):
        self.reply(0, CODEX_SUBMIT)
        self.reply(1, CODEX_SUBMIT.replace('"submit_flag"', '"submit_flag"'))
        p = CodexCLIProvider("", session="resume", binary=self.codex)
        p.turn("SYS", BASE_MSGS, [{"name": "bash"}])
        msgs = BASE_MSGS + [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                                           "content": "out"}]}]
        p.turn("SYS", msgs, [{"name": "bash"}])
        first, second = self.calls()
        self.assertEqual(second[:3], ["exec", "resume", "T1"])
        self.assertNotIn("-s", second)
        self.assertNotIn("--ephemeral", first[:0] + second)

    def test_no_action_raises(self):
        self.reply(0, json.dumps({"type": "turn.completed", "usage": {}}) + "\n")
        with self.assertRaises(ProviderError):
            CodexCLIProvider("", binary=self.codex).turn("SYS", BASE_MSGS, [{"name": "bash"}])


class DetectTest(FakeCLI):
    def test_detect_reports_login_without_identifiers(self):
        self.reply(0, "2.1.339 (Claude Code)\n")
        self.reply(1, json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro",
                                  "email": "secret@example.invalid"}))
        self.reply(2, "codex-cli 0.174.0\n")
        self.reply(3, "Logged in using ChatGPT\n")
        with mock.patch("ctfsolve.cli_backends.shutil.which", side_effect=lambda b: b):
            d = detect(claude_bin=self.claude, codex_bin=self.codex)
        self.assertTrue(d["claude"]["logged_in"])
        self.assertEqual(d["claude"]["plan"], "pro")
        self.assertTrue(d["codex"]["logged_in"])
        self.assertNotIn("secret@example.invalid", json.dumps(d))


class SchemaTest(unittest.TestCase):
    def test_schema_is_strict_and_enumerates_tools(self):
        s = build_action_schema(["bash", "read_skill"])
        self.assertFalse(s["additionalProperties"])
        self.assertEqual(s["required"], ["tool"])  # other fields are optional: fewer filler tokens per call
        self.assertIn("give_up", s["properties"]["tool"]["enum"])

    def test_render_skips_assistant_when_asked(self):
        msgs = [{"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "r"}]}]
        self.assertNotIn("ASSISTANT", render_messages(msgs, skip_assistant=True))
        self.assertIn("ASSISTANT", render_messages(msgs))


if __name__ == "__main__":
    unittest.main()
