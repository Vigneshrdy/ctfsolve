"""Compare the old solver (`ctfsolve run`) with the new one (`ctfsolve play`) on the same challenges.

    export CTF_TOKEN=<token of a fresh player>          # a new player for each step; never an admin token
    python -m benchmarks.compare select runs/cmp        # draws 10 imported challenges, as a player sees them
    python -m benchmarks.compare old runs/cmp
    python -m benchmarks.compare new runs/cmp
    python -m benchmarks.compare report runs/cmp

Both get the same model ladder, the same number of parallel challenges and only what the platform shows a player.
"""

import asyncio
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ctfsolve.meta import CATEGORIES
from ctfsolve.play.config import load
from ctfsolve.play.prices import price

ROOT = Path(__file__).resolve().parent.parent
URL = "http://127.0.0.1:8000"
SEED = 20261222
QUOTA = {"misc": 3, "forensics": 2, "crypto": 2, "reverse": 2, "web": 1}
PARALLEL = 5
MODELS = ("claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6")
LIMITS = {"max_tokens": 300000, "max_usd": 1.0, "max_turns": 30, "max_wall_s": 900}     # the README's defaults


async def _listing(dest: Path) -> list:
    from ctfsolve.play.platform import CTFPlatform
    p = CTFPlatform(URL, token=os.environ["CTF_TOKEN"])
    await p.connect()
    try:
        return await p.download(dest)
    finally:
        await p.close()


def select(out: Path) -> None:
    """Skips the lab warm-ups and every challenge that some earlier `play` run already worked on."""
    out.mkdir(parents=True)
    seen = {json.loads(p.read_text())["name"] for p in ROOT.glob("lab/*/challenge.json")}
    for state in ROOT.glob("runs/*/.ctfsolve/state.sqlite"):
        with sqlite3.connect(f"file:{state}?mode=ro", uri=True) as db:
            seen |= {n for n, in db.execute("SELECT name FROM chal WHERE status!='skipped'")}
    chals = asyncio.run(_listing(out / "download"))
    free = [c for c in chals if c.name not in seen and not c.missing_files]
    rnd, picked = random.Random(SEED), []
    for category, n in QUOTA.items():
        picked += rnd.sample(sorted((c for c in free if c.category.lower() == category), key=lambda c: int(c.id)), n)
    for c in picked:
        d = out / "challenges" / f"c{c.id}"
        d.mkdir(parents=True)
        for f in c.files:
            shutil.copy(f, d / f.name)
        category = c.category.lower()
        (d / "challenge.json").write_text(json.dumps({
            "id": d.name, "name": c.name, "category": category if category in CATEGORIES else "unknown",
            "description": c.description, "files": [f.name for f in c.files], "points": c.points}))
    (out / "ids.json").write_text(json.dumps({f"c{c.id}": c.id for c in picked}))
    (out / "sample.json").write_text(json.dumps(
        [{"id": c.id, "name": c.name, "category": c.category, "points": c.points} for c in picked], indent=2))
    print(f"{len(free)} candidates, drew:", *(f"{c.category}/{c.name} ({c.points})" for c in picked), sep="\n  ")


def old(out: Path) -> None:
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
            subprocess.run([sys.executable, "-m", "ctfsolve", "run", str(out / "challenges" / cid), "--config",
                            str(base / "config.json")], cwd=ROOT, stdout=log, stderr=log)
        print(cid, "done", flush=True)
    start = time.monotonic()
    with ThreadPoolExecutor(PARALLEL) as pool:
        list(pool.map(one, json.loads((out / "ids.json").read_text())))
    (out / "old" / "wall.txt").write_text(str(time.monotonic() - start))


def new(out: Path) -> None:
    ids = json.loads((out / "ids.json").read_text()).values()
    start = time.monotonic()
    with open(out / "new.log", "w") as log:
        subprocess.run([sys.executable, "-m", "ctfsolve", "play", URL, "--rules-allow-ai", "--headless", "--until-done",
                        "--local-lab", "--concurrency", str(PARALLEL), "--config", str(out / "none.toml"),
                        "--out", str(out / "new"), *(a for i in ids for a in ("--only", i))],
                       cwd=ROOT, stdout=log, stderr=log)
    (out / "new.wall.txt").write_text(str(time.monotonic() - start))


def report(out: Path) -> None:
    assert tuple(s.model for s in load(out / "none.toml").stages) == MODELS
    rows = {}
    for c in json.loads((out / "sample.json").read_text()):
        run = out / "old" / f"c{c['id']}" / "work" / f"c{c['id']}" / "run.json"
        r = json.loads(run.read_text()) if run.exists() else {"status": "no result"}
        t = r.get("totals", {})
        tokens = sum(t.get(k, 0) for k in ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens"))
        rows[c["id"]] = [f"{c['category']}/{c['name']}"[:34], r["status"], tokens, t.get("cost_usd", 0.0)]
    with sqlite3.connect(f"file:{out / 'new/.ctfsolve/state.sqlite'}?mode=ro", uri=True) as db:
        for cid, row in rows.items():
            status, = db.execute("SELECT status FROM chal WHERE id=?", (cid,)).fetchone()
            tokens, cost = db.execute("SELECT COALESCE(SUM(input+cache_write+cache_read+output),0), COALESCE(SUM(cost),0) "
                                      "FROM usage WHERE chal_id=?", (cid,)).fetchone()
            row += [status, tokens, cost]
    print("| challenge | old | tokens | cost $ | new | tokens | cost $ |\n|---|---|---:|---:|---|---:|---:|")
    for r in rows.values():
        print(f"| {r[0]} | {r[1]} | {r[2]:,} | {r[3]:.3f} | {r[4]} | {r[5]:,} | {r[6]:.3f} |")
    for name, i, wall in (("old", 1, out / "old" / "wall.txt"), ("new", 4, out / "new.wall.txt")):
        solves = sum(r[i] == "solved" for r in rows.values())
        tokens, cost = sum(r[i + 1] for r in rows.values()), sum(r[i + 2] for r in rows.values())
        per = f"{tokens / solves:,.0f} tokens and ${cost / solves:.3f} per solve" if solves else "no solve"
        print(f"\n{name}: {solves}/{len(rows)} solved, {tokens:,} tokens, ${cost:.3f}, {float(wall.read_text()):.0f} s; {per}")


if __name__ == "__main__":
    {"select": select, "old": old, "new": new, "report": report}[sys.argv[1]](Path(sys.argv[2]))
