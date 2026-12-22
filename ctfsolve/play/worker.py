"""Work on one challenge: triage, then one model stage at a time in the same container.

The stage caps are enforced here, not by the model: when a cap is reached the tools stop executing and ask for the
handoff note instead, so the note is written from a cached prefix and works the same for every backend.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import prompts
from .backends import Done, Failed, RateLimited, Session, Turn
from .bus import Bus
from .config import PlayConfig, Stage
from .db import DB
from .mcp import ToolServer
from .prices import cost_usd
from .shape import clean, shape
from .types import Box, Chal

SAME_COMMAND_LIMIT = 3
IDLE_TURN_LIMIT = 5
NOTE_CHARS = 1600               # about 400 tokens
NOTE_TIMEOUT = 90
NUDGES = 1
LATE_USAGE_WAIT = 60           # for backends that report tokens only once the message is finished


@dataclass(frozen=True)
class StageResult:
    outcome: str                # solved | failed | refused | limited | error | stopped | needs_you
    note: str = ""
    reason: str = ""
    resets_at: float | None = None


def safe_write(work: Path, name: str, data: bytes) -> None:
    """Write /work/out/<name> from the host. The container owns /work, so never follow its symlinks."""
    root = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir("out", 0o755, dir_fd=root)
        except FileExistsError:
            pass
        out = os.open("out", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            try:
                os.unlink(name, dir_fd=out)
            except FileNotFoundError:
                pass
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=out)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        finally:
            os.close(out)
    finally:
        os.close(root)


def stage_files(chal: Chal, work: Path) -> None:
    """Copy attachments to /work: all of them at first, later only new ones. What the solver changed stays."""
    for src in chal.files:
        if src.resolve() != src:            # a link in the download folder could name any file of this machine
            raise ValueError(f"attachment {src.name} is reached through a link")
    listing = work.with_name(work.name + ".files")      # next to /work, where the container cannot write
    done = json.loads(listing.read_text()) if work.exists() and listing.exists() else []
    work.mkdir(parents=True, exist_ok=True, mode=0o755)
    root = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for src in chal.files:
            st = src.stat()
            key = [str(src), st.st_size, st.st_mtime_ns]
            if key in done:
                continue
            n, name = 0, src.name
            while True:
                try:
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755, dir_fd=root)
                    break
                except FileExistsError:
                    n += 1
                    name = f"{n}_{src.name}"
            with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
                shutil.copyfileobj(f, out, 1 << 20)
            done.append(key)
            listing.write_text(json.dumps(done))
    finally:
        os.close(root)


class Tools:
    """The `run` and `submit` tools for one stage, with loop detection and the stage caps."""

    def __init__(self, chal: Chal, box: Box, db: DB, gate, bus: Bus, cfg: PlayConfig, evidence: Path,
                 stage_no: int, source: str, ready: asyncio.Event | None = None):
        self.ready = ready          # cleared while the operator has paused the run
        self.chal, self.box, self.db, self.gate, self.bus, self.cfg = chal, box, db, gate, bus, cfg
        self.evidence, self.stage_no, self.source = evidence, stage_no, source
        self.stop_reason = ""       # set once a cap is reached; tools then refuse further work
        self.solved = asyncio.Event()
        self.needs_you = ""
        self._last = ("", 0)
        self._outputs = {hashlib.sha256(Path(r["evidence"]).read_bytes()).digest()
                         for r in db.runs(chal.id) if Path(r["evidence"]).exists()}
        self._news = False
        self._idle = 0
        self._number = asyncio.Lock()

    def end(self, reason: str) -> None:
        self.stop_reason = self.stop_reason or reason

    def turn_done(self) -> None:
        """Called after each model turn: counts turns that taught us nothing."""
        self._idle = 0 if self._news else self._idle + 1
        self._news = False
        if self._idle >= IDLE_TURN_LIMIT:
            self.end(f"no new information in {IDLE_TURN_LIMIT} turns")

    async def __call__(self, name: str, args: dict) -> str:
        if self.ready:
            await self.ready.wait()
        if self.solved.is_set():
            return "Solved. Stop."
        if name == "submit":
            return await self._submit(str(args.get("flag", "")))
        if name != "run":
            return "unknown tool"
        if self.stop_reason:
            return prompts.HANDOFF
        return await self._run(str(args.get("cmd", "")), args.get("timeout"))

    async def _run(self, cmd: str, timeout) -> str:
        if not cmd.strip():
            return "empty command"
        last, count = self._last
        self._last = (cmd, count + 1 if cmd == last else 1)
        if self._last[1] >= SAME_COMMAND_LIMIT:
            self.end(f"same command {SAME_COMMAND_LIMIT} times")
            return prompts.HANDOFF
        lim = self.cfg.limits
        try:
            seconds = max(1, min(int(timeout or lim.run_timeout), lim.max_run_timeout))
        except (TypeError, ValueError):
            seconds = lim.run_timeout
        self.bus.emit("chal", self.chal.id, action=clean(cmd).replace("\n", " ")[:80])
        res = await self.box.exec(cmd, seconds)
        n = await self._record(cmd, res.exit_code, res.output)
        digest = hashlib.sha256(res.output).digest()
        if res.output and digest not in self._outputs:
            self._outputs.add(digest)
            self._news = True
        text = shape(res.output, lim.output_chars, f"/work/out/{n}.txt")
        self.bus.emit("run", self.chal.id, cmd=clean(cmd), exit_code=res.exit_code, chars=len(res.output),
                      preview=text[:600])
        if res.timed_out:
            text += f"\n[killed after {seconds}s]"
        elif res.exit_code:
            text += f"\n[exit {res.exit_code}]"
        return text

    async def _record(self, cmd: str, code: int, output: bytes) -> int:
        async with self._number:            # parallel runs must not share a number
            n = self.db.next_run(self.chal.id)
            path = self.evidence / f"{n}.txt"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(output)
            self.db.add_run(self.chal.id, n, self.stage_no, cmd, code, path)
        try:
            safe_write(self.box.work, f"{n}.txt", output)
        except OSError:                     # the container replaced /work/out; it only loses its own copy
            pass
        return n

    async def _submit(self, flag: str) -> str:
        res = await self.gate.submit(self.chal.id, flag, source=self.source)
        if res.status in ("correct", "already_solved"):
            self.solved.set()
        elif res.status in ("needs_you", "auth"):
            self.needs_you = self.db.state(self.chal.id)["reason"] or "the platform login expired; press r after fixing it"
            self.end("needs you")
        return res.text


class StageRun:
    """One model session on one challenge."""

    def __init__(self, chal: Chal, stage: Stage, stage_no: int, tools: Tools, server: ToolServer, db: DB, bus: Bus,
                 make_session: Callable[[Stage, str, str], Session], on_usage: Callable[[int, float], str],
                 used: tuple[int, float] = (0, 0.0)):
        self.chal, self.stage, self.stage_no, self.tools = chal, stage, stage_no, tools
        self.server, self.db, self.bus, self.make_session = server, db, bus, make_session
        self.on_usage = on_usage            # (tokens, usd) -> reason to stop, or ""
        self.session: Session | None = None
        self.turns, self.cost = used        # already spent on this attempt before an interruption
        self.total_turns = sum(r["turns"] for r in db.usage(chal.id))
        self.unreported = False             # requests were made whose tokens we have not been told
        self.last_text = ""

    async def hint(self, text: str) -> bool:
        if self.session is None or self.tools.stop_reason:
            return False
        await self.session.send(prompts.operator_hint(text))
        return True

    async def run(self, first_message: str) -> StageResult:
        if self.tools.solved.is_set():
            return StageResult("solved")
        self._check_caps(0)
        if self.tools.stop_reason:
            return self._failed()
        key, url = self.server.register(self.tools)
        self.session = self.make_session(self.stage, prompts.SYSTEM, url)
        solved = asyncio.create_task(self.tools.solved.wait())
        talk = asyncio.create_task(self._talk(first_message))
        try:
            await asyncio.wait({solved, talk}, return_when=asyncio.FIRST_COMPLETED)
            if self.tools.solved.is_set() and self.unreported:
                await asyncio.wait({talk}, timeout=LATE_USAGE_WAIT)
            if self.tools.solved.is_set():
                return StageResult("solved")
            return talk.result()
        finally:
            for t in (solved, talk):
                t.cancel()
            await asyncio.gather(solved, talk, return_exceptions=True)
            await self.server.unregister(key)
            session, self.session = self.session, None
            await session.close()
            if self.unreported:             # keep the global budget honest: assume the rest of the stage was spent
                self.db.put("unreported_usd", self.db.get("unreported_usd", 0.0)
                            + max(0.0, self.stage.budget_usd - self.cost))

    async def _talk(self, first_message: str) -> StageResult:
        self.unreported = getattr(self.session, "late_usage", False)
        await self.session.start(first_message)
        nudges = NUDGES
        asked_at = None                     # when the handoff note was requested
        events = self.session.events().__aiter__()
        while True:
            left = None if asked_at is None else max(0.1, asked_at + NOTE_TIMEOUT - time.monotonic())
            try:
                ev = await asyncio.wait_for(events.__anext__(), left)
            except asyncio.TimeoutError:
                return self._failed()
            except StopAsyncIteration:
                return StageResult("error", self.note(), "session ended")
            if isinstance(ev, Turn):
                self._account(ev)
                if self.tools.stop_reason and asked_at is None:
                    asked_at = time.monotonic()
                if self.turns >= self.stage.max_turns + 2:
                    return self._failed()
            elif isinstance(ev, Done):
                if self.tools.solved.is_set():
                    return StageResult("solved")
                if ev.refused:
                    return StageResult("refused", self.note(), "the model declined this challenge")
                if ev.text:
                    self.last_text = ev.text
                if self.tools.stop_reason:
                    return self._failed()
                if nudges == 0 or not ev.text:
                    self.tools.end("gave up")
                    return self._failed()
                nudges -= 1
                self.unreported = getattr(self.session, "late_usage", False)
                await self.session.send(prompts.NUDGE)
            elif isinstance(ev, RateLimited):
                return StageResult("limited", self.note(), ev.text or "usage limit", ev.resets_at)
            elif isinstance(ev, Failed):
                return StageResult("error", self.note(), clean(ev.text))

    def _failed(self) -> StageResult:
        if self.tools.needs_you:
            return StageResult("needs_you", self.note(), self.tools.needs_you)
        return StageResult("failed", self.note(), self.tools.stop_reason or "stage caps reached")

    def note(self) -> str:
        return clean(self.last_text).strip()[:NOTE_CHARS]

    def _account(self, t: Turn) -> None:
        u, s = t.usage, self.stage
        self.turns += 1
        self.total_turns += 1
        if getattr(self.session, "late_usage", False):
            self.unreported = u.total == 0
        cost = cost_usd(t.model, u, self.tools.cfg.prices)
        self.cost += cost
        self.db.add_usage(self.chal.id, self.stage_no, s.backend, t.model, turns=1, input=u.input,
                          cache_write=u.cache_write, cache_read=u.cache_read, output=u.output, cost=cost)
        self.bus.emit("usage", self.chal.id, model=t.model, stage=self.stage_no, input=u.input,
                      cache_write=u.cache_write, cache_read=u.cache_read, output=u.output, cost=cost)
        self.bus.emit("chal", self.chal.id, turns=self.total_turns)
        if t.text.strip():
            self.last_text = t.text
            self.bus.emit("log", self.chal.id, text=clean(t.text).strip()[:1000])
        self.tools.turn_done()
        self._check_caps(u.context)
        stop = self.on_usage(u.total, cost)
        if stop:
            self.tools.end(stop)

    def _check_caps(self, context: int) -> None:
        s = self.stage
        if self.turns >= s.max_turns:
            self.tools.end(f"turn cap {s.max_turns}")
        elif self.cost >= s.budget_usd * 0.9:       # leave room for the handoff note
            self.tools.end(f"budget cap ${s.budget_usd:.2f}")
        elif context >= s.max_context:
            self.tools.end(f"context cap {s.max_context}")
