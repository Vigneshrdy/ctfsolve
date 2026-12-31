"""The orchestrator: plain Python, no model calls. Downloads, triages, schedules stages, polls and records."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import flags, memory, prompts, writeup
from .backends import Session
from .box import MIN_FREE
from .bus import Bus
from .config import PlayConfig, Stage, save
from .control import ConnectError, wave_times
from .db import DB
from .gate import ABANDONED, UNCERTAIN
from .load import Governor
from .mcp import ToolServer
from .platform import AuthError, PlatformError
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
HEALTH_EVERY = 30               # seconds between checks of the worker machines
RECOVER_AFTER = 600             # seconds without a limit before concurrency grows again
OPEN = (Status.NEW.value, Status.QUEUED.value, Status.TRIAGE.value, Status.SOLVING.value, Status.WAITING.value)

_INSTANCE_TYPES = re.compile(r"docker|container|instance|k8s|kube|whale|owl|multiservice|chall-manager", re.I)
_INSTANCE_TEXT = re.compile(r"\b(start|launch|spawn|deploy|request)\b.{0,30}\binstance\b|\binstancer\b", re.I)
# A link to a file on the platform itself. If nothing was attached, no solver can get it.
# Only what cannot be anything else: rules, pictures and other pages are linked from solvable challenges too.
_FILE_LINK = re.compile(r"""(?:\]\(|href=["'])(/[^\s)"']*(?:handout|attachment|\.(?:zip|rar|7z|tar|t?gz|xz|bz2|pcap(?:ng)?|exe|"""
                        r"""elf|bin|img|iso|raw|dmp|e01|apk|jar|wasm)(?=[)"'?]))[^\s)"']*)""", re.I)
_VAGUE = set("the and for file files data from this that was were with not missing provided given attached challenge".split())
_BROWSER_TEXT = re.compile(r"\b(admin|xss|headless) ?bot\b|\breport\b.{0,40}\bto (the )?admin\b", re.I)


@dataclass
class Active:
    """One challenge being worked on. A race adds a second run."""
    task: asyncio.Task
    stage: int
    runs: list[StageRun] = field(default_factory=list)
    racer: asyncio.Task | None = None
    services: list[Service] | None = None       # what its sessions may reach


@dataclass
class Host:
    """A machine that runs sessions with its own login: this one (name ""), or a worker on the tailnet."""
    name: str
    cap: int
    remote: object = None           # remote.RemoteMachine
    offers: int = 1 << 30           # what the worker itself allows at once
    slots: int = 0                  # what is used now: less than the cap after a usage limit
    down: bool = False
    why: str | None = None          # last reason not to use it; None before the first check
    limited_until: float = 0.0
    limit_hits: int = 0
    last_limit: float = 0.0

    def __post_init__(self) -> None:
        self.slots, self.down = self.cap, self.remote is not None      # a worker is used once it answered
        self.wanted = self.cap      # as configured

    def resize(self) -> None:
        """Follow the configured and the offered number, but keep a reduction made after a usage limit."""
        cap = min(self.wanted, self.offers)
        self.slots, self.cap = cap if self.slots >= self.cap else min(self.slots, cap), cap


LEAD = 170              # seconds before the start at which to begin asking for the challenges
OPENING = 60            # seconds after the start in which they are expected any moment
LOAD_EVERY = 5
LEARN_EVERY = 2
LEARN_WAIT = 300        # after a usage limit
WAVE_EVERY = 5          # seconds between two looks at the list once a wave is due
WAVE_FOR = 120          # seconds after which a wave that did not come is given up; normal polling goes on
GONE = "no longer listed on the platform"


def folder(cid: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]", "_", cid)[:80]
    # "7/a" and "7_a" must not share a directory. No id that is used as it is contains the dot.
    return name if name == cid else f"{name}.{hashlib.sha256(cid.encode()).hexdigest()[:16]}"


def _corroborated(missing: str, others: list[str]) -> bool:
    """True if another model missed the same thing, judged by a word that names it."""
    def words(text: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]{3,}", text.lower())) - _VAGUE
    return any(words(missing) & words(o) for o in others)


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
                 resume: bool = False, bus: Bus | None = None, attach: Callable | None = None,
                 make_remote: Callable | None = None, start_at: float | None = None, meter=None,
                 memory: memory.Memory | None = None):
        self.root = Path(root)
        self.state = self.root / ".ctfsolve"
        if (self.state / "state.sqlite").exists() and not resume:
            raise ConnectError(f"{self.root} already has a run; continue it with --resume or choose another --out")
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = open(self.state / "lock", "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock.close()
            raise ConnectError(f"{self.root} is in use by another running ctfsolve") from None
        self.cfg, self.platform, self.config_path, self._resume = cfg, platform, config_path, resume
        self.bus = bus or Bus()
        self.db = DB(self.state / "state.sqlite")
        self.run_id = self.db.get("run_id") or secrets.token_hex(6)
        self.db.put("run_id", self.run_id)
        self.started = time.time()
        if start_at is not None:
            self.db.put("start_at", start_at)
        start_at = self.db.get("start_at", 0)
        self.opens_at = start_at if start_at > time.time() else 0
        self.waves: list[float] = [t for t in self.db.get("waves", []) if t > time.time() - WAVE_FOR]
        self._poke = asyncio.Event()                    # the operator wants a look at the list now
        self._answer: asyncio.Future | None = None      # what that look found
        self._hold = 0.0                                # no request for the list before this time.time() value
        self.meter, self.governor = meter, Governor(cfg.limits.concurrency)
        self.memory = memory
        self._disk_low = False
        self._box_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._chat_box = ""             # the challenge whose container the operator's chat used last
        self._unlearned: set[str] = set()       # writing a lesson failed; the next start tries again
        self._learn_after = 0.0
        self._unwritten: set[str] = set()       # the same for writeups
        self._write_after = 0.0
        self.make_box, self.make_session, self.parse_services = make_box, make_session, parse_services
        self.gate = make_gate(self.db, platform, self.bus)
        self.gate.on_solved(self._on_solved)
        self._cleanup, self._attach = cleanup, attach
        self.server = ToolServer()
        self.active: dict[str, Active] = {}
        self.boxes: dict[str, Box] = {}         # insertion order = least recently used first
        self._scope: dict[str, list[Service]] = {}      # what each box may reach
        self._revoked: set[str] = set()                 # idle boxes whose scope is out of date
        self._listed: set[str] | None = None            # challenges in the latest listing
        self.failed = ""                        # why the whole run stopped, if it did
        self.ready = asyncio.Event()
        self.ready.set()
        self.wake = asyncio.Event()
        self.idle = asyncio.Event()             # set when nothing is running and nothing can start
        self.hosts = {"": Host("", cfg.limits.concurrency)}
        for m in cfg.machines if make_remote else []:
            self.hosts[m.name] = Host(m.name, m.concurrency, make_remote(self, m))
        # The machine that holds a challenge's /work. All its stages run there.
        self.placed: dict[str, str] = {k: v for k, v in self.db.get("placed", {}).items() if v in self.hosts}
        self._errors: dict[str, int] = {}
        self._loops: list[asyncio.Task] = []
        self._budget_noticed = False
        self._stopping = False

    @property
    def slots(self) -> int:
        return self.hosts[""].slots

    @slots.setter
    def slots(self, n: int) -> None:
        self.hosts[""].slots = n

    # lifecycle ----------------------------------------------------------------
    async def start(self) -> None:
        try:
            await self.platform.connect()
        except Exception as e:                  # the platform layer keeps secrets out of its messages
            raise ConnectError(f"cannot connect: {e}") from None
        await self._check_owner()
        if self._cleanup:
            await self._cleanup(self.run_id)
        self.server.start()
        for c in self.db.chals():               # work interrupted by a crash or a quit
            if self.db.state(c.id)["status"] in (Status.SOLVING.value, Status.TRIAGE.value, Status.QUEUED.value):
                self.db.set(c.id, status=Status.WAITING if self.db.state(c.id)["stage"] else Status.NEW)
        for c in self.db.chals():               # confirmed just before a crash, never written to flags.json
            if any(s["status"] == "correct" for s in self.db.submissions(c.id)):
                self.db.set(c.id, status=Status.SOLVED)
                self._record_solve(c.id)
        for c in self.db.chals():               # they used to be next to the files of the challenge
            if c.dir and (old := c.dir / "writeup.md").is_file() and not (new := self.writeup(c.id)).exists():
                new.parent.mkdir(parents=True, exist_ok=True)
                old.rename(new)
        for ref in self.db.get("reserved", {}):     # sessions of a killed process, whose cost nobody can tell us now
            self.db.settle(ref)
        self._loops = [asyncio.create_task(self._main(), name="engine")]

    async def _check_owner(self) -> None:
        """Challenge ids and attempts mean nothing for another event or player."""
        try:
            now = {"event": self.platform.base_url, "account": await self.platform.identity()}
        except Exception as e:
            raise ConnectError(f"the platform does not say which account this is ({type(e).__name__})") from None
        if self._resume and self.db.chals() and not self.db.get("account"):
            raise ConnectError(f"{self.root} does not say whose run it holds; choose another --out")
        for key, value in now.items():
            if self.db.get(key, value) != value:
                raise ConnectError(f"{self.root} holds a run for {key} {self.db.get(key)!r}, not {value!r}; "
                                   "choose another --out")
        with self.db.atomic():
            for key, value in now.items():
                self.db.put(key, value)

    async def _main(self) -> None:
        try:
            if self.meter:
                self._loops.append(asyncio.create_task(self._govern(), name="load"))
            self._check_disk()
            chals = await self._wait_open()
            self._intake(chals)
            await self._recheck({c.id for c in chals})
            await self._score()
            await self._check_machines()
            self._loops.append(asyncio.create_task(self._poll_loop(), name="poll"))
            if self.memory:
                self._loops.append(asyncio.create_task(self._learn_loop(), name="learn"))
            self._loops.append(asyncio.create_task(self._write_loop(), name="write"))
            if len(self.hosts) > 1:
                self._loops.append(asyncio.create_task(self._health_loop(), name="health"))
            await self._schedule_loop()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("engine stopped")
            self.failed = f"stopped: {type(e).__name__}; continue with --resume"
            self.bus.emit("notice", level="error", text=self.failed)
            self.idle.set()

    async def stop(self) -> None:
        self._stopping = True
        tasks = self._loops + [t for a in self.active.values() for t in (a.task, a.racer) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(b.stop() for b in self.boxes.values()), return_exceptions=True)
        self.boxes.clear()
        await asyncio.gather(*(h.remote.close() for h in self.hosts.values() if h.remote), return_exceptions=True)
        self.server.stop()
        await self.platform.close()
        self._lock.close()

    # intake and polling ---------------------------------------------------------
    def _wanted(self, c: Chal) -> bool:
        f = self.cfg.filters
        cats = [x.lower() for x in f.categories]
        return ((not f.only or c.id in f.only) and (not cats or c.category.lower() in cats) and c.points >= f.min_points
                and (not f.max_points or c.points <= f.max_points))

    def _intake(self, chals: list[Chal]) -> list[str]:
        """Returns the challenges that changed while they are being solved."""
        changed = []
        for c in chals:
            known = self.db.chal(c.id) is not None
            fresh = self.db.put_chal(c)
            row = self.db.state(c.id)
            st = row["status"]
            if st == Status.SKIPPED.value and row["reason"] == GONE:
                self._set(c.id, status=Status.WAITING if row["stage"] else Status.NEW, reason="")
            if c.solved:
                if st != Status.SOLVED.value:
                    self.db.set(c.id, status=Status.SOLVED, reason="solved on the platform")
                    self._halt(c.id)
                    self._emit_status(c.id)
            elif not known:
                self.db.set(c.id, status=Status.NEW if self._wanted(c) else Status.SKIPPED)
                self._emit_status(c.id)
            elif fresh and c.id in self.active:
                changed.append(c.id)
            elif fresh and st in (Status.PARKED.value, Status.NEEDS_YOU.value):
                self._refill(c.id)
                self.db.set(c.id, status=Status.NEW, stage=0, reason="new hint or file")
                self._emit_status(c.id)
        self.wake.set()
        return changed

    async def _rescope(self, cid: str) -> None:
        """Start over in a new container if the challenge no longer lists the services that its sessions can reach."""
        services, _ = await asyncio.to_thread(self.parse_services, self.db.chal(cid))
        a = self.active.get(cid)
        if a and a.services is not None and a.services != services:
            self._set(cid, status=Status.WAITING, reason="the service address changed")
            self._halt(cid)

    async def _recheck(self, listed: set[str]) -> None:
        """A container lives on between stages, so what it may reach must follow every successful listing."""
        self._listed = listed
        for c in self.db.chals():
            if c.id not in listed and self.db.state(c.id)["status"] in OPEN:
                self._set(c.id, status=Status.SKIPPED, reason=GONE)
                self._halt(c.id)
        for cid in [k for k in self._kept() if k not in self.active]:
            services, _ = await asyncio.to_thread(self.parse_services, self.db.chal(cid))
            if cid not in listed or services != self._scope.get(cid):
                self._revoked.add(cid)              # the scheduler removes it, so that no stage is starting in it
        self.wake.set()

    def _kept(self) -> list[str]:
        """Challenges with a container that this process started, here or on a worker."""
        return [*self.boxes, *(k for k in self.placed if self._host(k).remote and k in self._scope)]

    async def _wait_open(self) -> list[Chal]:
        """The first listing. Platforms refuse it until the event begins, so ask gently from shortly before that."""
        start, told, delay = self.opens_at, False, 0.0
        await self._nap(lambda: start - LEAD)
        fresh = not start                               # a login made hours ago may have expired
        while True:
            again = 0.0
            try:
                if not fresh:
                    await self.platform.connect()
                    fresh = True
                chals = await self.platform.download(self.root)
                if chals or time.time() >= start + OPENING:
                    self.opens_at = 0
                    self._tell(f"The event is open: {len(chals)} challenges")
                    return chals
                why = "no challenges yet"
            except PlatformError as e:
                fresh, again, why = not isinstance(e, AuthError), e.retry_after or 0.0, str(e)
            now = time.time()
            if now < start - LEAD:                      # the operator asked long before
                delay = start - LEAD - now
            elif now < start:
                delay = min(20.0, start - now + 1)      # one request right after the start
            else:
                delay = 5.0 if now < start + OPENING else min(60.0, max(20.0, delay * 1.5))
            if not told:
                told = True
                self.bus.emit("notice", level="info", text=f"not open yet ({why}); looking again until it is")
            self._tell(f"Not open yet ({why})")
            self._hold, due = now + max(again, 3), now + max(delay, again)
            await self._nap(lambda: due)

    def _check_disk(self) -> None:
        """Below this limit attachments are not saved and commands that write much are killed (see box.py)."""
        low = (free := shutil.disk_usage(self.root).free) < MIN_FREE
        if low and not self._disk_low:
            self.bus.emit("notice", level="error", text=f"disk almost full: {free / 1024 ** 3:.1f} GB free, "
                          f"{MIN_FREE / 1024 ** 3:.0f} GB needed; downloads and solvers fail until you free some")
        self._disk_low = low

    async def _nap(self, until: Callable[[], float]) -> None:
        """Wait for a time.time() value, which may change meanwhile, or for the operator's check_now()."""
        while (left := until() - time.time()) > 0 and not self._poke.is_set():
            both = [asyncio.ensure_future(asyncio.sleep(min(left, 30))),    # short: the computer may sleep in between
                    asyncio.ensure_future(self._poke.wait())]
            try:
                await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in both:
                    t.cancel()
        self._poke.clear()

    def _tell(self, found: str) -> None:
        if self._answer and not self._answer.done():
            self._answer.set_result(found)
        self._answer = None

    async def check_now(self) -> str:
        if self.failed:
            return self.failed
        if (left := self._hold - time.time()) > 0:
            return f"Checked a moment ago; possible again in {int(left) + 1} s"
        self._answer = self._answer or asyncio.get_running_loop().create_future()
        self._poke.set()
        return await asyncio.shield(self._answer)

    async def set_waves(self, text: str) -> str:
        try:
            self._keep_waves(wave_times(text))
        except ValueError as e:
            return str(e)
        return "Waves: " + ", ".join(time.strftime("%a %d %b %H:%M", time.localtime(t)) for t in self.waves) \
            if self.waves else "No wave times set; the list is still read regularly"

    def _keep_waves(self, waves: list[float]) -> None:
        self.waves = waves
        self.db.put("waves", waves)

    def _next_poll(self, last: float, delay: float) -> float:
        """Right at the time of a wave, then often until it is there. Never earlier than the platform allows."""
        due = last + delay
        if self.waves:
            due = min(due, max(self.waves[0], last + WAVE_EVERY))
        return max(due, self._hold)

    @property
    def load(self) -> str:
        return self.governor.text if self.meter and self.cfg.limits.auto else ""

    async def _govern(self) -> None:
        """Follow the load of this computer. Workers on other machines are not affected."""
        while True:
            await asyncio.sleep(LOAD_EVERY)
            seen, h, lim = await asyncio.to_thread(self.meter.read), self.hosts[""], self.cfg.limits
            if not lim.auto or seen is None:
                continue
            self.governor.step(*seen, self._busy(h), lim.auto_max, time.monotonic())
            if h.wanted != self.governor.slots:
                h.wanted = self.governor.slots
                h.resize()
                self.wake.set()
            boxes = [b for b in self.boxes.values() if hasattr(b, "limit")]
            await asyncio.gather(*(b.limit(self.governor.cpus(len(boxes))) for b in boxes), return_exceptions=True)

    async def _poll_loop(self) -> None:
        delay = base = self.cfg.limits.poll_seconds
        failed = False
        while True:
            last = time.time()
            if not failed:
                self._hold = 0.0
            await self._nap(lambda: self._next_poll(last, delay))
            self._check_disk()
            try:
                chals = await self.platform.poll(fresh=self._kept())
                if new := [clean(c.name)[:40] for c in chals if self.db.chal(c.id) is None]:
                    self.bus.emit("notice", level="info", text=f"{len(new)} new: {', '.join(new[:8])}")
                self._tell(f"{len(new)} new: {', '.join(new[:8])}" if new else "No new challenges")
                due = [t for t in self.waves if t <= time.time()]
                if due and (new or time.time() > due[-1] + WAVE_FOR):
                    if not new:
                        self.bus.emit("notice", level="warn", text="the wave did not come on time; still looking regularly")
                    self._keep_waves([t for t in self.waves if t not in due])
                for cid in self._intake(chals):
                    await self._rescope(cid)
                await self._recheck({c.id for c in chals})
                await self._score()
                delay, failed = base, False
            except Exception as e:
                delay, failed = min(delay * 2, 300), True
                self._hold = time.time() + (getattr(e, "retry_after", None) or min(delay, 15))
                self._tell(f"Could not read the list ({type(e).__name__}); trying again by itself")
                self.bus.emit("notice", level="warn", text=f"polling failed ({type(e).__name__}); next in {delay}s")

    async def _score(self) -> None:
        try:
            s = await self.platform.score()
            self.bus.emit("score", name=s.name, score=s.score, rank=s.rank)
        except Exception as e:
            log.info("score unavailable: %s", type(e).__name__)

    # worker machines ----------------------------------------------------------------
    async def _check_machines(self) -> None:
        await asyncio.gather(*(self._check(h) for h in self.hosts.values() if h.remote))

    async def _check(self, h: Host) -> None:
        """Use a worker only while it answers, has the sandbox image and has every CLI the stages need."""
        try:
            info = await h.remote.health()
            lacking = {s.backend for s in self.cfg.stages} - set(info["backends"])
            why = "no sandbox image" if not info["image"] else f"no {', '.join(sorted(lacking))} CLI" if lacking else ""
            h.offers = int(info["concurrency"])
            h.resize()
        except Exception as e:                  # RemoteError texts are safe to show; others only by type
            why = str(e) if type(e).__name__ == "RemoteError" else type(e).__name__
        if why != h.why:
            self.bus.emit("notice", level="warn" if why else "info",
                          text=f"machine {h.name}: " + (f"not used: {why}" if why else f"ready, {h.cap} at once"))
        h.down, h.why = bool(why), why
        self.wake.set()

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(HEALTH_EVERY)
            await self._check_machines()

    def _host(self, cid: str) -> Host:
        return self.hosts[self.placed.get(cid, "")]

    def _place(self, cid: str, name: str | None) -> None:
        self.placed.pop(cid, None)
        if name is not None:
            self.placed[cid] = name
        self.db.put("placed", self.placed)

    def transcripts(self, cid: str) -> list[Path]:
        stages = range(len(self.cfg.stages) + 1)
        return [p for i in stages if (p := self.state / "live" / f"{folder(cid)}-s{i}.log").exists()]

    # scheduling -------------------------------------------------------------------
    def spent(self) -> tuple[int, float]:
        rows = self.db.usage()
        return sum(r["input"] + r["cache_write"] + r["cache_read"] + r["output"] for r in rows), \
            sum(r["cost"] for r in rows)

    def _used(self, cid: str, stage_no: int) -> tuple[int, float]:
        rows = [r for r in self.db.usage(cid) if r["stage"] == stage_no]
        return sum(r["turns"] for r in rows), sum(r["cost"] for r in rows)

    def _attempt_used(self, cid: str, stage_no: int) -> tuple[int, float]:
        """Spent on the current attempt of a stage, so an interruption does not grant the caps again."""
        (turns, usd), (turns0, usd0) = self._used(cid, stage_no), self.db.get(f"base:{cid}:{stage_no}", (0, 0.0))
        return turns - turns0, usd - usd0

    def _attempt_over(self, cid: str, stage_no: int) -> None:
        self.db.put(f"base:{cid}:{stage_no}", self._used(cid, stage_no))

    def _refill(self, cid: str) -> None:
        for i in range(1, len(self.cfg.stages) + 1):
            self.db.put(f"tries:{cid}:{i}", 0)
            self.db.put(f"missing:{cid}:{i}", "")
            self._attempt_over(cid, i)

    def _budget_reason(self) -> str:
        tokens, usd = self.spent()
        usd += self.db.get("unreported_usd", 0.0)
        lim = self.cfg.limits
        if lim.global_usd and usd >= lim.global_usd:
            return f"global budget ${lim.global_usd:.2f} reached"
        if lim.global_tokens and tokens >= lim.global_tokens:
            return f"global budget {lim.global_tokens} tokens reached"
        return ""

    def _held(self, h: Host) -> str:
        """Why no model session may start on a machine now, or ""."""
        if reason := self._budget_reason():
            return reason
        return "usage limit; will continue" if time.monotonic() < h.limited_until else ""

    def _busy(self, h: Host) -> int:
        mine = [a for cid, a in self.active.items() if self._host(cid) is h]
        return len(mine) + sum(bool(a.racer and not a.racer.done()) for a in mine)

    def _free(self, h: Host) -> int:
        return 0 if h.down or time.monotonic() < h.limited_until else h.slots - self._busy(h)

    def _pick_host(self, cid: str) -> Host | None:
        """Where a challenge can start now. It stays with its /work, unless that machine is gone."""
        name = self.placed.get(cid)
        if name is not None and not self.hosts[name].down:
            return self.hosts[name] if self._free(self.hosts[name]) > 0 else None
        best = max(self.hosts.values(), key=self._free)
        return best if self._free(best) > 0 else None

    async def _trim(self) -> None:
        """Remove containers of finished challenges, then the oldest idle ones above the limit."""
        idle = [k for k in self.boxes if k not in self.active and k != self._chat_box]
        revoked, self._revoked = self._revoked, set()
        closed = [k for k in idle if self.db.state(k)["status"] not in OPEN or k in revoked]
        kept = [k for k in idle if k not in closed]
        gone = closed + kept[:max(0, len(kept) - IDLE_BOXES)]
        gone += [k for k in self.placed if self._host(k).remote and k not in self.active
                 and (self.db.state(k)["status"] not in OPEN or k in revoked)]
        await asyncio.gather(*(self._drop_box(k) for k in gone), return_exceptions=True)

    def _next(self) -> tuple[str, Host] | None:
        """Best expected value first: cheap stages first, then many solves, then few points."""
        waiting = []
        early_open = False
        for c in self.db.chals():
            st = self.db.state(c.id)
            if st["status"] not in OPEN:
                continue
            nxt = max(1, st["stage"])
            early_open |= nxt < HELD_STAGE
            if c.id not in self.active and (self._listed is None or c.id in self._listed):
                waiting.append((nxt, -(c.solves or 0), c.points, c.id))
        for stage, *_, cid in sorted(waiting):
            if stage >= HELD_STAGE and early_open:
                return None                 # stages 1 and 2 finish everywhere before any stage 3 starts
            if h := self._pick_host(cid):
                return cid, h
        return None

    def _to_learn(self) -> tuple[str, str] | None:
        """The next finished challenge without a lesson, and its key."""
        if not self.memory or not self.cfg.options.memory or not self.ready.is_set() or self._held(self.hosts[""]) \
                or time.monotonic() < self._learn_after:
            return None
        for c in self.db.chals():
            if c.id not in self.active and (won := memory.outcome(self.db, c.id)) is not None:
                if shown := self.db.get(f"lessons:{c.id}", []):         # did they help?
                    self.db.put(f"lessons:{c.id}", [])
                    self.memory.count(shown, won)
                key = f"{self.platform.base_url}|{c.id}"
                if c.id not in self._unlearned and self.memory.needs(key, won):
                    return c.id, key
        return None

    async def _learn_loop(self) -> None:
        while True:
            await asyncio.sleep(LEARN_EVERY)
            if not (job := self._to_learn()):
                continue
            try:
                text = await memory.learn(self.db, *job, self.memory, self.cfg.stages[0], self.make_session, self.server,
                                          self.cfg.prices)
                if text:
                    self.bus.emit("notice", level="info", text=f"learned from {clean(self.db.chal(job[0]).name)[:60]}")
            except memory.Busy:
                self._learn_after = time.monotonic() + LEARN_WAIT
            except Exception as e:              # learning only helps; solving goes on without it
                log.warning("no lesson from %s: %s", job[0], type(e).__name__)
                self._unlearned.add(job[0])
            self.wake.set()

    def _wants_writeup(self, chal: Chal) -> bool:
        return bool(self.cfg.options.writeup and chal.dir
                    and chal.category.lower() not in {c.lower() for c in self.cfg.options.writeup_skip})

    def _to_write(self) -> str | None:
        """The next finished challenge, solved or not, whose writeup is missing or outdated."""
        by_model = self.cfg.options.writeup_ai and not self._held(self.hosts[""]) and time.monotonic() >= self._write_after
        if not self.ready.is_set():
            return None
        for c in self.db.chals():
            if c.id in self.active or c.id in self._unwritten or not self._wants_writeup(c) \
                    or self.db.state(c.id)["status"] not in writeup.ENDED or not self.db.runs(c.id):
                continue
            if writeup.needed(self.writeup(c.id), writeup.state_of(self.db, c.id), by_model and writeup.attempted(self.db, c.id)):
                return c.id
        return None

    async def _write_loop(self) -> None:
        while True:
            if not (cid := self._to_write()):
                await asyncio.sleep(LEARN_EVERY)
                continue
            await asyncio.sleep(0)                      # one after the other, but the rest of the program goes on
            path, by_model = self.writeup(cid), self.cfg.options.writeup_ai and time.monotonic() >= self._write_after
            try:
                model = self.make_session if by_model and not self._held(self.hosts[""]) else None
                if await writeup.write(self.db, cid, path, self.cfg, model, self.server):
                    self.bus.emit("notice", level="info", text=f"writeup of {clean(self.db.chal(cid).name)[:60]} is ready")
                elif model:
                    self._unwritten.add(cid)    # the file has the record; a restart asks the model again
                writeup.index(self.db, self.root / "writeups")
            except memory.Busy:
                self._write_after = time.monotonic() + LEARN_WAIT
            except Exception as e:              # solving goes on without it
                log.warning("no writeup of %s: %s", cid, type(e).__name__)
                self._unwritten.add(cid)
            self.wake.set()

    def _lessons(self, chal: Chal, brief: str) -> str:
        if not self.memory or not self.cfg.options.memory:
            return ""
        found = self.memory.recall(f"{self.platform.base_url}|{chal.id}", chal, brief)
        if found:
            self.db.put(f"lessons:{chal.id}", sorted({*self.db.get(f"lessons:{chal.id}", []), *(s.id for s in found)}))
            self.bus.emit("notice", level="info", text=f"{clean(chal.name)[:40]}: uses what was learned from "
                                                       + ", ".join(s.name[:40] for s in found))
        return memory.present(found)

    async def _schedule_loop(self) -> None:
        while True:
            self.wake.clear()
            await self._trim()
            now = time.monotonic()
            for h in self.hosts.values():
                if h.slots < h.cap and now - h.last_limit > RECOVER_AFTER:
                    h.slots, h.last_limit = h.slots + 1, now
                h.slots = min(h.slots, h.cap)
            stop = self._budget_reason()
            if stop and not self._budget_noticed:
                self.bus.emit("notice", level="warn", text=f"{stop}; no new work, still polling")
            self._budget_noticed = bool(stop)
            blocked = bool(stop) or not self.ready.is_set()
            while not blocked and (pick := self._next()):
                self._launch(*pick)
            limits = [h.limited_until for h in self.hosts.values() if not h.down and now < h.limited_until]
            waiting_on_limit = bool(limits) or not self.ready.is_set()
            if not self.active and not waiting_on_limit and not self._to_learn() and not self._to_write():
                self.idle.set()
            else:
                self.idle.clear()
            try:
                left = min(limits, default=0) - time.monotonic()
                await asyncio.wait_for(self.wake.wait(), min(5, left) if left > 0 else 5)
            except asyncio.TimeoutError:
                pass

    def _launch(self, cid: str, h: Host) -> None:
        stage = max(1, self.db.state(cid)["stage"])
        self._place(cid, h.name)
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
        async with self._box_locks[chal.id]:        # the operator's chat may want it at the same moment
            return await self._open_box(chal, services)

    async def _open_box(self, chal: Chal, services: list[Service]) -> Box:
        a = self.active.get(chal.id)
        if chal.id in self.boxes and a and a.runs:      # a racer shares the running container
            return self.boxes[chal.id]
        work, _ = self._paths(chal.id)
        await asyncio.to_thread(stage_files, chal, work)
        if chal.id in self.boxes and self._scope[chal.id] != services:
            await self._drop_box(chal.id)       # the platform changed the service, or its address moved
        box = self.boxes.pop(chal.id, None)
        if box is None:
            box = self.make_box(chal, work, services)
            self.boxes[chal.id] = box           # registered first, so stop() can clean a half-started one
            self._scope[chal.id] = services
            await box.start()
        self.boxes[chal.id] = box
        return box

    async def _drop_box(self, cid: str) -> None:
        """End a challenge's container. A worker also deletes its copy of /work."""
        h = self._host(cid)
        if h.remote:
            try:
                if not h.down:
                    await h.remote.drop(cid)
            except Exception as e:
                log.warning("%s could not drop %s: %s", h.name, cid, type(e).__name__)
            return self._place(cid, None)
        box = self.boxes.get(cid)
        if box:
            await box.stop()                    # forgotten only afterwards: a cancelled stop is repeated by stop()
            self.boxes.pop(cid, None)

    def _needs_you(self, c: Chal, services: list[Service], rejected: list[str]) -> str:
        text = f"{c.description} {c.connection_info}"
        if c.missing_files:
            return "could not download: " + ", ".join(c.missing_files)[:200]
        if not c.files and not services and (m := _FILE_LINK.search(c.description)):
            return f"the platform attached no file, but the description links to {clean(m[1])[:100]}; press r to try without it"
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
            if a and a.racer:                       # it shares this container, and ends by itself after a solve
                await asyncio.wait({a.racer})
        except BaseException as e:
            a = self.active.get(cid)
            if a and a.racer:
                if not a.racer.cancelling():        # a second cancel would interrupt its own cleanup
                    a.racer.cancel()
                await asyncio.gather(a.racer, return_exceptions=True)
            if isinstance(e, asyncio.CancelledError) and not self._stopping:
                await asyncio.shield(self._drop_box(cid))
            raise
        if self.db.state(cid)["status"] not in OPEN:
            await self._drop_box(cid)

    async def _work_inner(self, cid: str) -> None:
        chal = None
        while chal != (chal := self.db.chal(cid)):      # again if a poll changed it meanwhile
            services, rejected = await asyncio.to_thread(self.parse_services, chal)
        if a := self.active.get(cid):
            a.services = services
        if self._host(cid).remote:
            self._scope[cid] = services
        why = self._needs_you(chal, services, rejected)
        if why and not self.db.get(f"force:{cid}"):
            return self._set(cid, status=Status.NEEDS_YOU, reason=why)
        pattern = flags.derive_pattern("", chal)
        work, evidence = self._paths(cid)
        st = self.db.state(cid)
        if st["stage"] == 0:
            self._set(cid, status=Status.TRIAGE, reason="")
            if remote := self._host(cid).remote:
                res = await remote.triage(chal, services, pattern=pattern)
            else:
                box = await self._box(chal, services)
                res = await triage(chal, box, self.db, evidence_dir=evidence, pattern=pattern, bus=self.bus)
            self.db.put(f"candidates:{cid}", res.candidates)        # all that the gate accepts from triage
            self._set(cid, stage=1, brief=res.brief, flag_re=pattern.pattern)
            if len(res.candidates) == 1:
                g = await self.gate.submit(cid, res.candidates[0], source="triage")
                if g.status in ("correct", "already_solved"):
                    return self._record_solve(cid)
                if g.status == "needs_you":
                    return self._set(cid, status=Status.NEEDS_YOU, reason=g.text)
        for row in self.db.submissions(cid):    # found earlier but never answered: settle it before spending tokens
            if row["status"] in ("pending", "unknown", "queued"):
                if row["status"] != "queued" and self.gate.limited(cid):    # it may have used an attempt already
                    if not await self.gate.is_solved(cid):
                        return self._set(cid, status=Status.NEEDS_YOU, reason=f"no answer for {flags.mask(row['flag'])} and "
                                         "attempts are limited; send it with f, or press r to go on without it")
                g = await self.gate.submit(cid, row["flag"], source=row["source"], checked=True)
                if g.status in ("correct", "already_solved"):
                    return self._record_solve(cid)
                if g.status in ("needs_you", "auth"):
                    return self._set(cid, status=Status.NEEDS_YOU, reason=g.text)
        stage_no = self.db.state(cid)["stage"]
        await self.ready.wait()
        if why := self._held(self._host(cid)):  # another challenge reached the limit during triage
            return self._set(cid, status=Status.WAITING, reason=why)
        self._set(cid, status=Status.SOLVING, reason="")
        await self._apply(cid, stage_no, *await self._stage(cid, stage_no, services))

    async def _stage(self, cid: str, stage_no: int, services: list[Service]) -> tuple[StageRun, StageResult]:
        chal, st = self.db.chal(cid), self.db.state(cid)
        stage = self.cfg.stages[min(stage_no, len(self.cfg.stages)) - 1]
        on_usage, used = lambda tokens, usd: self._budget_reason(), self._attempt_used(cid, stage_no)
        admit = lambda: self._held(self._host(cid))
        if remote := self._host(cid).remote:
            run = remote.make_stage_run(chal, stage, stage_no, services, self.cfg, on_usage, self.ready, used, admit)
        else:
            box = await self._box(chal, services)
            _, evidence = self._paths(cid)
            tools = Tools(chal, box, self.db, self.gate, self.bus, self.cfg, evidence, stage_no,
                          f"{stage.backend}:{stage.model}", self.ready)
            run = StageRun(chal, stage, stage_no, tools, self.server, self.db, self.bus, self.make_session, on_usage,
                           used, admit)
        await self.ready.wait()                 # all of this may have changed during the setup
        if self.db.state(cid)["status"] == Status.SOLVED.value:
            run.tools.solved.set()
        elif why := self._held(self._host(cid)):
            return run, StageResult("held", reason=why)
        a = self.active.get(cid)
        if a:
            a.runs.append(run)
        self.bus.emit("chal", cid, status=Status.SOLVING.value, stage=stage_no, model=stage.model,
                      backend=stage.backend)
        wrong = [r["flag"] for r in self.db.submissions(cid) if r["status"] == "wrong"]
        msg = prompts.first_message(chal, st["brief"], services, prompts.flag_format(flags.derive_pattern("", chal)),
                                    st["note"], wrong, self.db.get(f"hints:{cid}", []), self._lessons(chal, st["brief"]))
        try:
            return run, await run.run(msg)
        finally:
            if a and run in a.runs:
                a.runs.remove(run)
            self.bus.emit("stage_end", cid, stage=stage_no)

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
            self._limit(res, self._host(cid))
            self._set(cid, status=Status.WAITING, reason="usage limit; will continue")
        elif res.outcome == "error":
            h = self._host(cid)
            if h.remote:
                await self._check(h)
            if h.down:                              # not the challenge's fault; it continues on another machine
                self._set(cid, status=Status.WAITING, reason=f"lost {h.name}: {res.reason}"[:300])
            else:
                self._backend_error(cid, res.reason)
        elif res.outcome == "held" or res.reason.startswith("global budget"):
            self._set(cid, status=Status.WAITING, reason=res.reason)
        else:
            self._errors.pop(cid, None)
            with self.db.atomic():                  # a crash in between would grant the same stage its caps again
                self._attempt_over(cid, stage_no)
                tries = self.db.get(f"tries:{cid}:{stage_no}", 0) + 1
                self.db.put(f"tries:{cid}:{stage_no}", tries)
                missing = res.reason.removeprefix("missing: ") if res.reason.startswith("missing: ") else ""
                self.db.put(f"missing:{cid}:{stage_no}", missing)
                earlier = [self.db.get(f"missing:{cid}:{i}", "") for i in range(1, stage_no)]
                if tries <= run.stage.retries:
                    self._set(cid, status=Status.WAITING, reason=res.reason)
                elif stage_no >= len(self.cfg.stages):
                    self._park(cid, res.reason)
                elif _corroborated(missing, earlier):       # two models agree; r asks the next one
                    self._set(cid, status=Status.NEEDS_YOU, stage=stage_no + 1, reason=res.reason)
                else:
                    self._set(cid, status=Status.WAITING, stage=stage_no + 1, reason=res.reason)

    def _park(self, cid: str, reason: str) -> None:
        if any(r["status"] == "unproven" for r in self.db.submissions(cid)):
            self._set(cid, status=Status.NEEDS_YOU,
                      reason="a model proposed a flag that no command printed; check it, then submit it with f")
        else:
            self._set(cid, status=Status.PARKED, reason=reason)

    def _limit(self, res: StageResult, h: Host) -> None:
        """Each machine has its own login, so a limit slows down only that machine."""
        h.limit_hits += 1
        h.last_limit = time.monotonic()
        wait = LIMIT_WAIT[min(h.limit_hits, len(LIMIT_WAIT)) - 1]
        if res.resets_at:
            wait = min(max(wait, res.resets_at - time.time() + 5), 6 * 3600)
        h.limited_until = max(h.limited_until, time.monotonic() + wait)
        h.slots = max(1, h.slots // 2)
        self.bus.emit("notice", level="warn", text=f"model usage limit{' on ' + h.name if h.name else ''}; "
                                                   f"waiting {int(wait)}s, then {h.slots} at once")

    def _backend_error(self, cid: str, reason: str) -> None:
        n = self._errors[cid] = self._errors.get(cid, 0) + 1
        if n >= ERROR_LIMIT:
            self._set(cid, status=Status.PARKED, reason=f"backend error: {reason}"[:300])
        else:
            h = self._host(cid)
            h.limited_until = max(h.limited_until, time.monotonic() + ERROR_WAIT * n)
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
        won = next((r for r in self.db.submissions(cid) if r["status"] == "correct"), None)
        if won is None:                             # a teammate was first, or the answer to our flag was lost
            return self._set(cid, reason="solved on the platform; no flag of ours was confirmed")
        flag, source = won["flag"], won["source"]
        backend, _, model = source.partition(":")   # "claude:<model>", "triage" or "operator"
        model = model or backend
        rows = self.db.usage(cid)
        tokens = sum(r["input"] + r["cache_write"] + r["cache_read"] + r["output"] for r in rows)
        append_private(self.root / "flags.json", {"id": cid, "challenge": chal.name, "category": chal.category,
                                                  "flag": flag, "model": model, "backend": backend, "tokens": tokens})
        if self._wants_writeup(chal) and writeup.needed(self.writeup(cid), state := writeup.state_of(self.db, cid), False):
            writeup.save(self.writeup(cid), writeup.build(self.db, cid), state)     # at once; _write_loop explains it later
        self._emit_status(cid)

    def writeup(self, cid: str) -> Path | None:
        """writeups/<category>/<challenge>.md, named like the challenge's own folder."""
        c = self.db.chal(cid)
        return writeup.path_of(self.root / "writeups", c) if c and c.dir else None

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
        if self._listed is not None and cid not in self._listed:
            return "the platform no longer lists this challenge"
        self._errors.pop(cid, None)
        self.db.put(f"force:{cid}", True)
        for row in self.db.submissions(cid):    # go on without these: they no longer hold the other candidates
            if row["status"] in UNCERTAIN and self.gate.limited(cid):
                self.db.put_submission(cid, row["flag"], ABANDONED)
        self._refill(cid)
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
        h = self._host(cid)
        if self.paused() or (why := self._held(h)):
            return "paused" if self.paused() else why
        if self._busy(h) >= h.slots:
            return "no free slot"
        a.racer = asyncio.create_task(self._race(cid, a.stage + 1), name=f"race-{cid}")
        return f"racing {self.cfg.stages[a.stage].model}"

    async def _race(self, cid: str, stage_no: int) -> None:
        chal = self.db.chal(cid)
        services, _ = await asyncio.to_thread(self.parse_services, chal)
        a = self.active.get(cid)
        if not a or a.services != services:         # it would share a container with another scope
            return self.bus.emit("notice", level="warn", text=f"{chal.name}: not raced, its service address changed")
        run, res = await self._stage(cid, stage_no, services)
        if res.outcome == "solved":
            self._record_solve(cid)
        elif res.outcome == "limited":
            self._limit(res, self._host(cid))
        elif res.outcome == "failed":
            self._attempt_over(cid, stage_no)
        else:                                       # the main session goes on, so the status stays its own
            self.bus.emit("notice", level="warn", text=f"{chal.name}: the raced model stopped: "
                                                       f"{res.reason or res.outcome}"[:300])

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

    async def tool(self, cid: str, name: str, args: dict) -> str | bytes:
        """`run` or `view` for the operator's chat, in the challenge's own container and under its rules. Beside a running
        solver it shares that container; otherwise one is started, and kept until the chat turns to another challenge."""
        if self._host(cid).remote:
            return "this challenge is being solved on another machine; its container cannot be used from here"
        chal = self.db.chal(cid)
        services, _ = await asyncio.to_thread(self.parse_services, chal)
        if (old := self._chat_box) not in ("", cid) and old not in self.active:
            await self._drop_box(old)
        self._chat_box = cid
        a = self.active.get(cid)
        async with self._box_locks[cid]:            # a solver may be starting it right now
            box = self.boxes.get(cid) if a else None    # never restart what a solver is using
        if a and box is None:
            return "its container is just starting; try again in a few seconds"
        box = box or await self._box(chal, services)
        tools = Tools(chal, box, self.db, self.gate, self.bus, self.cfg, self._paths(cid)[1], 0, "chat")
        return await tools(name, args)

    async def set_config(self, cfg: PlayConfig) -> None:
        cfg.validate()
        self.cfg = cfg
        self.governor.slots = min(self.governor.slots, cfg.limits.auto_max)
        here = self.governor.slots if self.meter and cfg.limits.auto else cfg.limits.concurrency
        for name, cap in [("", here), *((m.name, m.concurrency) for m in cfg.machines)]:
            if h := self.hosts.get(name):       # machines added now are used from the next start
                h.wanted = cap
                h.resize()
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
