"""Compare the old solver (`ctfsolve run`) with the new one (`ctfsolve play`) on the same challenges.

    export CTF_TOKEN=<token of a fresh player>          # a new player for each step; never an admin token
    python -m benchmarks.compare select runs/cmp        # draws 10 imported challenges, as a player sees them
    python -m benchmarks.compare old runs/cmp
    python -m benchmarks.compare new runs/cmp
    python -m benchmarks.compare report runs/cmp        # also writes result.json, which holds no flags

Both get the same model ladder, the same number of parallel challenges, and everything the platform shows a player
about a challenge: the old solver takes no description, so it gets the text as an extra file.

What still differs, by design of the two solvers: the old one has no network, and it stops at LIMITS by itself. The
new one has caps per stage, so the report applies the same LIMITS to it afterwards: a solve beyond them does not
count. The time of the new solver includes its own download of the attachments.
"""

import asyncio
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ctfsolve.meta import CATEGORIES
from ctfsolve.play.backends import Usage
from ctfsolve.play.config import load
from ctfsolve.play.db import DB
from ctfsolve.play.prices import cost_usd, price

ROOT = Path(__file__).resolve().parent.parent
URL = "http://127.0.0.1:8000"
SEED = 20261222
QUOTA = {"forensics": 3, "reverse": 3, "misc": 2, "web": 1, "pwn": 1}       # by what is left in each category
PARALLEL = 5
MODELS = ("claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6")
LIMITS = {"max_tokens": 300_000, "max_usd": 1.0, "max_turns": 30, "max_wall_s": 3600}    # per challenge, both solvers
TEXT = "DESCRIPTION.txt"
OLD_ENDS = ("solved", "gave_up", "no_action", "budget", "exhausted")        # "error": usage of the last call is lost
NEW_ENDS = ("solved", "parked", "needs_you", "refused")


