"""Phase 3 deterministic tests: config wizard, lab dataset generator, benchmark harness. No CTFd, no CLI calls."""

import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

import bench
from ctfsolve import __main__ as cli
from ctfsolve.config import Config
from ctfsolve.meta import ChallengeMeta
from ctfsolve.wizard import WizardError, validate, write

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dataset = load_module("make_dataset", ROOT / "lab" / "make_dataset.py")

GOOD = dict(ctfd_url="http://127.0.0.1:8000", token_env="CTFD_TOKEN", provider="claude-cli",
            session="stateless", max_tokens=150_000, max_turns=8, max_wall_s=600, allow_remote=False)


class WizardTest(unittest.TestCase):
    def test_local_target_builds_loadable_config(self):
        cfg = validate(**GOOD)
        self.assertEqual(cfg["lab_allowed_hosts"], ["127.0.0.1"])
        self.assertEqual(cfg["sandbox"]["network"], "none")
        with tempfile.TemporaryDirectory() as d:
            path = write(cfg, Path(d) / "c.json")
            loaded = Config.load(path)
            self.assertEqual(loaded.rungs[0].provider, "claude-cli")
            self.assertEqual(loaded.rungs[0].session, "stateless")
            self.assertNotIn("CTFD_TOKEN=", path.read_text().replace('"CTFD_TOKEN"', ""))

    def test_remote_host_refused_without_explicit_flag(self):
        with self.assertRaises(WizardError):
            validate(**{**GOOD, "ctfd_url": "https://ctf.example.org"})
        cfg = validate(**{**GOOD, "ctfd_url": "https://ctf.example.org", "allow_remote": True})
        self.assertEqual(cfg["lab_allowed_hosts"], ["ctf.example.org"])

    def test_token_value_cannot_be_passed_as_env_name(self):
        with self.assertRaises(WizardError):
            validate(**{**GOOD, "token_env": "ctfd_49c1f0abcdef"})

    def test_bad_scheme_and_out_of_range_limits_refused(self):
        with self.assertRaises(WizardError):
            validate(**{**GOOD, "ctfd_url": "file:///etc/passwd"})
        with self.assertRaises(WizardError):
            validate(**{**GOOD, "max_tokens": 0})
        with self.assertRaises(WizardError):
            validate(**{**GOOD, "provider": "openai-direct"})

    def test_existing_file_not_overwritten_without_force(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "c.json"
            write(validate(**GOOD), out)
            with self.assertRaises(WizardError):
                write(validate(**GOOD), out)
            write(validate(**GOOD), out, force=True)

    def test_init_subcommand_writes_config_without_secret(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            out = Path(d) / "c.json"
            rc = cli.main(["init", "--out", str(out), "--ctfd-url", "http://127.0.0.1:8000"])
            self.assertEqual(rc, 0)
            self.assertIn("ctfd", json.loads(out.read_text()))
            self.assertEqual(cli.main(["init", "--out", str(out), "--ctfd-url", "http://127.0.0.1:8000"]), 2)


class DatasetTest(unittest.TestCase):
    def setUp(self):
        self.items = dataset.build()

    def test_forty_challenges_with_unique_ids_names_and_flags(self):
        self.assertEqual(len(self.items), 40)
        self.assertEqual(sorted(i["id"] for i in self.items)[0], "lab-04")
        self.assertEqual(len({i["name"] for i in self.items}), 40)
        self.assertEqual(len({i["flag"] for i in self.items}), 40)

    def test_build_is_deterministic(self):
        self.assertEqual(dataset.build(), self.items)

    def test_difficulty_spread_and_content_is_text(self):
        counts = {d: sum(1 for i in self.items if i["difficulty"] == d) for d in (1, 2, 3)}
        self.assertEqual(counts, {1: 12, 2: 15, 3: 13})
        for i in self.items:
            self.assertTrue(i["content"].isascii())
            self.assertTrue(re.fullmatch(dataset.FLAG_FORMAT, i["flag"]))
            if i["difficulty"] >= 2:
                self.assertNotIn(i["flag"], i["content"], "encoded data must not contain the flag verbatim")

    def test_written_challenges_load_and_answers_merge(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "answers.json").write_text(json.dumps({"lab-01": "CTF{kept}"}))
            dataset.write(root)
            self.assertEqual(json.loads((root / "answers.json").read_text())["lab-01"], "CTF{kept}")
            meta = ChallengeMeta.load(root / "lab-20" / "challenge.json")
            self.assertEqual(meta.category, "crypto")
            self.assertTrue((root / "lab-20" / meta.files[0]).exists())


class BenchTest(unittest.TestCase):
    def test_execute_skips_done_records_errors_and_continues(self):
        plan = [("claude-stateless", "lab-01", 1), ("claude-stateless", "lab-02", 1),
                ("claude-stateless", "lab-03", 1)]
        calls = []

        def run_one(config, cid, rep):
            calls.append(cid)
            if cid == "lab-02":
                raise RuntimeError("platform unreachable")
            return {"status": "solved", "totals": {"input_tokens": 10}}

        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            out = Path(d)
            bench.execute(plan, run_one, out, done={"claude-stateless|lab-01|1"})
            self.assertEqual(calls, ["lab-02", "lab-03"])  # finished trial skipped
            rows = bench.read_rows(out)
            self.assertEqual([r["status"] for r in rows], ["error", "solved"])
            self.assertIn("platform unreachable", rows[0]["detail"])
            st = bench.status(out)
            self.assertEqual(st["errors"], ["claude-stateless lab-02 r1: RuntimeError: platform unreachable"])

    def test_pilot_budget_stops_between_trials_and_keeps_finished_rows(self):
        plan = [("claude-stateless", f"lab-0{n}", 1) for n in (1, 2, 3)]
        calls = []

        def run_one(config, cid, rep):
            calls.append(cid)
            if len(calls) == 2:
                raise bench.PilotBudgetExhausted("spent")
            return {"status": "solved", "totals": {"input_tokens": 10}}

        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            out = Path(d)
            bench.execute(plan, run_one, out, done=set())
            self.assertEqual(calls, ["lab-01", "lab-02"])  # loop stops, third trial never starts
            rows = bench.read_rows(out)
            self.assertEqual([r["challenge"] for r in rows], ["lab-01"])  # not-run trial is not recorded
            self.assertEqual(rows[0]["status"], "solved")

    def test_trials_csv_has_token_columns_and_models(self):
        rows = [{"config": "claude-stateless", "challenge": "lab-20", "rep": 1, "status": "solved",
                 "difficulty": 2, "category": "crypto", "detail": "", "wall_s": 9.5, "token_limit": 150000,
                 "models": ["claude-x"], "totals": {"input_tokens": 18, "cached_tokens": 900,
                                                     "cache_write_tokens": 100, "output_tokens": 50,
                                                     "reasoning_tokens": 0, "model_calls": 2, "tool_calls": 1,
                                                     "repeated_tool_calls": 0}}]
        with tempfile.TemporaryDirectory() as d:
            path = bench.write_trials_csv(Path(d), rows)
            lines = path.read_text().splitlines()
            self.assertIn("billed", lines[0])
            self.assertIn("1068", lines[1].split(","))  # 18 + 900 + 100 + 50
            self.assertIn("claude-x", lines[1])

    def test_estimate_has_expected_and_hard_cap(self):
        plan = [("claude-stateless", f"lab-{n:02d}", 1) for n in range(1, 44)]
        est = bench.estimate(plan, {"claude-stateless": 6000.0}, max_tokens=150_000)
        self.assertEqual(est["trials"], 43)
        self.assertEqual(est["expected_billed_tokens"]["claude-stateless"], 258_000)
        self.assertEqual(est["hard_cap_billed_tokens"], 43 * 150_000)

    def test_baseline_means_from_summary_csv(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "summary.csv"
            p.write_text("config,trials,billed_tokens_total\nclaude-stateless,3,20000\n")
            self.assertAlmostEqual(bench.baseline_means([p])["claude-stateless"], 20000 / 3)


if __name__ == "__main__":
    unittest.main()
