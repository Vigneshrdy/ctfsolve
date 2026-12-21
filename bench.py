"""Reproducible benchmark over the authorized lab challenges on the local lab CTFd.

  python3 bench.py --estimate                        # plan and resource estimate, no calls
  python3 bench.py --configs claude-stateless --confirm
  python3 bench.py --resume data/bench/<run> --confirm   # continue, skipping finished trials
  python3 bench.py --status data/bench/<run>         # progress and results so far

Live runs spend subscription quota through the local CLIs, so they require --confirm.
Each trial resets the lab CTFd, uses its own work dir and SQLite DB, and is appended to trials.jsonl as it
finishes. A failing trial is recorded as status "error" and the run continues.

Token numbers are measured from CLI usage fields. CLI cost is API-equivalent value, not a subscription charge.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
from collections import Counter
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ctfsolve.adapter import CTFdAdapter
from ctfsolve.audit import redact
from ctfsolve.cli_backends import detect
from ctfsolve.config import Config
from ctfsolve.ctfd_participant import participant_token
from ctfsolve.ladder import Rung
from ctfsolve.meta import ChallengeMeta
from ctfsolve.outcomes import Outcome, classify
from ctfsolve.platform_ids import read_map
from ctfsolve import runmeta
from ctfsolve.runner import run_challenge

HERE = Path(__file__).resolve().parent
LAB = HERE / "lab"
CONFIGS = {
    "claude-stateless": Rung("r0", "claude-cli", "", "stateless"),
    "claude-resume": Rung("r0", "claude-cli", "", "resume"),
    "codex-stateless": Rung("r0", "codex-cli", "", "stateless"),
    "codex-resume": Rung("r0", "codex-cli", "", "resume"),
}
BILLED = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")
SUMMARY_FIELDS = [
    "config", "trials", "solved", "errors", "solve_rate", "billed_tokens_total", "billed_tokens_per_solve",
    "input_uncached", "cached_read", "cache_write", "output", "reasoning", "model_calls", "tool_calls",
    "repeated_tool_calls", "backend_tool_calls", "mean_wall_s", "cli_reported_api_equiv_usd",
] + [f"outcome_{o.value.lower()}" for o in Outcome]


def lab_challenges(only: list[str] | None = None) -> list[str]:
    ids = sorted(p.parent.name for p in LAB.glob("lab-*/challenge.json"))
    return [c for c in ids if not only or c in only]


def token() -> str:
    """Lab-admin token. Used only for challenge seeding and reset, never for submissions."""
    for line in (LAB / "ctfd" / ".env").read_text().splitlines():
        if line.startswith("CTFD_TOKEN="):
            return line.split("=", 1)[1]
    raise SystemExit("lab CTFd token missing; run lab/ctfd/bootstrap.py")


BENCH_ACCOUNT = "ctfsolve-benchmark"
BENCH_STORE = HERE / "runtime" / "ctf" / "benchmark_account.json"  # git-ignored, mode 0600


def submission_token(admin: str, store: Path = BENCH_STORE) -> str:
    """Player token for benchmark submissions, so solves are not recorded on the admin account.

    Created once with the admin token (first use), then read from `store`. The lab reset deletes
    challenges only, not users, so this account survives every trial reset.
    """
    return participant_token("http://127.0.0.1:8000", admin, store, name=BENCH_ACCOUNT)


def load_seed():
    spec = importlib.util.spec_from_file_location("lab_seed", LAB / "ctfd" / "seed.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PilotBudgetExhausted(Exception):
    """Raised before a trial starts when the pilot-wide token budget is spent. Not recorded as a trial."""


def overshoot(totals: dict, limit: int) -> int:
    """Billed tokens past the trial cap. The meter checks after each turn, so this is the final call's excess."""
    return max(0, sum(totals.get(k, 0) for k in BILLED) - limit)