def _api(path: str) -> tuple[int, dict]:
    req = urllib.request.Request(URL + path, headers={"Authorization": f"Token {os.environ['CTF_TOKEN']}",
                                                      "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {}


def _fresh_player(out: Path, step: str) -> None:
    """Refuse an admin, an account that has solved anything, and one that the other solver used."""
    if (code := _api("/api/v1/configs")[0]) != 403:         # what CTFd answers a player
        sys.exit("this is an admin token" if code == 200 else f"cannot tell whether this is a player ({code})")
    me = _api("/api/v1/users/me")[1]["data"]["id"]
    if _api("/api/v1/users/me/solves")[1]["data"]:
        sys.exit("this account has solved challenges already")
    path = out / "accounts.json"
    used = json.loads(path.read_text()) if path.exists() else {}
    if me in used.values():
        sys.exit("this account was used for another step")
    path.write_text(json.dumps(used | {step: me}))


async def _listing(dest: Path) -> list:
    from ctfsolve.play.platform import CTFPlatform
    p = CTFPlatform(URL, token=os.environ["CTF_TOKEN"])
    await p.connect()
    try:
        return await p.download(dest)
    finally:
        await p.close()


def _text(c) -> bytes:
    """What a player reads about a challenge."""
    parts = [c.description, f"Connection: {c.connection_info}" if c.connection_info else "",
             *(f"Hint: {h['content']}" for h in c.hints if h.get("content"))]
    return ("\n\n".join(filter(None, parts)) + "\n").encode()


def _inputs(c) -> dict[str, str]:
    data = {TEXT: _text(c)} | {f.name: f.read_bytes() for f in c.files}
    return {name: hashlib.sha256(data[name]).hexdigest() for name in sorted(data)}


def select(out: Path) -> None:
    """Skips the lab warm-ups, every challenge that some earlier `play` run already worked on, and those without a file:
    most of them were imported without the handout or service they need."""
    out.mkdir(parents=True)
    seen = {json.loads(p.read_text())["name"] for p in ROOT.glob("lab/*/challenge.json")}
    for state in ROOT.glob("runs/**/.ctfsolve/state.sqlite"):
        with sqlite3.connect(f"file:{state}?mode=ro", uri=True) as db:
            seen |= {n for n, in db.execute("SELECT name FROM chal WHERE status!='skipped'")}
    chals = asyncio.run(_listing(out / "download"))
    free = [c for c in chals if c.name not in seen and c.files and not c.missing_files]
    rnd, picked = random.Random(SEED), []
    for category, n in QUOTA.items():
        picked += rnd.sample(sorted((c for c in free if c.category.lower() == category), key=lambda c: int(c.id)), n)
    for c in picked:
        d = out / "challenges" / f"c{c.id}"
        d.mkdir(parents=True)
        for f in c.files:
            shutil.copy(f, d / f.name)
        (d / TEXT).write_bytes(_text(c))
        category = c.category.lower()
        (d / "challenge.json").write_text(json.dumps({
            "id": d.name, "name": c.name, "category": category if category in CATEGORIES else "unknown",
            "description": c.description, "files": [TEXT, *(f.name for f in c.files)], "points": c.points}))
    (out / "ids.json").write_text(json.dumps({f"c{c.id}": c.id for c in picked}))
    (out / "sample.json").write_text(json.dumps(
        [{"id": c.id, "name": c.name, "category": c.category, "points": c.points,
          "inputs": _inputs(c)} for c in picked], indent=2))
    print(f"{len(free)} candidates, drew:", *(f"{c.category}/{c.name} ({c.points})" for c in picked), sep="\n  ")


def old(out: Path) -> None:
    _fresh_player(out, "old")
    fields = ("input", "cache_write", "cache_read", "output")

    def one(cid: str) -> None:
        base = out / "old" / cid
        base.mkdir(parents=True)
        (base / "config.json").write_text(json.dumps({
            "work_root": "work", "blob_root": "blobs", "db_path": "state.sqlite", "limits": LIMITS,
            "rungs": [{"name": m, "provider": "claude-cli", "model": m, "session": "stateless"} for m in MODELS],
            "prices": {m: dict(zip(fields, price(m))) for m in MODELS},
            "ctfd": {"url": URL, "token_env": "CTF_TOKEN"}, "platform_ids": str((out / "ids.json").resolve())}))
        with open(base / "log.txt", "w") as log:
            p = subprocess.run([sys.executable, "-m", "ctfsolve", "run", str(out / "challenges" / cid), "--config",
                                str(base / "config.json")], cwd=ROOT, stdout=log, stderr=log)
        print(cid, "done, exit", p.returncode, flush=True)
    start = time.monotonic()
    with ThreadPoolExecutor(PARALLEL) as pool:
        list(pool.map(one, json.loads((out / "ids.json").read_text())))
    (out / "old" / "wall.txt").write_text(str(time.monotonic() - start))


def new(out: Path) -> None:
    _fresh_player(out, "new")
    ids = json.loads((out / "ids.json").read_text()).values()
    start = time.monotonic()
    with open(out / "new.log", "w") as log:
        p = subprocess.run([sys.executable, "-m", "ctfsolve", "play", URL, "--rules-allow-ai", "--headless",
                            "--until-done", "--local-lab", "--no-memory", "--concurrency", str(PARALLEL),
                            "--config", str(out / "none.toml"), "--out", str(out / "new"),
                            *(a for i in ids for a in ("--only", i))], cwd=ROOT, stdout=log, stderr=log)
    (out / "new.wall.txt").write_text(str(time.monotonic() - start))
    print("exit", p.returncode)


def _spent(rows) -> dict:
    """Both solvers are priced here, from the recorded tokens. rows: model, input, cache_write, cache_read, output."""
    s = {"turns": 0, "tokens": 0, "usd": 0.0, "unpriced": 0}
    for model, *counts in rows:
        s["turns"] += 1
        s["tokens"] += sum(counts)
        if price(model):
            s["usd"] += cost_usd(model, Usage(*counts))
        else:
            s["unpriced"] += 1
    return s


def _over(s: dict) -> bool:
    return s["turns"] > LIMITS["max_turns"] or s["tokens"] > LIMITS["max_tokens"] or s["usd"] > LIMITS["max_usd"]


def _old_result(out: Path, cid: str) -> dict:
    base = out / "old" / f"c{cid}"
    run = base / "work" / f"c{cid}" / "run.json"
    status = json.loads(run.read_text())["status"] if run.exists() else "no result"
    if not (base / "state.sqlite").exists():
        return {"status": status, "complete": False, "solved": False} | _spent([])
    with sqlite3.connect(f"file:{base / 'state.sqlite'}?mode=ro", uri=True) as db:
        spent = _spent(db.execute("SELECT model, input, cache_write, cached, output FROM model_call"))
        won = db.execute("SELECT COUNT(*) FROM submission WHERE status='correct'").fetchone()[0]
    return {"status": status, "complete": status in OLD_ENDS, "over_limits": _over(spent),
            "solved": status == "solved" and won > 0 and not _over(spent)} | spent


def _new_result(db, cid: str) -> dict:
    status = (db.execute("SELECT status FROM chal WHERE id=?", (cid,)).fetchone() or ["no result"])[0]
    spent = _spent(db.execute("SELECT model, input, cache_write, cache_read, output FROM usage WHERE chal_id=?", (cid,)))
    won = db.execute("SELECT COUNT(*) FROM submission WHERE chal_id=? AND status='correct'", (cid,)).fetchone()[0]
    return {"status": status, "complete": status in NEW_ENDS, "over_limits": _over(spent),
            "solved": status == "solved" and won > 0 and not _over(spent)} | spent


def report(out: Path) -> None:
    assert tuple(s.model for s in load(out / "none.toml").stages) == MODELS
    sample = json.loads((out / "sample.json").read_text())
    with sqlite3.connect(f"file:{out / 'new/.ctfsolve/state.sqlite'}?mode=ro", uri=True) as db:
        kv = dict(db.execute("SELECT key, value FROM kv WHERE key IN ('unreported', 'reserved', 'estimated_output')"))
        for c in sample:
            c["old"], c["new"] = _old_result(out, c["id"]), _new_result(db, c["id"])
    play = DB(out / "new/.ctfsolve/state.sqlite")
    for c in sample:                        # the new solver downloads the inputs itself; samples before this had no digests
        if "inputs" in c and _inputs(play.chal(c["id"])) != c["inputs"]:
            sys.exit(f"{c['name']}: the two solvers did not get the same input")
    play.close()
    print("| challenge | old | turns | tokens | cost $ | new | turns | tokens | cost $ |\n"
          "|---|---|---:|---:|---:|---|---:|---:|---:|")
    for c in sample:
        cells = [f"{r['status']}{'' if r['complete'] else ' (INCOMPLETE)'}{' (over limits)' if r.get('over_limits') else ''}"
                 f" | {r['turns']} | {r['tokens']:,} | {r['usd']:.3f}" for r in (c["old"], c["new"])]
        print(f"| {c['category']}/{c['name'][:26]} |", " | ".join(cells), "|")
    for name, wall in (("old", out / "old" / "wall.txt"), ("new", out / "new.wall.txt")):
        rows = [c[name] for c in sample]
        if not all(r["complete"] for r in rows):
            print(f"\n{name}: INCOMPLETE, no totals")
            continue
        solves, tokens, usd = (sum(r[k] for r in rows) for k in ("solved", "tokens", "usd"))
        per = f"{tokens / solves:,.0f} tokens and ${usd / solves:.3f} per solve" if solves else "no solve"
        print(f"\n{name}: {solves}/{len(rows)} solved, {tokens:,} tokens, ${usd:.3f}, {float(wall.read_text()):.0f} s; {per}")
        if n := sum(r["unpriced"] for r in rows):
            print(f"  cost incomplete: {n} turns of a model without a price")
    if missing := json.loads(kv.get("unreported", "{}")) | json.loads(kv.get("reserved", "{}")):
        print(f"new: cost incomplete, up to ${sum(missing.values()):.3f} more was spent and never reported by "
              f"{', '.join(k.rpartition('/')[0] or k for k in missing)}")
    if n := json.loads(kv.get("estimated_output", "0")):
        print(f"new: {n:,} of the output tokens are estimates, from messages that were cut off")
    (out / "result.json").write_text(json.dumps({"limits": LIMITS, "models": MODELS, "parallel": PARALLEL,
                                                 "challenges": sample}, indent=2) + "\n")


if __name__ == "__main__":
    {"select": select, "old": old, "new": new, "report": report}[sys.argv[1]](Path(sys.argv[2]))
