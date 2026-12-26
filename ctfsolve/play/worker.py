"""Work on one challenge: triage, then one model stage at a time in the same container.

The stage caps are enforced here, not by the model: when a cap is reached the tools stop executing and ask for the
handoff note instead, so the note is written from a cached prefix and works the same for every backend.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import fcntl
import hashlib
import inspect
import json
import os
import secrets
import shlex
import stat
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import prompts
from .backends import Done, Failed, RateLimited, Session, Turn
from .box import write_reserved
from .bus import Bus
from .config import PlayConfig, Stage
from .db import DB
from .mcp import ToolServer
from .prices import cost_usd, price
from .shape import clean, shape
from .types import Box, Chal

SAME_COMMAND_LIMIT = 3
IDLE_TURN_LIMIT = 5
UNPROVEN_LIMIT = 3              # flags sent without evidence before a stage ends
NOTE_CHARS = 1600               # about 400 tokens
NOTE_TIMEOUT = 90
NUDGES = 1
PART = ".part-"
LATE_USAGE_WAIT = 60           # for backends that report tokens only once the message is finished


@dataclass(frozen=True)
class StageResult:
    outcome: str                # solved | failed | refused | limited | error | stopped | needs_you | held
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


def open_plain(path: Path) -> int:
    """Open a regular file, refusing a link anywhere in its path: one could name any file of this machine."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            fd, old = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd), fd
            os.close(old)
        found = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"{path.name} is reached through a link") from None
        raise
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(found).st_mode):
        os.close(found)
        raise ValueError(f"{path.name} is not a regular file")
    return found


