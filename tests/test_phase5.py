"""Phase 5 regression tests: budget allocation and overshoot accounting. Mocked, no live calls."""

import unittest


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


if __name__ == "__main__":
    unittest.main()
