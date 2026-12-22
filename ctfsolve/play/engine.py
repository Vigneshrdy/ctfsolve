"""The orchestrator: plain Python, no model calls. Downloads, triages, schedules stages, polls and records."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import flags, prompts
from .backends import Session
from .bus import Bus
from .config import PlayConfig, Stage, save
from .control import ConnectError
from .db import DB
from .mcp import ToolServer
from .shape import clean
from .triage import triage
from .types import Box, Chal, Platform, Service, Status
from .worker import StageResult, StageRun, Tools, stage_files

log = logging.getLogger(__name__)

HELD_STAGE = 3                  # from this stage on, wait until every challenge is done with the earlier ones
ERROR_LIMIT = 3                 # backend errors on one challenge before it is parked
IDLE_BOXES = 12                 # containers kept between stages; older ones are stopped (their /work stays)
ERROR_WAIT = 5                  # seconds before retrying, times the number of errors so far
LIMIT_WAIT = (60, 120, 300, 600, 900)
RECOVER_AFTER = 600             # seconds without a limit before concurrency grows again
OPEN = (Status.NEW.value, Status.QUEUED.value, Status.TRIAGE.value, Status.SOLVING.value, Status.WAITING.value)

_INSTANCE_TYPES = re.compile(r"docker|container|instance|k8s|kube|whale|owl|multiservice|chall-manager", re.I)
_INSTANCE_TEXT = re.compile(r"\b(start|launch|spawn|deploy|request)\b.{0,30}\binstance\b|\binstancer\b", re.I)
_BROWSER_TEXT = re.compile(r"\b(admin|xss|headless) ?bot\b|\breport\b.{0,40}\bto (the )?admin\b", re.I)


@dataclass
class Active:
    """One challenge being worked on. A race adds a second run."""
    task: asyncio.Task
    stage: int
    runs: list[StageRun] = field(default_factory=list)
    racer: asyncio.Task | None = None


def folder(cid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", cid)[:80]


def append_private(path: Path, entry: dict) -> None:
    """flags.json is a JSON list; rewritten atomically, owner-only."""
    items = json.loads(path.read_text()) if path.exists() else []
    items = [i for i in items if i.get("id") != entry["id"]] + [entry]
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, path)


class Engine:
    """Implements control.Controller."""

    def __init__(self, root: Path, cfg: PlayConfig, platform: Platform, *,
                 make_box: Callable[[Chal, Path, list[Service]], Box],
                 make_session: Callable[[Stage, str, str], Session],
                 parse_services: Callable[[Chal], tuple[list[Service], list[str]]],
                 make_gate: Callable, cleanup: Callable | None = None, config_path: Path | None = None,
                 resume: bool = False, bus: Bus | None = None, attach: Callable | None = None):
        self.root = Path(root)
        self.state = self.root / ".ctfsolve"
        if (self.state / "state.sqlite").exists() and not resume:
            raise ConnectError(f"{self.root} already has a run; continue it with --resume or choose another --out")
        self.cfg, self.platform, self.config_path = cfg, platform, config_path
        self.bus = bus or Bus()
        self.db = DB(self.state / "state.sqlite")
        self.run_id = self.db.get("run_id") or secrets.token_hex(6)
        self.db.put("run_id", self.run_id)
        self.started = time.time()
        self.make_box, self.make_session, self.parse_services = make_box, make_session, parse_services
        self.gate = make_gate(self.db, platform, self.bus)
        self.gate.on_solved(self._on_solved)
        self._cleanup, self._attach = cleanup, attach
        self.server = ToolServer()
        self.active: dict[str, Active] = {}
        self.boxes: dict[str, Box] = {}         # insertion order = least recently used first
        self.ready = asyncio.Event()
        self.ready.set()
        self.wake = asyncio.Event()
        self.idle = asyncio.Event()             # set when nothing is running and nothing can start
        self.slots = cfg.limits.concurrency
        self._limited_until = 0.0
        self._limit_hits = 0
        self._last_limit = 0.0
        self._errors: dict[str, int] = {}
        self._loops: list[asyncio.Task] = []
        self._budget_noticed = False
        self._stopping = False

    # lifecycle ----------------------------------------------------------------
    async def start(self) -> None:
        if self._cleanup:
            await self._cleanup(self.run_id)
        try:
            await self.platform.connect()
        except Exception as e:                  # the platform layer keeps secrets out of its messages
            raise ConnectError(f"cannot connect: {e}") from None
        self.server.start()
        for c in self.db.chals():               # work interrupted by a crash or a quit
            if self.db.state(c.id)["status"] in (Status.SOLVING.value, Status.TRIAGE.value, Status.QUEUED.value):
                self.db.set(c.id, status=Status.WAITING if self.db.state(c.id)["stage"] else Status.NEW)
        for c in self.db.chals():               # confirmed just before a crash, never written to flags.json
            if c.solved and any(s["status"] == "correct" for s in self.db.submissions(c.id)):
                self._record_solve(c.id)
        self._loops = [asyncio.create_task(self._main(), name="engine")]

    async def _main(self) -> None:
        try:
            self._intake(await self.platform.download(self.root))
            await self._score()
            self._loops.append(asyncio.create_task(self._poll_loop(), name="poll"))
            await self._schedule_loop()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("engine stopped")
            self.bus.emit("notice", level="error", text=f"stopped: {type(e).__name__}; continue with --resume")
            self.idle.set()

    async def stop(self) -> None:
        self._stopping = True
        tasks = self._loops + [t for a in self.active.values() for t in (a.task, a.racer) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(b.stop() for b in self.boxes.values()), return_exceptions=True)
        self.boxes.clear()
        self.server.stop()
        await self.platform.close()

    # intake and polling ---------------------------------------------------------
    def _wanted(self, c: Chal) -> bool:
        f = self.cfg.filters
        cats = [x.lower() for x in f.categories]
        return ((not cats or c.category.lower() in cats) and c.points >= f.min_points
                and (not f.max_points or c.points <= f.max_points))

    def _intake(self, chals: list[Chal]) -> None:
        for c in chals:
            known = self.db.chal(c.id) is not None
            fresh = self.db.put_chal(c)
            st = self.db.state(c.id)["status"]
            if c.solved:
                if st != Status.SOLVED.value:
                    self.db.set(c.id, status=Status.SOLVED, reason="solved on the platform")
                    self._halt(c.id)
                    self._emit_status(c.id)
            elif not known:
                self.db.set(c.id, status=Status.NEW if self._wanted(c) else Status.SKIPPED)
                self._emit_status(c.id)
            elif fresh and st in (Status.PARKED.value, Status.NEEDS_YOU.value):
                self.db.set(c.id, status=Status.NEW, stage=0, reason="new hint or file")
                self._emit_status(c.id)
        self.wake.set()

    async def _poll_loop(self) -> None:
        delay = base = self.cfg.limits.poll_seconds
        while True:
            await asyncio.sleep(delay)
            try:
                self._intake(await self.platform.poll())
                await self._score()
                delay = base
            except Exception as e:
                delay = min(delay * 2, 300)
                self.bus.emit("notice", level="warn", text=f"polling failed ({type(e).__name__}); next in {delay}s")

    async def _score(self) -> None:
        try:
            s = await self.platform.score()
            self.bus.emit("score", name=s.name, score=s.score, rank=s.rank)
        except Exception as e:
            log.info("score unavailable: %s", type(e).__name__)

    # scheduling -------------------------------------------------------------------
    def spent(self) -> tuple[int, float]:
        rows = self.db.usage()
        return sum(r["input"] + r["cache_write"] + r["cache_read"] + r["output"] for r in rows), \
            sum(r["cost"] for r in rows)

    def _budget_reason(self) -> str:
        tokens, usd = self.spent()
        lim = self.cfg.limits
        if lim.global_usd and usd >= lim.global_usd:
            return f"global budget ${lim.global_usd:.2f} reached"
        if lim.global_tokens and tokens >= lim.global_tokens:
            return f"global budget {lim.global_tokens} tokens reached"
        return ""

    def _next(self) -> str | None:
        """Best expected value first: cheap stages first, then many solves, then few points."""
        waiting = []
        early_open = False
        for c in self.db.chals():
            st = self.db.state(c.id)
            if st["status"] not in OPEN:
                continue
            nxt = max(1, st["stage"])
            early_open |= nxt < HELD_STAGE
            if c.id not in self.active:
                waiting.append((nxt, -(c.solves or 0), c.points, c.id))
        waiting.sort()
        if not waiting:
            return None
        stage, *_, cid = waiting[0]
        if stage >= HELD_STAGE and early_open:
            return None                     # stages 1 and 2 finish everywhere before any stage 3 starts
        return cid

    async def _schedule_loop(self) -> None:
        while True:
            self.wake.clear()
            now = time.monotonic()
            if self.slots < self.cfg.limits.concurrency and now - self._last_limit > RECOVER_AFTER:
                self.slots, self._last_limit = self.slots + 1, now
            self.slots = min(self.slots, self.cfg.limits.concurrency)
            stop = self._budget_reason()
            if stop and not self._budget_noticed:
                self.bus.emit("notice", level="warn", text=f"{stop}; no new work, still polling")
            self._budget_noticed = bool(stop)
            blocked = bool(stop) or not self.ready.is_set() or now < self._limited_until
            while not blocked and len(self.active) < self.slots and (cid := self._next()):
                self._launch(cid)
            waiting_on_limit = now < self._limited_until or not self.ready.is_set()
            if not self.active and not waiting_on_limit:
                self.idle.set()
            else:
                self.idle.clear()
            try:
                left = self._limited_until - time.monotonic()
                await asyncio.wait_for(self.wake.wait(), min(5, left) if left > 0 else 5)
            except asyncio.TimeoutError:
                pass

    def _launch(self, cid: str) -> None:
        stage = max(1, self.db.state(cid)["stage"])
        task = asyncio.create_task(self._work(cid), name=f"work-{cid}")
        self.active[cid] = Active(task, stage)
        task.add_done_callback(lambda t: self._finished(cid, t))

    def _finished(self, cid: str, task: asyncio.Task) -> None:
        self.active.pop(cid, None)
        if not task.cancelled() and task.exception():
            log.error("worker for %s crashed", cid, exc_info=task.exception())
            self._backend_error(cid, f"internal error: {type(task.exception()).__name__}")
        self.wake.set()

    def _halt(self, cid: str) -> None:
        """Stop every session on a challenge now (solved elsewhere, or skipped)."""
        a = self.active.get(cid)
        if a:
            for t in (a.racer, a.task):
                if t and t is not asyncio.current_task():
                    t.cancel()

    def _on_solved(self, cid: str, flag: str, source: str) -> None:
        a = self.active.get(cid)
        for r in a.runs if a else []:
            r.tools.solved.set()
        self.wake.set()

    # one challenge ------------------------------------------------------------------
    def _paths(self, cid: str) -> tuple[Path, Path]:
        evidence = self.state / "evidence" / folder(cid)
        evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        work = self.state / "work" / folder(cid)
        work.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return work, evidence

    async def _box(self, chal: Chal, services: list[Service]) -> Box:
        box = self.boxes.pop(chal.id, None)
        if box is None:
            work, _ = self._paths(chal.id)
            await asyncio.to_thread(stage_files, chal, work)
            box = self.make_box(chal, work, services)
            self.boxes[chal.id] = box           # registered first, so stop() can clean a half-started one
            await box.start()
        self.boxes[chal.id] = box
        idle = [k for k in self.boxes if k not in self.active]
        for k in idle[:max(0, len(idle) - IDLE_BOXES)]:
            await self.boxes.pop(k).stop()
        return box

    async def _drop_box(self, cid: str) -> None:
        box = self.boxes.pop(cid, None)
        if box:
            await box.stop()

    def _needs_you(self, c: Chal, services: list[Service], rejected: list[str]) -> str:
        text = f"{c.description} {c.connection_info}"
        if c.missing_files:
            return "could not download: " + ", ".join(c.missing_files)[:200]
        if not services and (_INSTANCE_TYPES.search(c.type) or _INSTANCE_TEXT.search(text)):
            return "start this challenge's instance on the platform, then press r"
        if prompts.kind(c.category) == "web" and _BROWSER_TEXT.search(text):
            return "needs a browser bot or a callback that the sandbox cannot receive"
        if rejected and not services:
            return "service address refused: " + "; ".join(rejected)[:200]
        return ""

    async def _work(self, cid: str) -> None:
        try:
            await self._work_inner(cid)
            a = self.active.get(cid)
            if a and a.racer and self.db.state(cid)["status"] != Status.SOLVED.value:
                await asyncio.wait({a.racer})       # it shares this container
        except asyncio.CancelledError:
            if not self._stopping:
                await asyncio.shield(self._drop_box(cid))
            raise
        if self.db.state(cid)["status"] not in OPEN:
            await self._drop_box(cid)

    async def _work_inner(self, cid: str) -> None:
        chal = self.db.chal(cid)
        services, rejected = await asyncio.to_thread(self.parse_services, chal)
        why = self._needs_you(chal, services, rejected)
        if why and not self.db.get(f"force:{cid}"):
            return self._set(cid, status=Status.NEEDS_YOU, reason=why)
        pattern = flags.derive_pattern("", chal)
        work, evidence = self._paths(cid)
        st = self.db.state(cid)
        if st["stage"] == 0:
            self._set(cid, status=Status.TRIAGE, reason="")
            box = await self._box(chal, services)
            res = await triage(chal, box, self.db, evidence_dir=evidence, pattern=pattern, bus=self.bus)
            self._set(cid, stage=1, brief=res.brief, flag_re=pattern.pattern)
            if len(res.candidates) == 1:
                g = await self.gate.submit(cid, res.candidates[0], source="triage")
                if g.status in ("correct", "already_solved"):
                    return self._record_solve(cid)
                if g.status == "needs_you":
                    return self._set(cid, status=Status.NEEDS_YOU, reason=g.text)
        for row in self.db.submissions(cid):    # found earlier but never answered: settle it before spending tokens
            if row["status"] in ("pending", "unknown", "queued"):
                g = await self.gate.submit(cid, row["flag"], source=row["source"], manual=True)
                if g.status in ("correct", "already_solved"):
                    return self._record_solve(cid)
                if g.status in ("needs_you", "auth"):
                    return self._set(cid, status=Status.NEEDS_YOU, reason=g.text)
        stage_no = self.db.state(cid)["stage"]
        self._set(cid, status=Status.SOLVING)
        await self._apply(cid, stage_no, *await self._stage(cid, stage_no, services))

    async def _stage(self, cid: str, stage_no: int, services: list[Service]) -> tuple[StageRun, StageResult]:
        chal, st = self.db.chal(cid), self.db.state(cid)
        stage = self.cfg.stages[min(stage_no, len(self.cfg.stages)) - 1]
        box = await self._box(chal, services)
        _, evidence = self._paths(cid)
        tools = Tools(chal, box, self.db, self.gate, self.bus, self.cfg, evidence, stage_no,
                      f"{stage.backend}:{stage.model}", self.ready)
        run = StageRun(chal, stage, stage_no, tools, self.server, self.db, self.bus, self.make_session,
                       lambda tokens, usd: self._budget_reason())
        a = self.active.get(cid)
        if a:
            a.runs.append(run)
        self.bus.emit("chal", cid, status=Status.SOLVING.value, stage=stage_no, model=stage.model,
                      backend=stage.backend, turns=0)
        wrong = [r["flag"] for r in self.db.submissions(cid) if r["status"] == "wrong"]
        msg = prompts.first_message(chal, st["brief"], services, prompts.flag_format(flags.derive_pattern("", chal)),
                                    st["note"], wrong, self.db.get(f"hints:{cid}", []))
        try:
            return run, await run.run(msg)
        finally:
            if a and run in a.runs:
                a.runs.remove(run)

    async def _apply(self, cid: str, stage_no: int, run: StageRun, res: StageResult) -> None:
        if res.note:
            self.db.set(cid, note=res.note)
        if res.outcome == "solved":
            self._record_solve(cid)
        elif self.db.state(cid)["status"] == Status.SOLVED.value:
            return
        elif res.outcome == "refused":
            self._set(cid, status=Status.REFUSED, reason=res.reason)
        elif res.outcome == "needs_you":
            self._set(cid, status=Status.NEEDS_YOU, reason=res.reason)
        elif res.outcome == "limited":
            self._limit(res)
            self._set(cid, status=Status.WAITING, reason="usage limit; will continue")
        elif res.outcome == "error":
            self._backend_error(cid, res.reason)
        elif res.reason.startswith("global budget"):
            self._set(cid, status=Status.WAITING, reason=res.reason)
        else:
            self._errors.pop(cid, None)
            tries = self.db.get(f"tries:{cid}:{stage_no}", 0) + 1
            self.db.put(f"tries:{cid}:{stage_no}", tries)
            if tries <= run.stage.retries:
                self._set(cid, status=Status.WAITING, reason=res.reason)
            elif stage_no >= len(self.cfg.stages):
                self._park(cid, res.reason)
            else:
                self._set(cid, status=Status.WAITING, stage=stage_no + 1, reason=res.reason)

    def _park(self, cid: str, reason: str) -> None:
        if any(r["status"] == "unproven" for r in self.db.submissions(cid)):
            self._set(cid, status=Status.NEEDS_YOU,
                      reason="a model proposed a flag that no command printed; check it, then submit it with f")
        else:
            self._set(cid, status=Status.PARKED, reason=reason)

    def _limit(self, res: StageResult) -> None:
        self._limit_hits += 1
        self._last_limit = time.monotonic()
        wait = LIMIT_WAIT[min(self._limit_hits, len(LIMIT_WAIT)) - 1]
        if res.resets_at:
            wait = min(max(wait, res.resets_at - time.time() + 5), 6 * 3600)
        self._limited_until = max(self._limited_until, time.monotonic() + wait)
        self.slots = max(1, self.slots // 2)
        self.bus.emit("notice", level="warn",
                      text=f"model usage limit; waiting {int(wait)}s, then {self.slots} at once")

    def _backend_error(self, cid: str, reason: str) -> None:
        n = self._errors[cid] = self._errors.get(cid, 0) + 1
        if n >= ERROR_LIMIT:
            self._set(cid, status=Status.PARKED, reason=f"backend error: {reason}"[:300])
        else:
            self._limited_until = max(self._limited_until, time.monotonic() + ERROR_WAIT * n)
            self._set(cid, status=Status.WAITING, reason=f"backend error, retrying: {reason}"[:300])

    # recording ------------------------------------------------------------------------
    def _set(self, cid: str, **values) -> None:
        self.db.set(cid, **values)
        self._emit_status(cid)

    def _emit_status(self, cid: str) -> None:
        st = self.db.state(cid)
        self.bus.emit("chal", cid, status=st["status"], stage=st["stage"], reason=st["reason"])

    def _record_solve(self, cid: str) -> None:
        chal = self.db.chal(cid)
        won = next((r for r in self.db.submissions(cid) if r["status"] in ("correct", "already_solved")), None)
        flag, source = (won["flag"], won["source"]) if won else ("", "")
        backend, _, model = source.partition(":")   # "claude:<model>", "triage" or "operator"
        model = model or backend
        rows = self.db.usage(cid)
        tokens = sum(r["input"] + r["cache_write"] + r["cache_read"] + r["output"] for r in rows)
        append_private(self.root / "flags.json", {"id": cid, "challenge": chal.name, "category": chal.category,
                                                  "flag": flag, "model": model, "backend": backend, "tokens": tokens})
        skip = {c.lower() for c in self.cfg.options.writeup_skip}
        if self.cfg.options.writeup and chal.dir and chal.category.lower() not in skip:
            self._writeup(chal, flag, model, tokens)
        self._emit_status(cid)

    def _writeup(self, chal: Chal, flag: str, model: str, tokens: int) -> None:
        """Built from the recorded commands, so it costs no tokens."""
        st = self.db.state(chal.id)
        steps = []
        for r in self.db.runs(chal.id)[-12:]:
            path = Path(r["evidence"])
            out = clean(path.read_bytes()[:3000].decode(errors="replace")).strip()[:800] if path.exists() else ""
            steps.append(f"Step {r['n']} (exit {r['exit_code']}):\n\n" + _fence(r["cmd"][:4000]) + "\n\n" + _fence(out))
        body = [f"# {chal.name}", f"Category: {chal.category}. Points: {chal.points}. Solved by: {model}. "
                f"Tokens: {tokens}.", f"Flag: `{flag}`", "## Triage", _fence(st["brief"])]
        if st["note"]:
            body += ["## Notes from earlier stages", st["note"]]
        body += ["## Last commands", *steps]
        fd = os.open(chal.dir / "writeup.md", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n\n".join(body) + "\n")

    # operator actions --------------------------------------------------------------------
    def paused(self) -> bool:
        return not self.ready.is_set()

    async def pause(self, on: bool) -> None:
        self.ready.clear() if on else self.ready.set()
        self.bus.emit("notice", level="info", text="paused" if on else "running")
        self.wake.set()

    async def skip(self, cid: str) -> str:
        if self.db.state(cid)["status"] == Status.SOLVED.value:
            return "already solved"
        self._set(cid, status=Status.SKIPPED, reason="skipped by operator")
        self._halt(cid)
        return "skipped"

    async def retry(self, cid: str) -> str:
        st = self.db.state(cid)
        if cid in self.active or st["status"] == Status.SOLVED.value:
            return "already running" if cid in self.active else "already solved"
        self._errors.pop(cid, None)
        self.db.put(f"force:{cid}", True)
        for i in range(1, len(self.cfg.stages) + 1):
            self.db.put(f"tries:{cid}:{i}", 0)
        parked = st["status"] in (Status.PARKED.value, Status.REFUSED.value)
        stage = min(st["stage"], 1) if parked else st["stage"]
        self._set(cid, status=Status.WAITING if stage else Status.NEW, stage=stage, reason="retry")
        self.idle.clear()
        self.wake.set()
        return "queued"

    async def race(self, cid: str) -> str:
        a = self.active.get(cid)
        if not self.cfg.options.race:
            return "racing is off (turn it on in settings)"
        if not a or not a.runs:
            return "only a challenge that is being solved can be raced"
        if a.racer and not a.racer.done():
            return "already racing two models"
        if a.stage >= len(self.cfg.stages):
            return "no stronger stage to race"
        a.racer = asyncio.create_task(self._race(cid, a.stage + 1), name=f"race-{cid}")
        return f"racing {self.cfg.stages[a.stage].model}"

    async def _race(self, cid: str, stage_no: int) -> None:
        chal = self.db.chal(cid)
        services, _ = await asyncio.to_thread(self.parse_services, chal)
        run, res = await self._stage(cid, stage_no, services)
        if res.outcome == "solved":
            self._record_solve(cid)
        elif res.outcome == "limited":
            self._limit(res)

    async def hint(self, cid: str, text: str) -> str:
        if not text.strip():
            return "empty hint"
        self.db.put(f"hints:{cid}", (self.db.get(f"hints:{cid}", []) + [clean(text)[:1000]])[-5:])
        a = self.active.get(cid)
        sent = [await r.hint(text) for r in list(a.runs)] if a else []
        if any(sent):
            return "sent to the solver"
        if self.db.state(cid)["status"] == Status.PARKED.value:
            await self.retry(cid)
            return "saved; challenge reopened"
        return "saved for the next stage"

    async def submit(self, cid: str, flag: str) -> str:
        res = await self.gate.submit(cid, flag, source="operator", manual=True)
        if res.status in ("correct", "already_solved"):
            self._halt(cid)
            self._record_solve(cid)
        return res.text

    async def set_config(self, cfg: PlayConfig) -> None:
        cfg.validate()
        self.cfg = cfg
        self.slots = cfg.limits.concurrency
        if self.config_path:
            save(cfg, self.config_path)
        for c in self.db.chals():               # filters may have changed
            st = self.db.state(c.id)
            if st["status"] == Status.SKIPPED.value and st["reason"] == "" and self._wanted(c):
                self._set(c.id, status=Status.NEW)
            elif st["status"] == Status.NEW.value and not self._wanted(c):
                self._set(c.id, status=Status.SKIPPED)
        self.wake.set()

    def worker_attach(self, cid: str) -> list[str] | None:
        return self._attach(cid) if self._attach else None


def _fence(text: str) -> str:
    ticks = "`" * max(3, max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
    return f"{ticks}\n{text}\n{ticks}"