def pilot_limit(base_max: int, budget_total: int | None, spent: int, trials_left: int = 1) -> int:
    """Per-trial token cap: the configured cap, or a fair share of the pilot-wide remainder.

    The share is remaining / trials_left, so an early trial cannot take the whole pool and unused
    tokens roll forward to later trials. A trial can still overshoot by its final call (see overshoot).
    """
    if budget_total is None:
        return base_max
    remaining = budget_total - spent
    if remaining <= 0:
        raise PilotBudgetExhausted(f"pilot budget {budget_total} spent ({spent}); completed trials kept")
    return max(1, min(base_max, remaining // max(1, trials_left)))


TRIAL_FIELDS = [
    "config", "challenge", "rep", "difficulty", "category", "status", "outcome", "detail", "wall_s", "model_calls",
    "tool_calls", "repeated_tool_calls", "input_uncached", "cached_read", "cache_write", "output",
    "reasoning", "billed", "token_limit", "overshoot", "models",
]


def write_trials_csv(out: Path, rows: list[dict]) -> Path:
    path = out / "trials.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRIAL_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            t = r.get("totals", {})
            w.writerow({**r, "input_uncached": t.get("input_tokens", 0), "cached_read": t.get("cached_tokens", 0),
                        "cache_write": t.get("cache_write_tokens", 0), "output": t.get("output_tokens", 0),
                        "reasoning": t.get("reasoning_tokens", 0), "model_calls": t.get("model_calls", 0),
                        "tool_calls": t.get("tool_calls", 0), "repeated_tool_calls": t.get("repeated_tool_calls", 0),
                        "billed": sum(t.get(k, 0) for k in BILLED), "models": ";".join(r.get("models", []))})
    return path


def trial_key(row: dict) -> str:
    return f"{row['config']}|{row['challenge']}|{row['rep']}"


def read_rows(out: Path) -> list[dict]:
    path = out / "trials.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def models_used(db: Path) -> list[str]:
    """Model IDs the CLI actually reported for this trial. Codex does not expose a model name."""
    if not db.exists():
        return []
    con = sqlite3.connect(db)
    try:
        return [r[0] for r in con.execute("SELECT DISTINCT model FROM model_call ORDER BY model")]
    finally:
        con.close()


def execute(plan: list[tuple[str, str, int]], run_one: Callable[[str, str, int], dict],
            out: Path, done: set[str]) -> list[dict]:
    """Run each trial not in `done`. Every outcome, including a failure, is appended to trials.jsonl."""
    rows = []
    for config_name, cid, rep in plan:
        row = {"config": config_name, "challenge": cid, "rep": rep}
        if trial_key(row) in done:
            continue
        t0 = time.monotonic()
        try:
            row.update(run_one(config_name, cid, rep))
        except PilotBudgetExhausted as e:
            print(f"stop: {e}")
            break
        except Exception as e:  # recorded, not fatal: one broken trial must not stop the matrix
            row.update({"status": "error", "detail": redact(f"{type(e).__name__}: {str(e)[:300]}"), "totals": {}})
        row.setdefault("wall_s", round(time.monotonic() - t0, 2))
        row["outcome"] = classify(row).value
        rows.append(row)
        with open(out / "trials.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")
        billed = sum(row.get("totals", {}).get(k, 0) for k in BILLED)
        print(f"{config_name:18} {cid} r{rep}: {row['status']:10} billed={billed}")
    return rows


def summarize(rows: list[dict]) -> list[dict]:
    out = []
    for name in CONFIGS:
        rs = [r for r in rows if r["config"] == name]
        if not rs:
            continue
        n = len(rs)
        solved = sum(1 for r in rs if r["status"] == "solved")
        errors = sum(1 for r in rs if r["status"] == "error")

        def t(k: str) -> int:
            return sum(r.get("totals", {}).get(k, 0) for r in rs)

        billed = sum(t(k) for k in BILLED)
        by_outcome = Counter(classify(r).value for r in rs)
        out.append({
            **{f"outcome_{o.value.lower()}": by_outcome[o.value] for o in Outcome},
            "config": name, "trials": n, "solved": solved, "errors": errors,
            "solve_rate": round(solved / n, 3),
            "billed_tokens_total": billed,
            "billed_tokens_per_solve": round(billed / solved) if solved else "",
            "input_uncached": t("input_tokens"), "cached_read": t("cached_tokens"),
            "cache_write": t("cache_write_tokens"), "output": t("output_tokens"),
            "reasoning": t("reasoning_tokens"), "model_calls": t("model_calls"), "tool_calls": t("tool_calls"),
            "repeated_tool_calls": t("repeated_tool_calls"), "backend_tool_calls": t("backend_tool_calls"),
            "mean_wall_s": round(sum(r.get("wall_s", 0) for r in rs) / n, 2),
            "cli_reported_api_equiv_usd": round(t("cli_reported_cost_usd"), 4),
        })
    return out


def write_summary(out: Path, rows: list[dict]) -> Path:
    path = out / "summary.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        w.writeheader()
        w.writerows(summarize(rows))
    return path


def baseline_means(paths: list[Path]) -> dict[str, float]:
    """Mean billed tokens per trial, per config, from earlier measured summary.csv files."""
    sums: dict[str, list[float]] = {}
    for p in paths:
        with open(p) as f:
            for r in csv.DictReader(f):
                if int(r["trials"]):
                    sums.setdefault(r["config"], []).append(int(r["billed_tokens_total"]) / int(r["trials"]))
    return {k: sum(v) / len(v) for k, v in sums.items()}


def estimate(plan: list[tuple[str, str, int]], means: dict[str, float], max_tokens: int,
             budget_total: int | None = None) -> dict:
    per_config: dict[str, int] = {}
    for config_name, _, _ in plan:
        per_config[config_name] = per_config.get(config_name, 0) + 1
    cap = len(plan) * max_tokens
    note = "trials x max_tokens; the budget meter stops each trial at this value"
    if budget_total is not None:
        cap = min(cap, budget_total)
        note = f"pilot-wide budget {budget_total}; each trial is capped at what remains"
    return {
        "trials": len(plan),
        "per_config_trials": per_config,
        "expected_billed_tokens": {c: round(n * means[c]) if c in means else None
                                   for c, n in per_config.items()},
        "expected_note": "trials x mean of earlier measured trials (easy set only); harder challenges likely cost more",
        "hard_cap_billed_tokens": cap,
        "hard_cap_note": note,
    }


def status(out: Path) -> dict:
    rows = read_rows(out)
    plan_file = out / "plan.json"
    planned = json.loads(plan_file.read_text())["trials"] if plan_file.exists() else None
    return {
        "dir": str(out), "done": len(rows), "planned": planned,
        "solved": sum(1 for r in rows if r["status"] == "solved"),
        "by_status": {s: sum(1 for r in rows if r["status"] == s) for s in sorted({r["status"] for r in rows})},
        "errors": [f"{r['config']} {r['challenge']} r{r['rep']}: {r['detail']}"
                   for r in rows if r["status"] == "error"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(prog="bench")
    ap.add_argument("--config", type=Path, default=LAB / "config.bench.json")
    ap.add_argument("--configs", default="claude-stateless", help="comma-separated: " + ",".join(CONFIGS))
    ap.add_argument("--challenges", default="", help="comma-separated lab ids (default: all lab-*)")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--resume", type=Path, default=None, help="continue a run directory")
    ap.add_argument("--status", type=Path, default=None, help="show progress of a run directory")
    ap.add_argument("--estimate", action="store_true", help="print plan and estimate; no calls")
    ap.add_argument("--baseline", type=Path, action="append", default=None,
                    help="measured summary.csv to base the estimate on (repeatable)")
    ap.add_argument("--budget-total", type=int, default=None,
                    help="pilot-wide billed-token cap; each trial is capped at what remains; stop when spent")
    ap.add_argument("--confirm", action="store_true", help="required for a live run")
    args = ap.parse_args()

    if args.status:
        print(json.dumps(status(args.status), indent=2))
        return 0

    names = [c for c in args.configs.split(",") if c]
    unknown = set(names) - set(CONFIGS)
    if unknown:
        raise SystemExit(f"unknown configs: {sorted(unknown)}")
    only = [c for c in args.challenges.split(",") if c] or None
    plan = [(c, ch, r) for r in range(1, args.reps + 1) for c in names for ch in lab_challenges(only)]
    base = Config.load(args.config)

    if args.estimate or not args.confirm:
        baselines = args.baseline or sorted(HERE.glob("data/bench/*/summary.csv"))
        print(json.dumps(estimate(plan, baseline_means(baselines), base.limits.max_tokens, args.budget_total),
                         indent=2))
        print("dry run. Add --confirm to spend subscription quota on live CLI calls.")
        return 0

    if args.resume:
        out = args.resume
        done = {trial_key(r) for r in read_rows(out)}
    else:
        out = args.out or (HERE / "data" / "bench" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        out.mkdir(parents=True, exist_ok=True)
        done = set()
        (out / "plan.json").write_text(json.dumps({
            "configs": names, "challenges": lab_challenges(only), "reps": args.reps,
            "trials": len(plan), "config_file": str(args.config)}, indent=2))
        runmeta.write_start(out, out.name, len(plan))
    cli = detect()
    (out / "env.json").write_text(json.dumps({"cli": cli, "plan_size": len(plan)}, indent=2))

    seed = load_seed()
    adapter = CTFdAdapter("http://127.0.0.1:8000", submission_token(token()), base.lab_allowed_hosts)

    def run_one(config_name: str, cid: str, rep: int) -> dict:
        spent = sum(r.get("totals", {}).get(k, 0) for r in read_rows(out) for k in BILLED)
        left = max(1, len(plan) - len(read_rows(out)))  # trials not yet recorded, this one included
        limit = pilot_limit(base.limits.max_tokens, args.budget_total, spent, left)
        seed.reset_lab()
        seed.main()
        meta = ChallengeMeta.load(LAB / cid / "challenge.json",  # ids are re-read after each seed
                                  platform_ids=read_map(LAB / "runtime" / "platform_ids.json"))
        raw = json.loads((LAB / cid / "challenge.json").read_text())
        trial = out / f"{config_name}__{cid}__r{rep}"
        cfg = replace(base, work_root=trial / "work", db_path=trial / "state.sqlite",
                      rungs=(CONFIGS[config_name],), limits=replace(base.limits, max_tokens=limit))
        t0 = time.monotonic()
        report = run_challenge(meta, cfg, adapter)
        return {"status": report["status"], "wall_s": round(time.monotonic() - t0, 2),
                "difficulty": raw.get("difficulty", 1), "category": meta.category,
                "escalations": report["escalations"], "budget_stop": report["budget_stop"],
                "totals": report["totals"], "detail": report["detail"], "token_limit": limit,
                "overshoot": overshoot(report["totals"], limit),
                "models": models_used(trial / "state.sqlite"),
                "cli_versions": {k: cli.get(k, {}).get("version") for k in ("claude", "codex")}}

    complete = False
    try:
        execute(plan, run_one, out, done)
        complete = len(read_rows(out)) == len(plan)
    finally:  # summaries are written even if the run is interrupted; trials.jsonl is already durable
        rows = read_rows(out)
        print(f"wrote {write_summary(out, rows)} and {write_trials_csv(out, rows)}")
        runmeta.finish(out, complete)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
