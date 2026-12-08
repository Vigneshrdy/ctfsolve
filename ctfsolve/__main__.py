"""CLI.

  python -m ctfsolve init   [--out ctfsolve.json] [--ctfd-url URL] [--token-env VAR] [--provider P] ...
  python -m ctfsolve detect                       # CLI versions and login state, no identifiers
  python -m ctfsolve run <challenge_dir> --config <config.json> [--ctfd-url URL] [--token-env VAR]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .adapter import CTFdAdapter
from .cli_backends import detect
from .config import Config
from .meta import ChallengeMeta
from .platform_ids import read_map
from .runner import run_challenge
from .wizard import PROVIDERS, SESSIONS, WizardError, validate, write


def cmd_init(args, ask=input) -> int:
    url = args.ctfd_url
    if not url and sys.stdin.isatty():
        url = ask("CTFd URL (e.g. http://127.0.0.1:8000): ").strip()
    if not url:
        print("error: --ctfd-url is required", file=sys.stderr)
        return 2
    try:
        cfg = validate(ctfd_url=url, token_env=args.token_env, provider=args.provider,
                       session=args.session, max_tokens=args.max_tokens, max_turns=args.max_turns,
                       max_wall_s=args.max_wall_s, allow_remote=args.allow_remote)
        out = write(cfg, Path(args.out), force=args.force)
    except WizardError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"wrote {out}")
    print(f"  target: {cfg['ctfd']['url']} (token from ${args.token_env}, not stored)")
    print(f"  rung: {args.provider} session={args.session}; limits: {cfg['limits']}")
    print(f"next: export {args.token_env}=... && python3 -m ctfsolve run <challenge_dir> --config {out}")
    return 0


def cmd_run(args) -> int:
    cfg = Config.load(args.config)
    raw = json.loads(Path(args.config).read_text())
    ctfd = raw.get("ctfd", {})
    url = args.ctfd_url or ctfd.get("url")
    token_env = args.token_env or ctfd.get("token_env", "CTFD_TOKEN")
    if not url:
        print("error: no CTFd URL (pass --ctfd-url or run init)", file=sys.stderr)
        return 2
    meta = ChallengeMeta.load(args.challenge / "challenge.json", platform_ids=read_map(cfg.platform_ids))
    if meta.platform_id is None:
        print(f"error: no platform id for {meta.id} in the runtime map; seed the platform first", file=sys.stderr)
        return 2
    token = os.environ.get(token_env)
    if not token:
        print(f"error: ${token_env} is not set", file=sys.stderr)
        return 2
    adapter = CTFdAdapter(url, token, cfg.lab_allowed_hosts)
    report = run_challenge(meta, cfg, adapter)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "solved" else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ctfsolve")
    sub = ap.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="write a run config for one CTFd target")
    init.add_argument("--out", default="ctfsolve.json")
    init.add_argument("--ctfd-url")
    init.add_argument("--token-env", default="CTFD_TOKEN", help="env var NAME holding the token")
    init.add_argument("--provider", default="claude-cli", choices=PROVIDERS)
    init.add_argument("--session", default="stateless", choices=SESSIONS)
    init.add_argument("--max-tokens", type=int, default=150_000)
    init.add_argument("--max-turns", type=int, default=8)
    init.add_argument("--max-wall-s", type=float, default=600)
    init.add_argument("--allow-remote", action="store_true", help="allow a non-local CTFd host")
    init.add_argument("--force", action="store_true")

    sub.add_parser("detect", help="show installed CLIs and login state")

    run = sub.add_parser("run", help="solve one challenge on an authorized lab CTFd")
    run.add_argument("challenge", type=Path, help="directory containing challenge.json")
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--ctfd-url", help="overrides the URL in the config")
    run.add_argument("--token-env", help="env var holding the CTFd API token (default: config, then CTFD_TOKEN)")

    args = ap.parse_args(argv)
    if args.cmd == "init":
        return cmd_init(args)
    if args.cmd == "detect":
        print(json.dumps(detect(), indent=2))
        return 0
    return cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
