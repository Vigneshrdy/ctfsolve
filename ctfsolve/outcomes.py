"""Reporting categories for one benchmark trial, derived from the trial record.

classify() reads only fields that trial records already carry:
  status       solved | budget | gave_up | no_action | exhausted | error   (runner.run_challenge, bench.execute)
  budget_stop  max_wall | max_turns | max_tokens | max_usd | None           (budget.Meter.stop_reason)
  detail       free text. For status "error" it is the message of the raised exception or ProviderError,
               prefixed by the exception name when bench.execute recorded it.

Gaps, handled conservatively:
  - There is no structured error type in trial records. Platform, timeout and environment errors are told
    apart by the message text (AdapterError:, HTTP <code>, rate limit, network error, CLI call timed out).
    Any other "error" is ENVIRONMENT_ERROR, so an unrecognised failure never inflates INCORRECT.
  - Trial records do not count submissions, so "wrong flags then gave up" and "never submitted" both
    map to INCORRECT. Whether the platform said "incorrect" or "already_solved" is not recorded.
  - budget_stop "max_usd" is a dollar cap, not a token cap; it maps to BUDGET_CUTOFF with max_tokens.
  - The requested wording of INCORRECT ("submitted wrong flags until budget/turn limit") conflicts with the
    TIMEOUT definition (turn-cap timeouts). Resolved here: a turn cap is TIMEOUT, a token cap is
    BUDGET_CUTOFF, and wrong-flag or stalled runs that end without a cap are INCORRECT.
  - run_challenge does not check whether a challenge instance is up. An unavailable instance reaches
    classify() as an exception recorded by bench.execute (InstanceError or docker failure), which maps to
    ENVIRONMENT_ERROR.
"""

from __future__ import annotations

from enum import Enum


class Outcome(str, Enum):
    SOLVED = "SOLVED"
    INCORRECT = "INCORRECT"
    PLATFORM_ERROR = "PLATFORM_ERROR"
    ENVIRONMENT_ERROR = "ENVIRONMENT_ERROR"
    BUDGET_CUTOFF = "BUDGET_CUTOFF"
    TIMEOUT = "TIMEOUT"


PLATFORM_MARKS = ("AdapterError:", "HTTP ", "rate limit", "network error", "call failed",
                  "not valid JSON", "not JSON", "produced no action")
CLI_TIMEOUT_MARK = "CLI call timed out"
TIMEOUT_REASONS = ("max_wall", "max_turns")
INCORRECT_STATUSES = ("gave_up", "no_action", "exhausted")


def classify(trial: dict) -> Outcome:
    status = trial.get("status")
    detail = str(trial.get("detail") or "")
    if status == "solved":
        return Outcome.SOLVED
    if status == "budget":
        return Outcome.TIMEOUT if trial.get("budget_stop") in TIMEOUT_REASONS else Outcome.BUDGET_CUTOFF
    if status in INCORRECT_STATUSES:
        return Outcome.INCORRECT
    if status == "error":
        if any(m in detail for m in PLATFORM_MARKS):
            return Outcome.PLATFORM_ERROR
        if CLI_TIMEOUT_MARK in detail:
            return Outcome.TIMEOUT
        return Outcome.ENVIRONMENT_ERROR
    return Outcome.ENVIRONMENT_ERROR  # unrecognised status: not attributed to the model
