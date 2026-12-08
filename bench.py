"""Reproducible benchmark over the authorized lab challenges, against the local lab CTFd.

Dry run by default. A live run spends subscription quota through the local Claude Code / Codex CLIs,
so it requires --confirm.

Each trial: reset the lab CTFd (so nothing is pre-solved), run one challenge with one configuration in a
fresh work directory and SQLite database, and record what the CLI reported. All token numbers are
measured from CLI usage fields. The CLI-reported cost is API-equivalent value, not a billed charge.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import os
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ctfsolve.adapter import CTFdAdapter
from ctfsolve.cli_backends import detect
from ctfsolve.config import Config
from ctfsolve.ladder import Rung
from ctfsolve.meta import ChallengeMeta
from ctfsolve.runner import run_challenge

HERE = Path(__file__).resolve().parent
LAB = HERE / "lab"
CONFIGS = {
    "claude-stateless": Rung("r0", "claude-cli", "", "stateless"),
    "claude-resume": Rung("r0", "claude-cli", "", "resume"),
    "codex-stateless": Rung("r0", "codex-cli", "", "stateless"),
    "codex-resume": Rung("r0", "codex-cli", "", "resume"),
}


def load_seed():
    spec = importlib.util.spec_from_file_location("lab_seed", LAB / "ctfd" / "seed.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def lab_challenges() -> list[str]:
    return sorted(p.parent.name for p in LAB.glob("lab-*/challenge.json"))


def token() -> str:
    for line in (LAB / "ctfd" / ".env").read_text().splitlines():
        if line.startswith("CTFD_TOKEN="):
            return line.split("=", 1)[1]
    raise SystemExit("lab CTFd token missing; run lab/ctfd/bootstrap.py")


def summarize(rows: list[dict]) -> list[dict]:
    out = []
    for name in CONFIGS:
        rs = [r for r in rows if r["config"] == name]
        if not rs:
            continue
        n = len(rs)
        solved = sum(1 for r in rs if r["status"] == "solved")
        t = lambda k: sum(r["totals"][k] for r in rs)  # noqa: E731
        billed = t("input_tokens") + t("cached_tokens") + t("cache_write_tokens") + t("output_tokens")
        out.append({
            "config": name, "trials": n, "solved": solved,
            "solve_rate": round(solved / n, 3),
            "billed_tokens_total": billed,
            "billed_tokens_per_solve": round(billed / solved) if solved else "",
            "input_uncached": t("input_tokens"), "cached_read": t("cached_tokens"),
            "cache_write": t("cache_write_tokens"), "output": t("output_tokens"),
            "model_calls": t("model_calls"), "tool_calls": t("tool_calls"),
            "repeated_tool_calls": t("repeated_tool_calls"),
            "backend_tool_calls": t("backend_tool_calls"),
            "mean_wall_s": round(sum(r["wall_s"] for r in rs) / n, 2),
            "cli_reported_api_equiv_usd": round(t("cli_reported_cost_usd"), 4),
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(prog="bench")
    ap.add_argument("--config", type=Path, default=LAB / "config.bench.json")
    ap.add_argument("--configs", default=",".join(CONFIGS), help="comma-separated subset")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--confirm", action="store_true", help="required for a live run")
    args = ap.parse_args()

    names = [c for c in args.configs.split(",") if c]
    unknown = set(names) - set(CONFIGS)
    if unknown:
        raise SystemExit(f"unknown configs: {sorted(unknown)}")
    challenges = lab_challenges()
    plan = [(c, ch, r) for r in range(1, args.reps + 1) for c in names for ch in challenges]
    print(f"plan: {len(plan)} trials = {len(names)} configs x {len(challenges)} challenges x {args.reps} reps")
    if not args.confirm:
        print("dry run. Add --confirm to spend subscription quota on live CLI calls.")
        return 0

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = args.out or (HERE / "data" / "bench" / run_id)
    out.mkdir(parents=True, exist_ok=True)
    (out / "env.json").write_text(json.dumps({"cli": detect(), "plan_size": len(plan)}, indent=2))

    base = Config.load(args.config)
    seed = load_seed()
    adapter = CTFdAdapter("http://127.0.0.1:8000", token(), base.lab_allowed_hosts)
    rows = []
    for config_name, cid, rep in plan:
        seed.reset_lab()
        seed.main()
        meta = ChallengeMeta.load(LAB / cid / "challenge.json")  # reload: seeding assigns new platform ids
        trial = out / f"{config_name}__{cid}__r{rep}"
        cfg = replace(base, work_root=trial / "work", db_path=trial / "state.sqlite",
                      rungs=(CONFIGS[config_name],))
        t0 = time.monotonic()
        report = run_challenge(meta, cfg, adapter)
        row = {"config": config_name, "challenge": cid, "rep": rep,
               "status": report["status"], "wall_s": round(time.monotonic() - t0, 2),
               "escalations": report["escalations"], "budget_stop": report["budget_stop"],
               "totals": report["totals"], "detail": report["detail"]}
        rows.append(row)
        with open(out / "trials.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")
        print(f"{config_name:18} {cid} r{rep}: {row['status']:10} billed={sum(report['totals'][k] for k in ('input_tokens','cached_tokens','cache_write_tokens','output_tokens'))}")

    summary = summarize(rows)
    with open(out / "summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0].keys()))
        w.writeheader()
        w.writerows(summary)
    print(f"wrote {out / 'summary.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
