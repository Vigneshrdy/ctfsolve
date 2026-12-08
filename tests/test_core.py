"""Unit tests for pure logic: blobs, output shaping, budget, verification, ladder, trimming, tools, triage."""

import json
import re
import tempfile
import time
import unittest
from pathlib import Path

from ctfsolve.adapter import FakeAdapter
from ctfsolve.blobs import Blobs
from ctfsolve.budget import Limits, Meter, Prices
from ctfsolve.ladder import Ladder, Rung
from ctfsolve.models import Usage
from ctfsolve.output import read_output, shape
from ctfsolve.sandbox import ExecResult
from ctfsolve.solver import compact_view
from ctfsolve.store import Store
from ctfsolve.tools import ToolBox
from ctfsolve.triage import identify, route
from ctfsolve.verify import Verifier

FLAG_RE = re.compile(r"CTF\{[^{}\s]+\}")


class ScriptedSandbox:
    """Replays canned outputs. Never executes anything on the host."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.cmds = []

    def exec(self, cmd, timeout_s=60):
        self.cmds.append(cmd)
        out, code = self.outputs.pop(0)
        return ExecResult(code, out, False, False)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.blobs = Blobs(self.root / "blobs")
        self.store = Store(self.root / "state.sqlite")
        self.store.upsert_challenge("c1", "t", "misc", "running")

    def tearDown(self):
        self._tmp.cleanup()


class BlobsTest(Base):
    def test_put_get_roundtrip_and_dedupe(self):
        a = self.blobs.put(b"hello")
        b = self.blobs.put(b"hello")
        self.assertEqual(a, b)
        self.assertEqual(self.blobs.get(a), b"hello")

    def test_memo_computes_once(self):
        calls = []
        sha = self.blobs.put(b"x")

        def compute():
            calls.append(1)
            return {"kind": "text"}

        self.assertEqual(self.blobs.memo("triage", sha, compute), {"kind": "text"})
        self.assertEqual(self.blobs.memo("triage", sha, compute), {"kind": "text"})
        self.assertEqual(len(calls), 1)

    def test_rejects_malformed_sha(self):
        with self.assertRaises(ValueError):
            self.blobs.get("../etc/passwd")


class OutputTest(Base):
    def test_small_text_passes_through(self):
        text, sha = shape(b"flag is here\n", self.blobs)
        self.assertEqual(text, "flag is here\n")
        self.assertEqual(self.blobs.get(sha), b"flag is here\n")

    def test_long_output_keeps_head_tail_and_pointer(self):
        data = "\n".join(f"line {i}" for i in range(1000)).encode()
        text, sha = shape(data, self.blobs)
        self.assertIn("line 0\n", text)
        self.assertIn("line 999", text)
        self.assertNotIn("line 500\n", text)
        self.assertIn(sha, text)
        self.assertLess(len(text), len(data) // 4)

    def test_binary_gets_stub_and_hex_preview(self):
        data = b"\x00\x01\x02ELF" + bytes(range(200))
        text, sha = shape(data, self.blobs)
        self.assertIn("binary output", text)
        self.assertIn(sha, text)
        self.assertIn("00 01 02", text)

    def test_read_output_line_range(self):
        data = "\n".join(f"row{i}" for i in range(1, 11)).encode()
        sha = self.blobs.put(data)
        out = read_output(self.blobs, sha, 3, 4)
        self.assertIn("row3", out)
        self.assertIn("row4", out)
        self.assertNotIn("row5", out)

    def test_read_output_binary_chunk(self):
        data = bytes(range(256)) * 4
        sha = self.blobs.put(data)
        out = read_output(self.blobs, sha, 2, None)
        self.assertIn("bytes 512-1023", out)

    def test_shaping_disabled_still_capped(self):
        data = b"a" * 50_000
        text, _ = shape(data, self.blobs, enabled=False)
        self.assertLess(len(text), 24_100)


class BudgetTest(unittest.TestCase):
    def test_cost_uses_configured_prices(self):
        m = Meter(Limits(), {"m": Prices(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75)})
        cost = m.charge("m", Usage(input=1_000_000, output=100_000, cached=1_000_000, cache_write=0))
        self.assertAlmostEqual(cost, 3.0 + 1.5 + 0.3)
        self.assertEqual(m.unpriced_turns, 0)

    def test_unknown_price_is_counted_not_guessed(self):
        m = Meter(Limits(), {})
        self.assertEqual(m.charge("unknown-model", Usage(input=10, output=10)), 0.0)
        self.assertEqual(m.unpriced_turns, 1)

    def test_stop_reasons(self):
        t = [0.0]
        m = Meter(Limits(max_turns=2), {}, clock=lambda: t[0])
        m.charge("x", Usage())
        m.charge("x", Usage())
        self.assertEqual(m.stop_reason(), "max_turns")
        m2 = Meter(Limits(max_tokens=5), {}, clock=lambda: t[0])
        m2.charge("x", Usage(input=5))
        self.assertEqual(m2.stop_reason(), "max_tokens")
        m3 = Meter(Limits(max_wall_s=10), {}, clock=lambda: t[0])
        t[0] = 11.0
        self.assertEqual(m3.stop_reason(), "max_wall")


class VerifyTest(Base):
    def setUp(self):
        super().setUp()
        self.adapter = FakeAdapter({"c1": "CTF{right_1}"})
        # Store timestamps use time.time(), so the verifier clock must start from real time too.
        self.now = [time.time()]
        self.v = Verifier(self.store, self.adapter, FLAG_RE, self.root / "work",
                          clock=lambda: self.now[0])

    def test_format_reject_never_hits_platform(self):
        r = self.v.submit("c1", "not a flag")
        self.assertEqual(r.status, "format_reject")
        self.assertEqual(self.adapter.submissions, [])

    def test_placeholder_rejected(self):
        self.assertEqual(self.v.submit("c1", "CTF{flag}").status, "placeholder")
        self.assertEqual(self.adapter.submissions, [])

    def test_correct_is_recorded_once(self):
        r = self.v.submit("c1", "  `CTF{right_1}`  ")
        self.assertEqual(r.status, "correct")
        self.assertEqual(r.flag, "CTF{right_1}")
        lines = (self.root / "work" / "flags.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["confidence"], "OBSERVED")
        again = self.v.submit("c1", "CTF{right_1}")
        self.assertEqual(again.status, "correct")
        self.assertEqual(len(self.adapter.submissions), 1)

    def test_cooldown_after_wrong_then_release(self):
        self.assertEqual(self.v.submit("c1", "CTF{wrong_a}").status, "incorrect")
        self.now[0] += 5
        self.assertEqual(self.v.submit("c1", "CTF{wrong_b}").status, "cooldown")
        self.assertEqual(len(self.adapter.submissions), 1)
        self.now[0] += 60
        self.assertEqual(self.v.submit("c1", "CTF{wrong_b}").status, "incorrect")
        self.assertEqual(len(self.adapter.submissions), 2)

    def test_duplicate_wrong_not_resent(self):
        self.v.submit("c1", "CTF{wrong_a}")
        self.now[0] += 1000
        r = self.v.submit("c1", "CTF{wrong_a}")
        self.assertEqual(r.status, "incorrect")
        self.assertEqual(len(self.adapter.submissions), 1)


class LadderTest(unittest.TestCase):
    def rungs(self, n):
        return [Rung(f"r{i}", "anthropic", f"m{i}") for i in range(n)]

    def test_stall_escalates_then_exhausts(self):
        lad = Ladder(self.rungs(2), stall_turns=3)
        self.assertEqual([lad.observe(new_info=False) for _ in range(2)], ["ok", "ok"])
        self.assertEqual(lad.observe(new_info=False), "escalated")
        self.assertEqual(lad.rung.name, "r1")
        self.assertEqual([lad.observe(new_info=False) for _ in range(2)], ["ok", "ok"])
        self.assertEqual(lad.observe(new_info=False), "exhausted")

    def test_progress_resets_idle_counter(self):
        lad = Ladder(self.rungs(2), stall_turns=2)
        lad.observe(new_info=False)
        lad.observe(new_info=True)
        self.assertEqual(lad.observe(new_info=False), "ok")
        self.assertEqual(lad.index, 0)


class CompactTest(unittest.TestCase):
    def test_old_long_results_become_pointers_and_source_is_untouched(self):
        big = "x" * 500
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "start"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "bash", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": big}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "bash", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": big}]},
        ]
        view = compact_view(messages, {"t1": "a" * 64, "t2": "b" * 64}, keep=2)
        self.assertIn("sha256=" + "a" * 64, view[2]["content"][0]["content"])
        self.assertEqual(view[4]["content"][0]["content"], big)
        self.assertEqual(messages[2]["content"][0]["content"], big)


class ToolBoxTest(Base):
    def make(self, outputs, adapter=None, skill=None):
        adapter = adapter or FakeAdapter({"c1": "CTF{right_1}"})
        sb = ScriptedSandbox(outputs)
        v = Verifier(self.store, adapter, FLAG_RE, self.root / "work")
        tb = ToolBox(cid="c1", sandbox=sb, blobs=self.blobs, store=self.store, verifier=v,
                     flag_re=FLAG_RE, candidates_path=self.root / "work" / "candidates.jsonl",
                     skill_path=skill)
        return tb, sb, adapter

    def test_identical_bash_call_is_not_rerun(self):
        tb, sb, _ = self.make([(b"out\n", 0)])
        first = tb.call("bash", {"cmd": "echo out"})
        second = tb.call("bash", {"cmd": "echo out"})
        self.assertEqual(len(sb.cmds), 1)
        self.assertTrue(first.new_info)
        self.assertIn("not re-executed", second.text)
        self.assertFalse(second.new_info)

    def test_bad_timeout_value_does_not_crash(self):
        tb, sb, _ = self.make([(b"ok\n", 0)])
        r = tb.call("bash", {"cmd": "echo ok", "timeout_s": "soon"})
        self.assertFalse(r.is_error)
        self.assertEqual(len(sb.cmds), 1)

    def test_flag_in_output_logged_as_unverified_candidate(self):
        tb, _, _ = self.make([(b"here: CTF{right_1}\n", 0)])
        tb.call("bash", {"cmd": "cat secret"})
        rows = [json.loads(l) for l in (self.root / "work" / "candidates.jsonl").read_text().splitlines()]
        self.assertEqual(rows[0]["status"], "UNVERIFIED")
        self.assertEqual(rows[0]["candidate"], "CTF{right_1}")

    def test_submit_flag_sets_solved_flag(self):
        tb, _, _ = self.make([])
        r = tb.call("submit_flag", {"flag": "CTF{right_1}"})
        self.assertEqual(r.solved_flag, "CTF{right_1}")

    def test_add_fact_validates_kind_and_length(self):
        tb, _, _ = self.make([])
        self.assertTrue(tb.call("add_fact", {"kind": "bogus", "summary": "x"}).is_error)
        self.assertTrue(tb.call("add_fact", {"kind": "finding", "summary": "y" * 301}).is_error)
        ok = tb.call("add_fact", {"kind": "finding", "summary": "key is 0x41"})
        self.assertTrue(ok.new_info)

    def test_read_skill_only_offered_when_skill_exists(self):
        tb, _, _ = self.make([])
        self.assertNotIn("read_skill", [s["name"] for s in tb.schemas()])
        skill = self.root / "SKILL.md"
        skill.write_text("---\nname: x\n---\nbody")
        tb2, _, _ = self.make([], skill=skill)
        self.assertIn("read_skill", [s["name"] for s in tb2.schemas()])
        self.assertIn("body", tb2.call("read_skill", {}).text)


class TriageTest(unittest.TestCase):
    def test_identify_and_route(self):
        self.assertEqual(identify(b"\x7fELF\x02\x01"), "elf")
        self.assertEqual(identify(b"hello world\n"), "text")
        self.assertEqual(identify(b"\x00\x01\x02\x03"), "binary")
        self.assertEqual(route(["text", "elf"]), "reverse")
        self.assertEqual(route(["text"]), "misc")


if __name__ == "__main__":
    unittest.main()
