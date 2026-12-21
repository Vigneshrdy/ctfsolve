"""Explicit run metadata (run.json) and the benchmark cleanup classifier.

Cleanup decides from the recorded status, never from file timestamps. Runs without run.json are unknown and kept.

  python3 -m ctfsolve.runmeta classify --root data/bench --older-than-days 30
  python3 -m ctfsolve.runmeta classify --root data/bench --older-than-days 30 --apply   # deletes delete-candidates
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = 1
FILE = "run.json"
STATUSES = ("active", "completed", "interrupted", "unknown")
NO_META = "no run metadata (pre-metadata run)"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write(run_dir: Path, rec: dict) -> None:
    (run_dir / FILE).write_text(json.dumps(rec, indent=2) + "\n")


def _planned_from_plan(run_dir: Path) -> int | None:
    plan = run_dir / "plan.json"
    if not plan.exists():
        return None
    try:
        return json.loads(plan.read_text()).get("trials")
    except (OSError, ValueError, AttributeError):
        return None


def write_start(run_dir: Path, name: str, planned: int | None) -> None:
    _write(run_dir, {"schema": SCHEMA, "name": name, "status": "active", "started_at": _now(),
                     "finished_at": None, "planned_trials": planned, "recorded_trials": 0, "config": name})


def finish(run_dir: Path, complete: bool) -> None:
    """Mark the run completed or interrupted. The caller decides `complete` (all planned trials recorded)."""
    rec = read(run_dir)
    if rec.get("reason"):  # missing or unreadable: start a fresh record rather than keep a broken one
        rec = {"schema": SCHEMA, "name": run_dir.name, "started_at": None, "planned_trials": _planned_from_plan(run_dir),
               "config": run_dir.name}
    rec["status"] = "completed" if complete else "interrupted"
    rec["finished_at"] = _now()
    rec["recorded_trials"] = _recorded(run_dir)
    _write(run_dir, {k: v for k, v in rec.items() if k not in ("reason", "dir")})


def _recorded(run_dir: Path) -> int:
    path = run_dir / "trials.jsonl"
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text().splitlines() if line.strip())


def read(run_dir: Path) -> dict:
    base = {"name": run_dir.name, "dir": str(run_dir), "status": "unknown", "started_at": None,
            "finished_at": None, "planned_trials": None, "recorded_trials": None, "config": None}
    path = run_dir / FILE
    if not path.exists():
        return {**base, "reason": NO_META}
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return {**base, "reason": f"unreadable run metadata: {e}"}
    if not isinstance(rec, dict) or rec.get("status") not in STATUSES:
        return {**base, "reason": "invalid run metadata: status missing or not recognised"}
    return {**base, **rec, "reason": None}


def newest_completed(run_dirs: list[Path]) -> Path | None:
    done = [(read(d), d) for d in run_dirs]
    done = [(r, d) for r, d in done if r["status"] == "completed"]
    if not done:
        return None
    return max(done, key=lambda rd: (rd[0].get("finished_at") or "", rd[0].get("started_at") or ""))[1]


def _older_than(finished_at: str | None, days: int) -> bool | None:
    """True/False for a parseable timestamp, None when finished_at is missing or malformed."""
    try:
        when = datetime.fromisoformat(finished_at)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when <= datetime.now(timezone.utc) - timedelta(days=days)


def classify(root: Path, older_than_days: int) -> list[dict]:
    """Read-only: one decision per run directory under `root`. Never deletes anything."""
    if not root.is_dir():
        return []
    dirs = sorted(p for p in root.iterdir() if p.is_dir())
    newest = newest_completed(dirs)
    out = []
    for d in dirs:
        rec = read(d)
        row = {"name": d.name, "dir": str(d), "status": rec["status"], "finished_at": rec.get("finished_at"),
               "reason": rec.get("reason")}
        if rec["status"] == "unknown":
            row["decision"] = "keep-unknown"
        elif rec["status"] == "active":
            row["decision"] = "keep-active"
        elif rec["status"] == "interrupted":
            row["decision"] = "keep-incomplete"
        elif d == newest:
            row["decision"] = "keep-newest-completed"
        else:
            old = _older_than(rec.get("finished_at"), older_than_days)
            if old is None:
                row["decision"] = "keep-unknown"
                row["reason"] = "completed run without a valid finished_at"
            else:
                row["decision"] = "delete-candidate" if old else "keep-recent"
        out.append(row)
    return out


def apply_deletions(rows: list[dict]) -> list[str]:
    """Remove the directories classified as delete-candidate and nothing else."""
    removed = []
    for r in rows:
        if r["decision"] == "delete-candidate":
            shutil.rmtree(r["dir"])
            removed.append(r["dir"])
    return removed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ctfsolve.runmeta")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("classify", help="print per-run cleanup decisions as JSON")
    c.add_argument("--root", type=Path, required=True)
    c.add_argument("--older-than-days", type=int, required=True)
    c.add_argument("--apply", action="store_true", help="delete the delete-candidate runs")
    args = ap.parse_args(argv)
    rows = classify(args.root, args.older_than_days)
    removed = apply_deletions(rows) if args.apply else []
    print(json.dumps({"root": str(args.root), "older_than_days": args.older_than_days, "runs": rows,
                      "removed": removed}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
