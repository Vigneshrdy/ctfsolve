"""Phase 5 regression tests: budget allocation, overshoot accounting, execution audit. Mocked, no live calls."""

import json
import tempfile
import unittest
from pathlib import Path

from ctfsolve.audit import AuditLog, now, reason_for, redact


class FairShareBudgetTest(unittest.TestCase):
    def setUp(self):
        import bench
        self.bench = bench

    def test_no_pilot_budget_keeps_configured_cap(self):
        self.assertEqual(self.bench.pilot_limit(150_000, None, 10**9, trials_left=9), 150_000)

    def test_first_trial_gets_a_fair_share_not_the_whole_pool(self):
        # 9 trials share 150k: the first may use 16,666, not all 150k
        self.assertEqual(self.bench.pilot_limit(150_000, 150_000, 0, trials_left=9), 16_666)

    def test_unused_budget_rolls_forward_to_later_trials(self):
        # first trial spent only 1,000; the remaining 8 trials split 149,000
        self.assertEqual(self.bench.pilot_limit(150_000, 150_000, 1_000, trials_left=8), 18_625)

    def test_last_trial_gets_whatever_remains(self):
        self.assertEqual(self.bench.pilot_limit(150_000, 150_000, 140_000, trials_left=1), 10_000)

    def test_share_never_exceeds_the_configured_cap(self):
        self.assertEqual(self.bench.pilot_limit(10_000, 150_000, 0, trials_left=1), 10_000)

    def test_spent_budget_stops_before_a_trial_starts(self):
        with self.assertRaises(self.bench.PilotBudgetExhausted):
            self.bench.pilot_limit(150_000, 150_000, 150_000, trials_left=3)


class OvershootAccountingTest(unittest.TestCase):
    def setUp(self):
        import bench
        self.bench = bench

    def test_within_cap_records_zero(self):
        totals = {"input_tokens": 60, "cached_tokens": 20, "cache_write_tokens": 5, "output_tokens": 10}
        self.assertEqual(self.bench.overshoot(totals, 100), 0)

    def test_final_call_excess_is_recorded_explicitly(self):
        # 110 billed against a 100 cap: the crossing call is kept, excess is 10
        totals = {"input_tokens": 60, "output_tokens": 50}
        self.assertEqual(self.bench.overshoot(totals, 100), 10)

    def test_reasoning_tokens_are_not_billed(self):
        totals = {"input_tokens": 60, "output_tokens": 30, "reasoning_tokens": 500}
        self.assertEqual(self.bench.overshoot(totals, 100), 0)

    def test_trial_fields_include_overshoot(self):
        self.assertIn("overshoot", self.bench.TRIAL_FIELDS)


class AuditRedactionTest(unittest.TestCase):
    def test_secret_assignments_and_bearer_headers_are_masked(self):
        cmd = "API_TOKEN=abc123 curl -H 'Authorization: Bearer xyz987' -H 'X-API-Key: k1' http://h"
        out = redact(cmd)
        self.assertNotIn("abc123", out)
        self.assertNotIn("xyz987", out)
        self.assertNotIn("k1'", out)
        self.assertIn("API_TOKEN=<redacted>", out)

    def test_flag_shaped_text_is_masked(self):
        self.assertEqual(redact("echo CTF{lab_crypto_deadbeef}"), "echo <flag-shaped>")

    def test_ordinary_commands_are_unchanged(self):
        self.assertEqual(redact("grep -rn 'def main' ."), "grep -rn 'def main' .")

    def test_reason_mapping(self):
        self.assertEqual(reason_for(0, False, False), "ok")
        self.assertEqual(reason_for(124, True, False), "timeout")
        self.assertEqual(reason_for(0, False, True), "output_capped")
        self.assertEqual(reason_for(127, False, False), "command_not_found")
        self.assertEqual(reason_for(2, False, False), "nonzero_exit")

    def test_log_record_has_timestamp_duration_and_redacted_command(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "work" / "audit.jsonl"
            AuditLog(path, "c1").exec_record("PASS=hunter2 ls", started=now(), duration_s=0.25,
                                             exit_code=0, timed_out=False, truncated=False, reason="ok")
            rec = json.loads(path.read_text())
            self.assertEqual(rec["event"], "exec")
            self.assertEqual(rec["duration_ms"], 250)
            self.assertTrue(rec["ts"].endswith("+00:00"))
            self.assertNotIn("hunter2", json.dumps(rec))
            self.assertEqual(len(rec["cmd_sha"]), 16)


if __name__ == "__main__":
    unittest.main()
