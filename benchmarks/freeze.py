"""Freeze and verify the lab43 benchmark manifest.

  python3 -m benchmarks.freeze --write    # regenerate benchmarks/lab43.manifest.json (sets frozen_at to today)
  python3 -m benchmarks.freeze --check    # recompute digests and compare; exit 1 on drift

The manifest holds digests only: no answers and no flag values. answers.json is hashed as a file and
its entry count is recorded; its contents are never stored.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = Path("benchmarks") / "lab43.manifest.json"
CONFIGS = ("lab/config.bench.json", "lab/config.bench.nocompact.json")
HARNESS_EXTRA = ("bench.py", "sandbox/Dockerfile", "sandbox/packages.lock.txt", "lab/config.bench.json")


def sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def harness_paths(root: Path) -> list[str]:
    """Every ctfsolve module, plus the bench entry point, sandbox image inputs and bench config."""
    pkg = sorted(p.relative_to(root).as_posix() for p in (root / "ctfsolve").glob("*.py"))
    return sorted(set(pkg) | set(HARNESS_EXTRA))


def challenge_dirs(root: Path) -> list[Path]:
    return sorted(p.parent for p in (root / "lab").glob("lab-*/challenge.json"))


def build(root: Path, frozen_at: str) -> dict:
    challenges = []
    for d in challenge_dirs(root):
        raw = json.loads((d / "challenge.json").read_text())
        files = sorted(p for p in d.rglob("*") if p.is_file() and p.name != "challenge.json"
                       and "__pycache__" not in p.parts)
        challenges.append({
            "id": raw["id"],
            "title": raw["name"],
            "category": raw["category"],
            "points": raw["points"],
            "challenge_json_sha256": sha_file(d / "challenge.json"),
            "files": [{"name": str(p.relative_to(d)), "sha256": sha_file(p)} for p in files],
        })
    answers = root / "lab" / "answers.json"
    return {
        "schema": 1,
        "name": "lab43",
        "version": "1.0.0",
        "frozen_at": frozen_at,
        "challenges": challenges,
        "answers_file_sha256": sha_file(answers),
        "answer_count": len(json.loads(answers.read_text())),
        "config_sha256": {c: sha_file(root / c) for c in CONFIGS},
        "harness": {rel: sha_file(root / rel) for rel in harness_paths(root)},
    }


def check(root: Path = ROOT) -> list[str]:
    """Return drift messages; an empty list means the tree matches the stored manifest."""
    stored = json.loads((root / MANIFEST).read_text())
    fresh = build(root, stored["frozen_at"])
    problems = []
    for key in sorted(set(stored) | set(fresh)):
        if key == "challenges":
            old = {c["id"]: c for c in stored.get(key, [])}
            new = {c["id"]: c for c in fresh[key]}
            for cid in sorted(set(old) | set(new)):
                if cid not in old or cid not in new:
                    problems.append(f"challenges: {cid} {'added' if cid not in old else 'removed'}")
                elif old[cid] != new[cid]:
                    problems.append(f"challenges: {cid} differs")
        elif stored.get(key) != fresh.get(key):
            problems.append(f"{key} differs")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="benchmarks.freeze")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    if args.write:
        manifest = build(ROOT, date.today().isoformat())
        (ROOT / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        print(f"wrote {ROOT / MANIFEST}: {len(manifest['challenges'])} challenges")
        return 0
    problems = check(ROOT)
    for p in problems:
        print(f"drift: {p}", file=sys.stderr)
    print("manifest matches tree" if not problems else f"{len(problems)} drift item(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
