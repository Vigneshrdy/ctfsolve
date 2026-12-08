"""Phase 4 regression tests: platform-id runtime map, and harness fixes (one section per fix)."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve import cli_backends
from ctfsolve.meta import ChallengeMeta
from ctfsolve.platform_ids import read_map, write_map

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"
MSGS = [{"role": "user", "content": [{"type": "text", "text": "Begin."}]}]


class PlatformIdTest(unittest.TestCase):
    def test_definitions_carry_no_platform_id(self):
        # challenge definitions must stay deterministic: no platform-assigned ids committed
        for p in sorted(LAB.glob("lab-*/challenge.json")):
            self.assertNotIn("platform_id", json.loads(p.read_text()), p)

    def test_load_rejects_platform_id_inside_definition(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "challenge.json"
            p.write_text(json.dumps({"id": "x-1", "name": "X", "category": "misc",
                                     "description": "d", "platform_id": "7"}))
            with self.assertRaises(ValueError):
                ChallengeMeta.load(p)

    def test_load_takes_platform_id_from_runtime_map(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "challenge.json"
            p.write_text(json.dumps({"id": "x-1", "name": "X", "category": "misc", "description": "d"}))
            self.assertIsNone(ChallengeMeta.load(p).platform_id)
            self.assertEqual(ChallengeMeta.load(p, platform_ids={"x-1": "42"}).platform_id, "42")

    def test_map_round_trip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "runtime" / "platform_ids.json"
            self.assertEqual(read_map(path), {})
            write_map(path, {"lab-02": "2", "lab-01": "1"})
            self.assertEqual(read_map(path), {"lab-01": "1", "lab-02": "2"})
            self.assertEqual(list(json.loads(path.read_text())), ["lab-01", "lab-02"])  # sorted, stable


class ActionProtocolTest(unittest.TestCase):
    """Fix 1: the CLI system prompt must state the reply format. Pilot lab-17 gave up on turn 1 otherwise."""

    CLAUDE_OK = json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "session_id": "S", "uuid": "u" * 8,
        "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0,
                  "cache_creation_input_tokens": 0},
        "modelUsage": {"m": {}},
        "structured_output": {"tool": "bash", "cmd": "ls", "sha256": "", "start": 0, "end": 0,
                              "kind": "", "summary": "", "flag": "", "reason": ""}})

    def test_claude_system_prompt_states_reply_format(self):
        done = subprocess.CompletedProcess([], 0, stdout=self.CLAUDE_OK.encode(), stderr=b"")
        with mock.patch.object(cli_backends, "_run", return_value=done) as run:
            cli_backends.ClaudeCLIProvider("", session="stateless", binary="claude").turn(
                "SYS", MSGS, [{"name": "bash"}])
        argv = run.call_args[0][0]
        prompt = argv[argv.index("--system-prompt") + 1]
        self.assertIn("SYS", prompt)
        self.assertIn("no native tools", prompt)
        self.assertIn("bash", prompt)


if __name__ == "__main__":
    unittest.main()