def stage_files(chal: Chal, work: Path) -> None:
    """Copy attachments to /work: all of them at first, later only new ones. What the solver changed stays. A file
    appears under its name only when it is complete."""
    # A cancelled session does not stop its copying thread, not even once another process resumes the run.
    with open(work.with_name(work.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _stage_files(chal, work)


def _stage_files(chal: Chal, work: Path) -> None:
    for src in chal.files:
        os.close(open_plain(src))
    listing = work.with_name(work.name + ".files")      # next to /work, where the container cannot write
    state = json.loads(listing.read_text()) if work.exists() and listing.exists() else {}
    if isinstance(state, list):             # written by an earlier version
        state = {"done": state}
    done = state.get("done", [])
    work.mkdir(parents=True, exist_ok=True, mode=0o755)

    def save(copying: dict | None = None) -> None:
        tmp = listing.with_name(listing.name + ".tmp")
        tmp.write_text(json.dumps({"done": done, "copying": copying}))
        os.replace(tmp, listing)

    root = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if left := state.get("copying"):    # interrupted: the file is either complete under its name or not there
            if left["name"] and _inode(left["name"], root) == left["inode"]:
                done.append(left["key"])
            with suppress(OSError):
                os.unlink(left["part"], dir_fd=root)
            save()
        for src in chal.files:
            with os.fdopen(open_plain(src), "rb") as f:
                st = os.fstat(f.fileno())
                key = [str(src), st.st_size, st.st_mtime_ns]
                if key not in done:
                    _copy(f, src.name, root, lambda **step: save({"key": key, **step}))
                    done.append(key)
                    save()
    finally:
        os.close(root)


def _inode(name: str, root: int) -> int | None:
    try:
        return os.stat(name, dir_fd=root, follow_symlinks=False).st_ino
    except OSError:
        return None


def _copy(f, wanted: str, root: int, note: Callable) -> None:
    """`note` records each step before it happens, so that a killed copy can be told from a file of the solver."""
    part = PART + secrets.token_hex(8)
    note(part=part, name="", inode=0)
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755, dir_fd=root)
        with os.fdopen(fd, "wb") as out:
            inode = os.fstat(fd).st_ino
            while data := f.read(1 << 20):
                write_reserved(out, data)
        n, name = 0, wanted
        while True:
            note(part=part, name=name, inode=inode)
            try:
                return os.link(part, name, src_dir_fd=root, dst_dir_fd=root, follow_symlinks=False)
            except FileExistsError:
                n += 1
                name = f"{n}_{wanted}"
    finally:
        with suppress(FileNotFoundError):
            os.unlink(part, dir_fd=root)


VIEW_BYTES = 1_000_000
VIEW = """import base64, io, sys
from PIL import Image
im = Image.open(sys.argv[1])
im = im.convert("RGBA")
im.thumbnail((1024, 1024))
page = Image.new("RGB", im.size, "white")
page.paste(im, mask=im.getchannel("A"))
out = io.BytesIO()
page.save(out, "JPEG", quality=85)
print(base64.b64encode(out.getvalue()).decode())"""


class Tools:
    """The `run`, `view` and `submit` tools for one stage, with loop detection and the stage caps."""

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
        self._idle = self._unproven = 0
        self._last_word = False     # the one submission after a cap was used

    def end(self, reason: str) -> None:
        self.stop_reason = self.stop_reason or reason

    def turn_done(self) -> None:
        """Called after each model turn: counts turns that taught us nothing."""
        self._idle = 0 if self._news else self._idle + 1
        self._news = False
        if self._idle >= IDLE_TURN_LIMIT:
            self.end(f"no new information in {IDLE_TURN_LIMIT} turns")

    async def __call__(self, name: str, args: dict) -> str | bytes:
        if self.ready:
            await self.ready.wait()
        if self.solved.is_set():
            return "Solved. Stop."
        if name == "submit":
            # The last command before a cap often printed the flag, so one submission is still allowed.
            if self.needs_you or self._last_word:
                return prompts.HANDOFF
            self._last_word = bool(self.stop_reason)
            return await self._submit(str(args.get("flag", "")))
        if name not in ("run", "view"):
            return "unknown tool"
        if self.stop_reason:
            return prompts.HANDOFF
        if name == "view":
            return await self._view(str(args.get("path", "")))
        return await self._run(str(args.get("cmd", "")), args.get("timeout"))

    async def _view(self, path: str) -> str | bytes:
        """The container scales and encodes the picture; the host only passes on what looks like a small JPEG."""
        self.bus.emit("chal", self.chal.id, action=clean(f"looks at {path}").replace("\n", " ")[:80])
        res = await self.box.exec(f"python3 -I -c {shlex.quote(VIEW)} {shlex.quote(path)}", 30)
        try:
            data = base64.b64decode(res.output.strip(), validate=True) if not res.exit_code else b""
        except ValueError:
            data = b""
        if not data.startswith(b"\xff\xd8\xff") or len(data) > VIEW_BYTES:
            return "cannot show it: " + shape(res.output[-300:], 300, "")
        if (digest := hashlib.sha256(data).digest()) not in self._outputs:
            self._outputs.add(digest)
            self._news = True
        return data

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
        n = self.db.next_run(self.chal.id)
        path = self.evidence / f"{n}.txt"
        self.db.start_run(self.chal.id, n, self.stage_no, cmd, path)
        res = await self.box.exec(cmd, seconds)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(res.output)
        self.db.end_run(self.chal.id, n, res.exit_code)
        with suppress(OSError):             # the container replaced /work/out; it only loses its own copy
            safe_write(self.box.work, f"{n}.txt", res.output)
        digest = hashlib.sha256(res.output).digest()
        if res.output and digest not in self._outputs:
            self._outputs.add(digest)
            self._news = True
        text = shape(res.output, lim.output_chars, f"/work/out/{n}.txt")
        self.bus.emit("run", self.chal.id, stage=self.stage_no, cmd=clean(cmd), exit_code=res.exit_code,
                      chars=len(res.output), preview=text[:600])
        if res.timed_out:
            text += f"\n[killed after {seconds}s]"
        elif res.exit_code:
            text += f"\n[exit {res.exit_code}]"
        return text

    async def _submit(self, flag: str) -> str:
        res = await self.gate.submit(self.chal.id, flag, source=self.source)
        if res.status in ("correct", "already_solved"):
            self.solved.set()
        elif res.status in ("needs_you", "auth"):
            self.needs_you = self.db.state(self.chal.id)["reason"] or "the platform login expired; press r after fixing it"
            self.end("needs you")
        elif res.status == "no_evidence":
            self._unproven += 1
            if self._unproven >= UNPROVEN_LIMIT:
                self.end(f"{UNPROVEN_LIMIT} submissions without evidence")
                return prompts.HANDOFF
        return res.text


class StageRun:
    """One model session on one challenge."""

    def __init__(self, chal: Chal, stage: Stage, stage_no: int, tools: Tools, server: ToolServer, db: DB, bus: Bus,
                 make_session: Callable[[Stage, str, str], Session], on_usage: Callable[[int, float], str],
                 used: tuple[int, float] = (0, 0.0), admit: Callable = lambda: "",
                 spent: Callable | None = None):
        self.chal, self.stage, self.stage_no, self.tools = chal, stage, stage_no, tools
        self.spent = spent or (lambda: on_usage(0, 0.0))    # why a running session must end now, or ""; plain or async
        self.admit = admit                  # why no request may start now, or ""; plain or async
        self.held = ""                      # what it said when it stopped a request of this session
        self.hints: set[asyncio.Task] = set()
        self.unpriced = False
        self.server, self.db, self.bus, self.make_session = server, db, bus, make_session
        self.on_usage = on_usage            # (tokens, usd) -> reason to stop, or ""
        self.session: Session | None = None
        self.turns, self.cost = used        # already spent on this attempt before an interruption
        self.unreported = False             # requests were made whose tokens we have not been told
        self.ref = f"{chal.id}/{stage_no}/{secrets.token_hex(8)}"
        self.last_text = ""

    async def hint(self, text: str) -> bool:
        """Every hint can start one more paid request, so a paused run delivers it when it goes on."""
        if self.session is None or self.tools.stop_reason:
            return False
        if self.tools.ready and not self.tools.ready.is_set():
            task = asyncio.create_task(self._deliver(text))
            self.hints.add(task)
            task.add_done_callback(self.hints.discard)
            return True
        return await self._deliver(text)

    async def _deliver(self, text: str) -> bool:
        if await self._admission() or self.session is None or self.tools.stop_reason:
            return False
        await self.session.send(prompts.operator_hint(text))
        return True

    async def _admission(self, ask: Callable | None = None) -> str:
        """Waits while the run is paused; then why nothing may start (or what `ask` says), or ""."""
        ready = self.tools.ready
        while True:
            if ready:
                await ready.wait()
            why = (ask or self.admit)()
            if inspect.isawaitable(why):
                why = await why
            if why or not ready or ready.is_set():
                return why

    async def _may_send(self) -> bool:
        """Asked by sessions that start one process per message, also for a hint that waited for the last answer."""
        if self.tools.stop_reason:
            return False
        self.held = await self._admission()
        if self.held or self.tools.stop_reason:
            return False
        return self._owe(True) if getattr(self.session, "late_usage", False) else True

    async def run(self, first_message: str) -> StageResult:
        if self.tools.solved.is_set():
            return StageResult("solved")
        self._check_caps(0)
        if self.tools.stop_reason:
            return self._failed()
        key, url = self.server.register(self._tool)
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
            ends = (solved, talk, *self.hints)
            for t in ends:
                t.cancel()
            await asyncio.gather(*ends, return_exceptions=True)
            await self.server.unregister(key)
            session, self.session = self.session, None
            await session.close()
            self.db.settle(self.ref)

    async def _tool(self, name: str, args: dict) -> str | bytes:
        """The reply makes the model go on, so it waits for the end of a pause and heeds a budget that others used up."""
        text = await self.tools(name, args)
        if not self.tools.solved.is_set() and (stop := await self._admission(self.spent)):
            self.tools.end(stop)
            return f"{text}\n{prompts.HANDOFF}" if isinstance(text, str) else prompts.HANDOFF
        return text

    def _owe(self, on: bool) -> bool:
        """Keep the global budget honest, even after a crash: until told, assume the rest of the stage gets spent.
        False if nothing is left to reserve, so that no request may start."""
        left = max(0.0, self.stage.budget_usd - self.cost)
        self.unreported = on
        self.db.reserve(self.ref, left if on else 0)
        return left > 0 or not self.stage.budget_usd

    async def _talk(self, first_message: str) -> StageResult:
        self.session.sending = self._may_send
        if why := await self._admission():
            return StageResult("held", reason=why)
        self._owe(getattr(self.session, "late_usage", False))
        await self.session.start(first_message)
        if self.held:
            return StageResult("held", reason=self.held)
        if self.tools.stop_reason:
            return self._failed()
        nudges = NUDGES
        asked_at, last_turn = None, 0       # when the handoff note was requested, and how long it may take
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
                if self.unpriced:           # every further turn would cost an unknown amount
                    return self._failed()
                if self.tools.stop_reason and asked_at is None:
                    asked_at, last_turn = time.monotonic(), self.turns + 2
                if asked_at and self.turns >= last_turn:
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
                if self.held:
                    return StageResult("held", self.note(), self.held)
                if m := prompts.MISSING.match(ev.text):
                    self.tools.end("missing: " + clean(m[1])[:200])
                    return self._failed()
                if nudges == 0 or not ev.text:
                    self.tools.end("gave up")
                    return self._failed()
                nudges -= 1
                if why := await self._admission():
                    return StageResult("held", self.note(), why)
                self._owe(getattr(self.session, "late_usage", False))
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
        cost = cost_usd(t.model, u, self.tools.cfg.prices, s.model)
        self.cost += cost
        with self.db.atomic():              # a crash must not lose both the reservation and what replaces it
            if getattr(self.session, "late_usage", False):
                self._owe(u.total == 0)
            if t.estimated:
                self.db.put("estimated_output", self.db.get("estimated_output", 0) + t.estimated)
            self.db.add_usage(self.chal.id, self.stage_no, s.backend, t.model, turns=1, input=u.input,
                              cache_write=u.cache_write, cache_read=u.cache_read, output=u.output, cost=cost)
        if price(t.model, self.tools.cfg.prices) is None:
            self.tools.needs_you = (f"the CLI used {clean(t.model)[:60]}, which has no price; add it to [prices] in "
                                    "config.toml and press r")
            self.tools.end("model without a price")
            self.unpriced = True
        self.bus.emit("usage", self.chal.id, model=t.model, stage=self.stage_no, input=u.input,
                      cache_write=u.cache_write, cache_read=u.cache_read, output=u.output, cost=cost)
        # Counted in the database: a racing session adds to the same total.
        self.bus.emit("chal", self.chal.id, turns=sum(r["turns"] for r in self.db.usage(self.chal.id)))
        if t.text.strip():
            self.last_text = t.text
            self.bus.emit("log", self.chal.id, stage=self.stage_no, text=clean(t.text).strip()[:1000])
        self.tools.turn_done()
        self._check_caps(u.context)
        stop = self.on_usage(u.total, cost)
        if stop:
            self.tools.end(stop)

    def _check_caps(self, context: int) -> None:
        s = self.stage
        if self.turns >= s.max_turns:
            self.tools.end(f"turn cap {s.max_turns}")
        elif s.budget_usd and self.cost >= s.budget_usd * 0.9:       # leave room for the handoff note
            self.tools.end(f"budget cap ${s.budget_usd:.2f}")
        elif context >= s.max_context:
            self.tools.end(f"context cap {s.max_context}")
