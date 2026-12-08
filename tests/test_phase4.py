"""Phase 4 regression tests: platform-id runtime map, and harness fixes (one section per fix)."""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve import cli_backends
from ctfsolve.adapter import FakeAdapter
from ctfsolve.blobs import Blobs
from ctfsolve.budget import Limits, Meter
from ctfsolve.ladder import Ladder, Rung
from ctfsolve.meta import ChallengeMeta
from ctfsolve.models import ScriptedProvider, ToolCall, Turn, Usage
from ctfsolve.platform_ids import read_map, write_map
from ctfsolve.sandbox import ExecResult
from ctfsolve.solver import solve
from ctfsolve.store import Store
from ctfsolve.tools import ToolBox
from ctfsolve.verify import Verifier

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"
MSGS = [{"role": "user", "content": [{"type": "text", "text": "Begin."}]}]
FLAG_RE = re.compile(r"CTF\{[^{}\s]+\}")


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


class ScriptedSandbox:
    def __init__(self):
        self.cmds = []

    def exec(self, cmd, timeout_s=60):
        self.cmds.append(cmd)
        return ExecResult(0, b"ok\n", False, False)


class GiveUpGateTest(unittest.TestCase):
    """Fix 2: GIVE_UP before any tool attempt is rejected once, so the model has to try a tool first."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.blobs = Blobs(self.root / "blobs")
        self.store = Store(self.root / "state.sqlite")
        self.store.upsert_challenge("c1", "t", "misc", "running")
        self.meta = ChallengeMeta(id="c1", name="t", category="misc", description="d", files=(), dir=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def run_solve(self, turns):
        sb = ScriptedSandbox()
        verifier = Verifier(self.store, FakeAdapter({"c1": "CTF{x}"}), FLAG_RE, self.root / "work")
        tb = ToolBox(cid="c1", sandbox=sb, blobs=self.blobs, store=self.store, verifier=verifier,
                     flag_re=FLAG_RE, candidates_path=self.root / "work" / "candidates.jsonl", skill_path=None)
        provider = ScriptedProvider(turns)
        out = solve(meta=self.meta, ladder=Ladder([Rung("r0", "scripted", "m")]), toolbox=tb,
                    meter=Meter(Limits(max_turns=10, max_tokens=10**6), {}), store=self.store,
                    provider_for=lambda rung: provider, flag_format="CTF", compact_after=0)
        return out, provider

    def bash(self, cid="t1"):
        return Turn("", (ToolCall(cid, "bash", {"cmd": "ls"}),), Usage(input=1, output=1), "scripted")

    def give_up(self, text="GIVE_UP: no idea"):
        return Turn(text, (), Usage(input=1, output=1), "scripted")

    def test_give_up_before_any_tool_is_rejected_and_model_gets_another_turn(self):
        out, provider = self.run_solve([self.give_up(), self.bash(), self.give_up("GIVE_UP: done")])
        self.assertEqual(out.status, "gave_up")
        self.assertEqual(len(provider.requests), 3)
        # the second request carries the rejection: user, assistant GIVE_UP, user gate message
        self.assertEqual(provider.requests[1]["n_messages"], 3)

    def test_give_up_after_a_tool_attempt_is_accepted_immediately(self):
        out, provider = self.run_solve([self.bash(), self.give_up("GIVE_UP: stuck")])
        self.assertEqual(out.status, "gave_up")
        self.assertEqual(len(provider.requests), 2)

    def test_gate_fires_once_so_a_repeated_give_up_is_accepted(self):
        out, provider = self.run_solve([self.give_up(), self.give_up("GIVE_UP: again")])
        self.assertEqual(out.status, "gave_up")
        self.assertEqual(len(provider.requests), 2)


class ToolLoggingTest(unittest.TestCase):
    """Fix 3: every tool call is recorded. Before this, tool_run held only bash, so non-bash turns went unseen."""

    def test_every_tool_call_is_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            store = Store(root / "state.sqlite")
            store.upsert_challenge("c1", "t", "misc", "running")
            verifier = Verifier(store, FakeAdapter({"c1": "CTF{x}"}), FLAG_RE, root / "work")
            tb = ToolBox(cid="c1", sandbox=ScriptedSandbox(), blobs=Blobs(root / "blobs"), store=store,
                         verifier=verifier, flag_re=FLAG_RE, candidates_path=root / "work" / "c.jsonl",
                         skill_path=None)
            tb.call("bash", {"cmd": "ls"})
            tb.call("add_fact", {"kind": "finding", "summary": "listing read"})
            tb.call("submit_flag", {"flag": "CTF{wrong_1}"})
            names = [r[0] for r in store.db.execute("SELECT name FROM tool_run ORDER BY id")]
            self.assertEqual(names, ["bash", "add_fact", "submit_flag"])


class CompactionStabilityTest(unittest.TestCase):
    """Fix 4: with compact_block > 1 the trimmed prefix changes only at block boundaries, so the prompt
    cache can keep reading earlier turns. Counts turns whose earlier rendered history changed."""

    def changed_steps(self, block: int, turns: int = 14, keep: int = 6) -> int:
        from ctfsolve.solver import compact_view
        msgs = [{"role": "user", "content": [{"type": "text", "text": "Begin."}]}]
        sha = {}
        for i in range(turns):
            tid = f"t{i}"
            msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "bash",
                                                           "input": {"cmd": "x"}}]})
            msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                      "content": "y" * 600}]})
            sha[tid] = "0" * 64
        views = [compact_view(msgs[:n], sha, keep, block) for n in range(keep + 2, len(msgs) + 1, 2)]
        return sum(1 for a, b in zip(views, views[1:]) if a != b[:len(a)])

    # block counts messages; each turn adds two (action + result), so block=8 is one boundary per 4 turns.
    def test_larger_blocks_edit_history_less_often(self):
        every_turn = self.changed_steps(block=1)
        every_two = self.changed_steps(block=4)
        every_four = self.changed_steps(block=8)
        self.assertGreaterEqual(every_turn, 9)   # the boundary moves each turn once trimming starts
        self.assertLess(every_two, every_turn)
        self.assertLess(every_four, every_two)
        self.assertLessEqual(every_four, 3)


class ActionSchemaTest(unittest.TestCase):
    """Fix 6: only `tool` is required, so a minimal action must still parse into the right tool call."""

    def test_minimal_bash_action_becomes_tool_call(self):
        turn = cli_backends.action_to_turn({"tool": "bash", "cmd": "ls /challenge"}, call_id="c",
                                           usage=Usage(), model="m", meta={}, wall_s=0.0)
        self.assertEqual(turn.tool_calls[0].name, "bash")
        self.assertEqual(turn.tool_calls[0].args, {"cmd": "ls /challenge"})

    def test_empty_fields_are_dropped_from_args(self):
        turn = cli_backends.action_to_turn({"tool": "submit_flag", "flag": "CTF{a}", "cmd": "", "start": 0},
                                           call_id="c", usage=Usage(), model="m", meta={}, wall_s=0.0)
        self.assertEqual(turn.tool_calls[0].args, {"flag": "CTF{a}"})


class ResumeCostTest(unittest.TestCase):
    """Fix 5: resume-mode cost is a running session total. Per-call cost must be the difference, or the
    sum over a session overcounts (Phase 2 and Phase 4 resume cost figures were affected)."""

    @staticmethod
    def output(session, total_cost):
        return subprocess.CompletedProcess([], 0, stderr=b"", stdout=json.dumps({
            "type": "result", "subtype": "success", "is_error": False, "session_id": session, "uuid": "u" * 8,
            "usage": {"input_tokens": 2, "output_tokens": 4, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 600},
            "modelUsage": {"m": {}}, "total_cost_usd": total_cost,
            "structured_output": {"tool": "bash", "cmd": "ls", "sha256": "", "start": 0, "end": 0,
                                  "kind": "", "summary": "", "flag": "", "reason": ""}}).encode())

    def test_resume_records_per_call_cost_not_running_total(self):
        outs = [self.output("S", 0.10), self.output("S", 0.25)]
        p = cli_backends.ClaudeCLIProvider("", session="resume", binary="claude")
        with mock.patch.object(cli_backends, "_run", side_effect=outs):
            t1 = p.turn("SYS", MSGS, [{"name": "bash"}])
            t2 = p.turn("SYS", MSGS + [{"role": "assistant", "content": []}], [{"name": "bash"}])
        self.assertAlmostEqual(t1.meta["reported_cost_usd"], 0.10)
        self.assertAlmostEqual(t2.meta["reported_cost_usd"], 0.15)
        self.assertAlmostEqual(t1.meta["reported_cost_usd"] + t2.meta["reported_cost_usd"], 0.25)

    def test_stateless_cost_is_reported_as_is(self):
        p = cli_backends.ClaudeCLIProvider("", session="stateless", binary="claude")
        with mock.patch.object(cli_backends, "_run", side_effect=[self.output("S", 0.10),
                                                                  self.output("T", 0.10)]):
            a = p.turn("SYS", MSGS, [{"name": "bash"}])
            b = p.turn("SYS", MSGS, [{"name": "bash"}])
        self.assertAlmostEqual(a.meta["reported_cost_usd"], 0.10)
        self.assertAlmostEqual(b.meta["reported_cost_usd"], 0.10)


class BudgetTerminationTest(unittest.TestCase):
    """Graceful budget stop, with mocked model responses. No live usage is spent."""

    def test_pilot_limit_is_the_smaller_of_trial_cap_and_remaining_budget(self):
        import bench
        self.assertEqual(bench.pilot_limit(150_000, None, 10**9), 150_000)   # no pilot budget set
        self.assertEqual(bench.pilot_limit(150_000, 150_000, 0), 150_000)
        self.assertEqual(bench.pilot_limit(150_000, 150_000, 140_000), 10_000)  # remainder wins

    def test_pilot_limit_stops_when_budget_is_spent(self):
        import bench
        with self.assertRaises(bench.PilotBudgetExhausted):
            bench.pilot_limit(150_000, 150_000, 150_000)

    def test_solver_stops_after_the_turn_that_crosses_the_cap(self):
        from ctfsolve.budget import Limits, Meter
        from ctfsolve.solver import solve
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            store = Store(root / "state.sqlite")
            store.upsert_challenge("c1", "t", "misc", "running")
            verifier = Verifier(store, FakeAdapter({"c1": "CTF{x}"}), FLAG_RE, root / "work")
            tb = ToolBox(cid="c1", sandbox=ScriptedSandbox(), blobs=Blobs(root / "blobs"), store=store,
                         verifier=verifier, flag_re=FLAG_RE, candidates_path=root / "work" / "c.jsonl",
                         skill_path=None)
            meta = ChallengeMeta(id="c1", name="t", category="misc", description="d", files=(), dir=root)
            # each mocked turn costs 110 billed tokens; the cap is 100
            turn = Turn("", (ToolCall("t1", "bash", {"cmd": "ls"}),), Usage(input=60, output=50), "m-mock")
            provider = ScriptedProvider([turn] * 5)
            out = solve(meta=meta, ladder=Ladder([Rung("r0", "scripted", "m")]), toolbox=tb,
                        meter=Meter(Limits(max_tokens=100, max_turns=50), {}), store=store,
                        provider_for=lambda rung: provider, flag_format="CTF", compact_after=0)
            self.assertEqual(out.status, "budget")
            self.assertEqual(out.detail, "max_tokens")
            self.assertEqual(len(provider.requests), 1)        # no call starts after the cap is crossed
            self.assertEqual(store.totals("c1")["model_calls"], 1)  # the crossing turn is still recorded


if __name__ == "__main__":
    unittest.main()
