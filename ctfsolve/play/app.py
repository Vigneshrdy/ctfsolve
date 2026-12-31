"""`ctfsolve play`: read arguments, wire the parts together, run the TUI or headless."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from . import backends
from .box import DockerBox, cleanup, parse_services
from .bus import Bus, Event
from .config import ConfigError, Machine, PlayConfig, defaults_path, load
from .control import ConnectError, ConnectInfo, start_time
from .db import DB
from .engine import Engine
from .gate import Gate
from .load import Meter
from .memory import Memory, default_path
from .platform import CTFPlatform
from .remote import RemoteMachine, WorkerNode, worker_key
from .shape import clean
from .web import WebDashboard
from .windows import Windows


def add_parser(sub) -> None:
    p = sub.add_parser("play", help="download, solve and submit a whole event on its own")
    p.add_argument("url", nargs="?", help="event URL")
    p.add_argument("--username", help="log in with a password (from $CTF_PASSWORD or a prompt) instead of a token")
    p.add_argument("--rules-allow-ai", action="store_true", help="confirm that this event's rules allow AI agents")
    p.add_argument("--out", type=Path, help="event folder (default: runs/<host>)")
    p.add_argument("--here", action="store_true", help="use the current folder as event folder and continue its run, if any")
    p.add_argument("--config", type=Path, default=Path("config.toml"))
    p.add_argument("--resume", action="store_true", help="continue the run stored in the event folder")
    p.add_argument("--headless", action="store_true", help="no interface, plain log lines")
    p.add_argument("--until-done", action="store_true", help="headless: exit when no work is left")
    p.add_argument("--local-lab", action="store_true", help="allow private addresses as challenge services")
    p.add_argument("--start", default="", metavar="TIME", help="when the event begins: 10:30, '2026-12-27 10:30' or now")
    p.add_argument("--concurrency", type=int, help="exactly this many at once, instead of following the load")
    p.add_argument("--budget", type=float, help="global budget in list-price dollars, 0 = none")
    p.add_argument("--category", action="append", help="only this category (repeatable)")
    p.add_argument("--only", action="append", metavar="ID", help="only this challenge id (repeatable)")
    p.add_argument("--min-points", type=int)
    p.add_argument("--max-points", type=int)
    p.add_argument("--no-memory", action="store_true", help="neither use nor write lessons (for fair comparisons)")
    p.add_argument("--stages", type=int, help="use only the first N stages")
    p.add_argument("--web", metavar="IP:PORT", help="phone dashboard on a loopback or tailnet address")
    p.add_argument("--web-public", metavar="ORIGIN", default="",
                   help="serve --web only behind a TLS proxy at this address, e.g. https://ctf.example.org")
    n = sub.add_parser("learn", help="write lessons from past or running events into the memory")
    n.add_argument("folder", nargs="*", type=Path, help="event folders (default: the current one)")
    s = sub.add_parser("lessons", help="show what was learned")
    s.add_argument("--forget", type=int, metavar="N", help="delete lesson #N")
    u = sub.add_parser("writeups", help="write the missing writeups of an event, for solved and unsolved challenges")
    u.add_argument("folder", nargs="?", type=Path, help="event folder (default: the current one)")
    u.add_argument("--out", type=Path, metavar="DIR", help="where to put them (default: writeups/ in the event folder)")
    u.add_argument("--only", action="append", metavar="ID", help="only this challenge id or name (repeatable)")
    u.add_argument("--plain", action="store_true", help="only from the record, without a model")
    sub.add_parser("chat", help="chat with Claude; in an event folder it knows the run")
    w = sub.add_parser("worker", help="lend this machine's Docker and CLI login to an orchestrator on the tailnet")
    w.add_argument("--bind", required=True, metavar="IP:PORT", help="this machine's tailnet address")
    w.add_argument("--concurrency", type=int, default=3)
    w.add_argument("--state", type=Path, default=Path("runs/worker"))
    w.add_argument("--local-lab", action="store_true", help="allow private addresses as challenge services")


def configure(args) -> PlayConfig:
    cfg = load(args.config if args.config.exists() or not args.here else defaults_path())
    for value, section, key in ((args.concurrency, cfg.limits, "concurrency"), (args.budget, cfg.limits, "global_usd"),
                                (args.category, cfg.filters, "categories"),
                                (args.only, cfg.filters, "only"), (args.min_points, cfg.filters, "min_points"),
                                (args.max_points, cfg.filters, "max_points")):
        if value is not None:
            setattr(section, key, value)
    if args.concurrency is not None:
        cfg.limits.auto = False
    if args.no_memory:
        cfg.options.memory = False
    if args.local_lab:
        cfg.options.local_lab = True
    if args.stages:
        cfg.stages = cfg.stages[:args.stages]
    return cfg.validate()


def event_folder(url: str) -> Path:
    parts = urlsplit(url)
    name = parts.netloc.rpartition("@")[2] + parts.path.rstrip("/")     # several events can share one host
    return Path("runs") / (re.sub(r"[^A-Za-z0-9.-]", "_", name) or "event")


def save_login(path: Path, info: ConnectInfo) -> None:
    values = {"CTF_URL": info.url, "CTF_TOKEN": info.token, "CTF_USERNAME": info.username, "CTF_PASSWORD": info.password,
              "CTF_RULES_ALLOW_AI": "yes" if info.rules_ok else ""}
    backends.write_private(path, "".join(f"{k}={json.dumps(v)}\n" for k, v in values.items() if v))


def read_login(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines() if path.exists() else []:
        key, _, value = line.partition("=")
        with suppress(ValueError):
            value = json.loads(value) if value.startswith('"') else value.strip()
        values[key.strip()] = value
    return values


def here(args) -> str:
    """Start in the current folder, or continue the run it holds. Returns what is saved there."""
    root = Path.cwd()
    if root in (Path.home(), Path("/")):
        raise ConfigError("make a folder for the event first: mkdir my-ctf && cd my-ctf && ctfsolve")
    args.out = args.out or root
    state = args.out / ".ctfsolve" / "state.sqlite"
    if state.exists():
        args.resume = True
        db = DB(state)
        args.url = args.url or db.get("event")
        states = [db.state(c.id)["status"] for c in db.chals()]
        db.close()
        if states:
            return f"Saved run: {states.count('solved')} of {len(states)} solved. Log in to continue."
    return ""


def build(info: ConnectInfo, cfg: PlayConfig, *, out: Path | None, config_path: Path | None, resume: bool,
          windows: bool, web: str | None = None, web_public: str = "", login: Path | None = None) -> Engine:
    root = (out or event_folder(info.url)).resolve()
    bus = Bus()
    platform = CTFPlatform(info.url, token=info.token, username=info.username, password=info.password, bus=bus,
                           filters=cfg.filters)
    holder: dict[str, Windows] = {}

    def make_box(chal, work, services):
        return DockerBox(chal.id, work, services, chal.category, run_id=engine.run_id)

    def make_remote(engine: Engine, m: Machine) -> RemoteMachine:
        return RemoteMachine(m, key, db=engine.db, bus=bus, gate=engine.gate, state=engine.state, platform_url=info.url)

    try:
        key = worker_key() if cfg.machines else ""
    except ValueError as e:
        raise ConfigError(str(e)) from None
    engine = Engine(
        root, cfg, platform, bus=bus, resume=resume, config_path=config_path, cleanup=cleanup, make_gate=Gate,
        make_box=make_box,
        make_session=lambda stage, system, url: backends.SESSIONS[stage.backend](stage, system, url),
        parse_services=lambda c: parse_services(c, platform_url=info.url, also=platform.base_url,
                                                local_lab=cfg.options.local_lab),
        attach=lambda cid: holder["w"].attach(cid) if "w" in holder else None, make_remote=make_remote,
        start_at=start_time(info.start), meter=Meter(),
        memory=Memory(default_path()))
    if windows:
        holder["w"] = Windows(engine.state / "live", engine.run_id, bus)
    dash = None
    if web:
        web_key = engine.state / "web.key"
        if not web_key.exists():
            backends.write_private(web_key, secrets.token_urlsafe(24))
        dash = WebDashboard(engine, web, key=web_key.read_text().strip(), public=web_public)
    start, stop = engine.start, engine.stop

    async def start_all() -> None:
        await start()
        if login:                           # only one that worked
            save_login(login, info)
        if dash:
            bus.emit("notice", level="info", text=f"dashboard: {await dash.start()} (key: {web_key})")

    async def stop_all() -> None:
        if dash:
            await dash.stop()
        await stop()
        if windows:
            await asyncio.to_thread(holder["w"].stop)
    engine.start, engine.stop = start_all, stop_all
    return engine


async def worker(args) -> int:
    """`ctfsolve worker`: run stages for an orchestrator until interrupted."""
    state = args.state.resolve()
    run_id = "worker-" + hashlib.sha256(str(state).encode()).hexdigest()[:12]
    node = WorkerNode(
        args.bind, worker_key(), concurrency=args.concurrency, state_dir=state,
        make_box=lambda chal, work, services: DockerBox(chal.id, work, services, chal.category, run_id=run_id),
        make_session=lambda stage, system, url: backends.SESSIONS[stage.backend](stage, system, url),
        parse_services=partial(parse_services, local_lab=args.local_lab))
    await cleanup(run_id)
    done = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, done.set)
    await node.serve()
    print(f"worker listening on {args.bind}, {args.concurrency} at once", flush=True)
    try:
        await done.wait()
    finally:
        await node.stop()
        await cleanup(run_id)
    return 0


def log_line(engine: Engine, ev: Event) -> None:
    d, name = ev.data, ""
    if ev.chal_id:
        chal = engine.db.chal(ev.chal_id)
        name = f"[{chal.category}/{chal.name}] " if chal else f"[{ev.chal_id}] "
    text = {
        "chal": lambda: d.get("status") and " ".join(str(d[k]) for k in ("status", "model", "reason") if d.get(k)),
        "run": lambda: f"$ {d['cmd'][:120]!r} exit={d['exit_code']} bytes={d['chars']}",
        "submit": lambda: f"submit {d.get('masked', '')}: {d.get('status', '')}",
        "solved": lambda: "SOLVED",
        "notice": lambda: f"{d.get('level', 'info').upper()}: {d.get('text', '')}",
        "score": lambda: f"score {d.get('score')} rank {d.get('rank')}",
        "download": lambda: f"download {d.get('done', '')}/{d.get('total', '')} {d.get('name', '')}",
        "log": lambda: d.get("text", "")[:200],
    }.get(ev.kind, lambda: "")()
    if text:
        print(time.strftime("%H:%M:%S"), clean(name + text).replace("\n", " "), flush=True)


def summary(engine: Engine) -> str:
    rows = engine.db.usage()
    chals = engine.db.chals()
    states: dict[str, int] = {}
    for c in chals:
        s = engine.db.state(c.id)["status"]
        states[s] = states.get(s, 0) + 1
    # Counts only challenges this run solved: a correct answer to one of its own submissions.
    won = sum(any(s["status"] == "correct" for s in engine.db.submissions(c.id)) for c in chals)
    lines = ["", f"solved by this run: {won}   states: " + ", ".join(f"{k}={v}" for k, v in sorted(states.items())),
             f"{'stage/model':34}{'turns':>7}{'input':>10}{'cache wr':>10}{'cache rd':>11}{'output':>9}{'cost $':>9}"]
    by: dict[tuple, list] = {}
    for r in rows:
        t = by.setdefault((r["stage"], r["model"]), [0, 0, 0, 0, 0, 0.0])
        for i, k in enumerate(("turns", "input", "cache_write", "cache_read", "output", "cost")):
            t[i] += r[k]
    for (stage, model), t in sorted(by.items()):
        lines.append(f"{str(stage) + ' ' + model:34}{t[0]:7}{t[1]:10}{t[2]:10}{t[3]:11}{t[4]:9}{t[5]:9.4f}")
    tokens, usd = engine.spent()
    lines.append(f"total tokens {tokens}, list-price equivalent ${usd:.4f}")
    if hidden := engine.db.get("unreported_usd", 0.0):
        lines.append(f"not included: sessions stopped before they reported their tokens, at most ${hidden:.2f}")
    if won:
        lines.append(f"per solve, failed challenges included: {tokens // won} tokens, ${usd / won:.4f}")
    return "\n".join(lines)


async def headless(engine: Engine, until_done: bool) -> int:
    engine.bus.subscribe(partial(log_line, engine))
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, done.set)
    try:
        await engine.start()
        waits = [asyncio.create_task(done.wait())]
        if until_done:
            waits.append(asyncio.create_task(engine.idle.wait()))
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for w in waits:
            w.cancel()
    finally:
        await engine.stop()
        print(summary(engine))
        engine.db.close()
    if engine.failed:
        print(f"error: {engine.failed}", file=sys.stderr)
        return 1
    return 0


def main(args) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if args.cmd in ("learn", "lessons"):
        from .memory import main as learn
        return learn(args)
    if args.cmd == "writeups":
        from .writeup import main as write
        return write(args)
    if args.cmd == "chat":
        from .chat import terminal
        terminal(Path.cwd())
        return 0
    if args.cmd == "worker":
        try:
            return asyncio.run(worker(args))
        except (ValueError, OSError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    try:
        saved = here(args) if args.here else ""
        cfg = configure(args)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    password = os.environ.get("CTF_PASSWORD", "") if args.username else ""
    info = ConnectInfo(url=args.url or "", token="" if args.username else os.environ.get("CTF_TOKEN", ""),
                       username=args.username or "", password=password, rules_ok=args.rules_allow_ai, start=args.start, saved=saved)
    login = args.out / ".ctfsolve" / ".env" if args.here else None
    old = read_login(login) if login else {}
    if old.get("CTF_URL") and info.url in ("", old["CTF_URL"]):     # never send a saved login to another site
        info.url, info.rules_ok = old["CTF_URL"], info.rules_ok or old.get("CTF_RULES_ALLOW_AI") == "yes"
        if not info.token and not info.username:
            info.token, info.username, info.password = (old.get(k, "") for k in ("CTF_TOKEN", "CTF_USERNAME", "CTF_PASSWORD"))
    make = partial(build, out=args.out, config_path=args.config, resume=args.resume or args.here, windows=not args.headless,
                   web=args.web, web_public=args.web_public, login=login)
    if not args.headless:
        from .tui import PlayApp
        PlayApp(lambda i, c: make(i, c), cfg, args.config, info).run()
        return 0
    if not info.url or not info.rules_ok:
        print("error: --headless needs a URL and --rules-allow-ai", file=sys.stderr)
        return 2
    if args.username and not info.password:
        info.password = getpass.getpass("Password: ")
    elif not args.username and not info.token:
        info.token = getpass.getpass("Token: ")
    if problem := info.problem():
        print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(headless(make(info, cfg), args.until_done))
    except (ConnectError, ConfigError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
