"""CLI: python -m ctfsolve run <challenge_dir> --config <config.json> --ctfd-url URL [--token-env VAR]"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .adapter import CTFdAdapter
from .config import Config
from .meta import ChallengeMeta
from .runner import run_challenge


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ctfsolve")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="solve one challenge on an authorized lab CTFd")
    run.add_argument("challenge", type=Path, help="directory containing challenge.json")
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--ctfd-url", required=True, help="lab CTFd URL; host must be in lab_allowed_hosts")
    run.add_argument("--token-env", default="CTFD_TOKEN", help="env var holding the CTFd API token")
    args = ap.parse_args(argv)

    cfg = Config.load(args.config)
    meta = ChallengeMeta.load(args.challenge / "challenge.json")
    token = os.environ.get(args.token_env)
    if not token:
        print(f"error: ${args.token_env} is not set", file=sys.stderr)
        return 2
    adapter = CTFdAdapter(args.ctfd_url, token, cfg.lab_allowed_hosts)
    report = run_challenge(meta, cfg, adapter)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "solved" else 1


if __name__ == "__main__":
    raise SystemExit(main())
