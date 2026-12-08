"""Offline benchmark outcome tests: run_challenge with a fake adapter, scripted agent turns, and a fake sandbox.

Each trial goes through runner.run_challenge and bench.execute (the real recording path), so the row
written to trials.jsonl carries the `outcome` field. No model, no docker, no network.

Seams used:
  - ctfsolve.runner.DockerSandbox is replaced by a fake that returns canned output (instance/sandbox tests
    instead patch subprocess.run inside ctfsolve.sandbox, so the real DockerSandbox.start() code runs).
  - provider_for= on run_challenge receives a ScriptedProvider (the agent's responses).
  - FakeAdapter, or a subclass that raises AdapterError, stands in for CTFd.

Gap: "unavailable instance" is exercised as a failing sandbox start (docker run exits non-zero). The
ctfsolve.instances module (InstanceError) is not on the run_challenge path, so it is covered only by
ClassifyMappingTest.
"""

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bench
from ctfsolve.adapter import AdapterError, FakeAdapter
from ctfsolve.budget import Limits
from ctfsolve.config import Config, SandboxCfg
from ctfsolve.ladder import Rung
from ctfsolve.meta import ChallengeMeta
from ctfsolve.models import ScriptedProvider, ToolCall, Turn, Usage
from ctfsolve.outcomes import Outcome, classify
from ctfsolve.runner import run_challenge
from ctfsolve.sandbox import DockerSandbox, ExecResult

RIGHT = "CTF{right}"
WRONG = "CTF{wrong}"


class FakeSandbox:
    """Stands in for DockerSandbox. Returns canned output, runs nothing."""

    def __init__(self, workspace, **kwargs):
        self.workspace = workspace

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exec(self, cmd, timeout_s=60):
        return ExecResult(0, b"ok\n", False, False)


def submit(flag, tid="s1"):
    return Turn("", (ToolCall(tid, "submit_flag", {"flag": flag}),), Usage(input=1, output=1), "m")


def bash(tid="b1", usage=Usage(input=1, output=1)):
    return Turn("", (ToolCall(tid, "bash", {"cmd": "ls"}),), usage, "m")


def give_up(reason="no flag found"):
    return Turn(f"GIVE_UP: {reason}", (), Usage(input=1, output=1), "m")


class TrialTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "chal").mkdir()
        self.out = self.root / "out"
        self.out.mkdir()
        self.adapter = FakeAdapter({"c1": RIGHT})
        self.cfg = self.config()
        patcher = mock.patch("ctfsolve.runner.DockerSandbox", FakeSandbox)
        patcher.start()
        self.addCleanup(patcher.stop)

    def config(self, limits=Limits()):
        return Config(work_root=self.root / "work", blob_root=self.root / "blobs",
                      db_path=self.root / "state.sqlite", skills_root=None, sandbox=SandboxCfg(),
                      rungs=(Rung("r0", "scripted", "m"),), limits=limits, prices={},
                      lab_allowed_hosts=("127.0.0.1",))

    def trial(self, turns, adapter=None, cfg=None, files=()):
        """One bench trial, recorded by bench.execute exactly as bench.py does. Returns the new row."""
        meta = ChallengeMeta(id="c1", name="t", category="misc", description="d", files=tuple(files),
                             dir=self.root / "chal")
        provider = ScriptedProvider(turns)
        cfg = cfg or self.cfg

        def run_one(config_name, cid, rep):
            report = run_challenge(meta, cfg, adapter or self.adapter, provider_for=lambda rung: provider)
            return {"status": report["status"], "detail": report["detail"],
                    "budget_stop": report["budget_stop"], "totals": report["totals"]}

        before = len(bench.read_rows(self.out))
        with contextlib.redirect_stdout(io.StringIO()):
            bench.execute([("claude-stateless", "c1", 1)], run_one, self.out, done=set())
        rows = bench.read_rows(self.out)
        self.assertEqual(len(rows), before + 1)
        return rows[-1]

    def flag_lines(self):
        path = self.cfg.work_root / "c1" / "flags.jsonl"
        return path.read_text().splitlines() if path.exists() else []


class SolveOutcomeTest(TrialTest):
    def test_correct_submission_is_solved(self):
        row = self.trial([submit(RIGHT)])
        self.assertEqual(row["status"], "solved")
        self.assertEqual(row["outcome"], Outcome.SOLVED.value)
        self.assertEqual(self.adapter.solved, {"c1"})
        self.assertEqual(len(self.flag_lines()), 1)

    def test_incorrect_submission_is_an_incorrect_attempt_not_solved(self):
        row = self.trial([submit(WRONG), give_up()])
        self.assertEqual(row["status"], "gave_up")
        self.assertEqual(row["outcome"], Outcome.INCORRECT.value)
        self.assertEqual(self.adapter.submissions, [("c1", WRONG)])  # the wrong flag reached the platform
        self.assertEqual(self.adapter.solved, set())
        self.assertEqual(self.flag_lines(), [])

    def test_duplicate_correct_submission_is_not_double_counted(self):
        first = self.trial([submit(RIGHT)])
        second = self.trial([submit(RIGHT)])  # same flag again: answered from the store, not re-sent
        self.assertEqual([first["outcome"], second["outcome"]], [Outcome.SOLVED.value] * 2)
        self.assertEqual(self.adapter.submissions, [("c1", RIGHT)])  # one platform submission
        self.assertEqual(len(self.flag_lines()), 1)  # one flag record for the challenge


