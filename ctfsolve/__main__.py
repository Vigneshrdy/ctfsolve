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


def cmd_collection_scan(args) -> int:
    from .ctf_import import scan
    summary = scan(args.root, args.out, fixtures=args.fixtures)
    print(json.dumps(summary, indent=2))
    print(f"manifest: {args.out / 'manifest.json'} (no flags); flags: {args.out / 'evaluator' / 'flags.json'}")
    return 0


def cmd_collection_publish(args) -> int:
    from .ctf_import import publish
    from .ctfd_admin import CTFdAdmin
    from .adapter import AdapterError
    token = os.environ.get(args.token_env)
    if not token:
        print(f"error: ${args.token_env} is not set", file=sys.stderr)
        return 2
    try:
        admin = CTFdAdmin(args.ctfd_url, token)
        result = publish(args.out, admin)
    except AdapterError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in result.items()}, indent=2))
    for err in result["errors"]:
        print(f"error: {err}", file=sys.stderr)
    return 0 if not result["errors"] else 1


def cmd_instance(args) -> int:
    from .instances import InstanceError, build, cleanup, health, reset, restart, start, status, stop
    from .instances import teardown
    try:
        if args.action == "cleanup":
            print(json.dumps({"removed": cleanup(args.max_age)}, indent=2))
            return 0
        cid = args.challenge
        if args.action == "build":
            flags = _known_flags(args.runtime)
            print(build(cid, args.runtime / "deploy" / cid, flags.get(cid)))
            return 0
        actions = {"start": lambda: start(cid, args.port), "stop": lambda: (stop(cid), {"id": cid, "state": "stopped"})[1],
                   "restart": lambda: restart(cid), "reset": lambda: reset(cid), "status": lambda: status(cid),
                   "health": lambda: health(cid), "teardown": lambda: (teardown(cid), {"id": cid, "state": "absent"})[1]}
        print(json.dumps(actions[args.action](), indent=2))
        return 0
    except InstanceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _known_flags(runtime: Path) -> dict:
    path = runtime / "evaluator" / "flags.json"
    return json.loads(path.read_text()) if path.exists() else {}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0].startswith(("http://", "https://")) or (
            argv[0].startswith("-") and argv[0] not in ("-h", "--help")):
        argv = ["play", "--here", *argv]
    ap = argparse.ArgumentParser(prog="ctfsolve", epilog="Without a command: play the event in the current folder.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    if argv[:1] in (["play"], ["worker"], ["learn"], ["lessons"], ["writeups"], ["chat"]):     # needs the pinned packages of pyproject.toml; every other command is stdlib only
        from .play.app import add_parser, main as play
        add_parser(sub)
        return play(ap.parse_args(argv))
    sub.add_parser("play", help="download, solve and submit a whole event on its own")
    sub.add_parser("learn", help="write lessons from past events into the memory")
    sub.add_parser("writeups", help="write the missing writeups of an event")
    sub.add_parser("lessons", help="show what was learned")
    sub.add_parser("chat", help="chat with Claude; in an event folder it knows the run")
    sub.add_parser("worker", help="lend this machine to a `play` run on another machine of the tailnet")

    ins = sub.add_parser("instance", help="local challenge instances (Docker, loopback only)")
    ins_sub = ins.add_subparsers(dest="action", required=True)
    for name in ("build", "start", "stop", "restart", "reset", "status", "health", "teardown"):
        p = ins_sub.add_parser(name)
        p.add_argument("challenge", help="imported challenge id, e.g. ch-6a5a192b7f")
        p.add_argument("--runtime", type=Path, default=Path("runtime/ctf"))
        if name == "start":
            p.add_argument("--port", type=int, default=None, help="container port to publish on 127.0.0.1")
    ic = ins_sub.add_parser("cleanup", help="remove labelled instances older than --max-age seconds")
    ic.add_argument("--max-age", type=int, default=3600)
    ic.add_argument("--runtime", type=Path, default=Path("runtime/ctf"))

    col = sub.add_parser("collection", help="import a local CTF collection (scan, then publish)")
    col_sub = col.add_subparsers(dest="action", required=True)
    cs = col_sub.add_parser("scan", help="read the collection and write the runtime store (no network)")
    cs.add_argument("--root", type=Path, required=True, help="collection folder (read only)")
    cs.add_argument("--out", type=Path, default=Path("runtime/ctf"))
    cs.add_argument("--fixtures", type=Path, default=Path("fixtures"), help="offline fixtures to include")
    cs.add_argument("--no-fixtures", dest="fixtures", action="store_const", const=None)
    ci = col_sub.add_parser("inventory", help="read-only review of the folders the import skipped")
    ci.add_argument("--root", type=Path, required=True, help="collection folder (read only)")
    ci.add_argument("--out", type=Path, default=Path("runtime/ctf"), help="reads manifest.json, writes loose_inventory.json")
    cp = col_sub.add_parser("publish", help="create the importable challenges on a local CTFd")
    cp.add_argument("--out", type=Path, default=Path("runtime/ctf"))
    cp.add_argument("--ctfd-url", default="http://127.0.0.1:8000")
    cp.add_argument("--token-env", default="CTFD_TOKEN")

    rep = sub.add_parser("report", help="write a static offline HTML report (reads artifacts only)")
    rep.add_argument("--out", type=Path, default=Path("runtime/report"))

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
    if args.cmd == "collection":
        if args.action == "inventory":
            from .loose_inventory import run
            return run(args.root, args.out)
        return cmd_collection_scan(args) if args.action == "scan" else cmd_collection_publish(args)
    if args.cmd == "instance":
        return cmd_instance(args)
    if args.cmd == "report":
        from .report import build
        print(f"wrote {build(args.out)}")
        return 0
    return cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