class EnvironmentOutcomeTest(TrialTest):
    def test_unavailable_instance_is_environment_error(self):
        # DockerSandbox.start() runs `docker run ... --check`; a non-zero exit means the instance is not up.
        # Real DockerSandbox.start() runs; only the `docker run` subprocess call is mocked, and it fails.
        docker_fails = subprocess.CalledProcessError(125, ["docker", "run"], stderr=b"no such image")
        with mock.patch("ctfsolve.runner.DockerSandbox", DockerSandbox), \
                mock.patch("ctfsolve.sandbox.subprocess.run", side_effect=docker_fails):
            row = self.trial([submit(RIGHT)])
        self.assertEqual(row["status"], "error")
        self.assertIn("CalledProcessError", row["detail"])
        self.assertEqual(row["outcome"], Outcome.ENVIRONMENT_ERROR.value)
        self.assertEqual(self.adapter.submissions, [])

    def test_missing_attachment_is_environment_error(self):
        row = self.trial([submit(RIGHT)], files=("files/data.txt",))  # declared, never staged on disk
        self.assertEqual(row["status"], "error")
        self.assertIn("FileNotFoundError", row["detail"])
        self.assertEqual(row["outcome"], Outcome.ENVIRONMENT_ERROR.value)
        self.assertEqual(self.adapter.submissions, [])


class TimeoutAndBudgetOutcomeTest(TrialTest):
    def test_wall_clock_timeout_is_timeout(self):
        row = self.trial([bash()], cfg=self.config(Limits(max_wall_s=0.0)))
        self.assertEqual((row["status"], row["budget_stop"]), ("budget", "max_wall"))
        self.assertEqual(row["outcome"], Outcome.TIMEOUT.value)

    def test_turn_cap_is_timeout(self):
        row = self.trial([bash(), bash("b2")], cfg=self.config(Limits(max_turns=1)))
        self.assertEqual((row["status"], row["budget_stop"]), ("budget", "max_turns"))
        self.assertEqual(row["outcome"], Outcome.TIMEOUT.value)

    def test_token_budget_exhaustion_is_budget_cutoff(self):
        row = self.trial([bash(usage=Usage(input=20, output=0))], cfg=self.config(Limits(max_tokens=10)))
        self.assertEqual((row["status"], row["budget_stop"]), ("budget", "max_tokens"))
        self.assertEqual(row["outcome"], Outcome.BUDGET_CUTOFF.value)


class PlatformOutcomeTest(TrialTest):
    def test_platform_http_429_is_platform_error(self):
        class RateLimited(FakeAdapter):
            def submit(self, challenge_id, flag):
                raise AdapterError("POST /api/v1/challenges/attempt failed: HTTP Error 429: Too Many Requests")

        row = self.trial([submit(RIGHT)], adapter=RateLimited({"c1": RIGHT}))
        self.assertEqual(row["status"], "error")
        self.assertIn("429", row["detail"])
        self.assertEqual(row["outcome"], Outcome.PLATFORM_ERROR.value)

    def test_other_adapter_error_is_platform_error(self):
        class Unreachable(FakeAdapter):
            def submit(self, challenge_id, flag):
                raise AdapterError("POST /api/v1/challenges/attempt failed: [Errno 111] Connection refused")

        row = self.trial([submit(RIGHT)], adapter=Unreachable({"c1": RIGHT}))
        self.assertEqual(row["outcome"], Outcome.PLATFORM_ERROR.value)


class SummaryCountsTest(unittest.TestCase):
    def test_summary_has_per_outcome_counts(self):
        rows = [{"config": "claude-stateless", "status": "solved", "totals": {}},
                {"config": "claude-stateless", "status": "budget", "budget_stop": "max_turns", "totals": {}},
                {"config": "claude-stateless", "status": "error", "detail": "AdapterError: 429 HTTP ", "totals": {}}]
        (summary,) = bench.summarize(rows)
        self.assertEqual((summary["outcome_solved"], summary["outcome_timeout"], summary["outcome_platform_error"]),
                         (1, 1, 1))
        self.assertEqual(summary["outcome_incorrect"], 0)


class ClassifyMappingTest(unittest.TestCase):
    """Pure mapping on representative trial dicts. Covers the cases above that have no run_challenge seam:
    model CLI timeouts, the dollar cap, and the Python-level exception names bench.execute records."""

    def test_cli_call_timeout_is_timeout(self):
        self.assertIs(classify({"status": "error", "detail": "CLI call timed out after 300s"}), Outcome.TIMEOUT)

    def test_dollar_cap_is_budget_cutoff(self):
        self.assertIs(classify({"status": "budget", "budget_stop": "max_usd"}), Outcome.BUDGET_CUTOFF)

    def test_stalled_or_give_up_is_incorrect(self):
        self.assertIs(classify({"status": "exhausted", "detail": "stalled on the last rung"}), Outcome.INCORRECT)
        self.assertIs(classify({"status": "no_action", "detail": ""}), Outcome.INCORRECT)

    def test_model_api_http_failure_is_platform_error(self):
        self.assertIs(classify({"status": "error", "detail": "HTTP 429: b'rate limited'"}), Outcome.PLATFORM_ERROR)

    def test_docker_timeout_is_environment_not_timeout(self):
        detail = "TimeoutExpired: Command ['docker', 'run'] timed out after 180 seconds"
        self.assertIs(classify({"status": "error", "detail": detail}), Outcome.ENVIRONMENT_ERROR)

    def test_unrecognised_error_is_not_attributed_to_model(self):
        self.assertIs(classify({"status": "error", "detail": "RuntimeError: something new"}),
                      Outcome.ENVIRONMENT_ERROR)


if __name__ == "__main__":
    unittest.main()
