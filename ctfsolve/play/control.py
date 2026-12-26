"""What the UI needs from the scheduler, and the login details it hands over."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .bus import Bus
from .config import PlayConfig
from .db import DB


class ConnectError(Exception):
    """Login or setup failed. The message is shown to the operator, so it must not contain secrets."""


def start_time(text: str, now: datetime | None = None) -> float | None:
    """10:30, 10:30 pm or 2026-12-27 10:30, local time. None if empty, 0 if it has begun."""
    text, now = " ".join(text.split()).upper(), now or datetime.now()
    if text in ("", "NOW"):
        return 0.0 if text else None
    for form in (day + clock for day in ("%Y-%m-%d ", "") for clock in ("%H:%M", "%I:%M %p", "%I:%M%p")):
        try:
            at = datetime.strptime(text, form)
        except ValueError:
            continue
        if "%Y" not in form:
            at = datetime.combine(now.date(), at.time())
            if now - at > timedelta(hours=12):          # 09:00 typed in the evening means tomorrow
                at += timedelta(days=1)
        return at.timestamp() if at > now else 0.0
    raise ValueError("Start time: write 10:30 or 2026-12-27 10:30, or leave it empty")


def wave_times(text: str, now: datetime | None = None) -> list[float]:
    """Times separated by commas, like start_time(). A time of day that has passed means tomorrow."""
    now, out = now or datetime.now(), set()
    for part in filter(None, (p.strip() for p in text.split(","))):
        try:
            at = start_time(part, now) or start_time(f"{now + timedelta(days=1):%Y-%m-%d} {part}", now)
        except ValueError:
            raise ValueError(f"Cannot use {part[:20]!r}: write future times like 14:00, 18:30 or 2026-12-27 10:00") from None
        out.add(at)
    return sorted(out)


@dataclass
class ConnectInfo:
    url: str = ""
    token: str = field(default="", repr=False)       # used instead of the password when both are given
    username: str = ""
    password: str = field(default="", repr=False)
    rules_ok: bool = False                           # operator confirmed that the event allows AI agents
    start: str = ""                                  # when the event begins, see start_time()
    saved: str = ""                                  # what the event folder already holds, shown at the login

    def problem(self) -> str | None:
        """Why these details cannot be used yet, or None when they are complete."""
        try:
            u = urlsplit(self.url)
            ok = u.scheme in ("http", "https") and bool(u.hostname) and u.port != 0
        except ValueError:
            ok = False
        if not ok:
            return "Enter the event URL, starting with http:// or https://"
        if u.username is not None:
            return "Do not put login details in the URL"
        if not self.token and not (self.username and self.password):
            return "Enter a token, or a username and password"
        try:
            start_time(self.start)
        except ValueError as e:
            return str(e)
        if not self.rules_ok:
            return "Confirm that this event's rules allow AI agents"
        return None


class Controller(Protocol):
    """Events the UI relies on: `chal` stage is as in the DB (0 is triage, 1 the first model) and turns is the challenge's total;
    `usage` values are deltas. `started` is a time.time() value."""
    bus: Bus
    db: DB
    cfg: PlayConfig
    started: float
    opens_at: float         # time.time() value while waiting for the event to begin, else 0
    waves: list[float]      # time.time() values at which the operator expects new challenges, in order
    load: str               # what the automatic concurrency does, or ""

    def transcripts(self, cid: str) -> list[Path]: ...      # one file per stage, in order; kept between runs
    def writeup(self, cid: str) -> Path | None: ...         # where it is or will be
    async def start(self) -> None: ...            # connect, download, then solve; returns after connecting;
    #                                               raises ConnectError with a safe message
    async def stop(self) -> None: ...             # clean shutdown, state stays resumable; also called after a failed start
    async def check_now(self) -> str: ...         # look for new challenges; returns what it found
    async def set_waves(self, text: str) -> str: ...        # see wave_times(); empty clears them
    def paused(self) -> bool: ...
    async def pause(self, on: bool) -> None: ...
    async def skip(self, cid: str) -> str: ...    # these return a short result message
    async def retry(self, cid: str) -> str: ...
    async def race(self, cid: str) -> str: ...
    async def hint(self, cid: str, text: str) -> str: ...
    async def submit(self, cid: str, flag: str) -> str: ...
    async def tool(self, cid: str, name: str, args: dict) -> str | bytes: ...  # run or view in its sandbox, for the chat
    async def set_config(self, cfg: PlayConfig) -> None: ...   # apply and save config.toml
    def worker_attach(self, cid: str) -> list[str] | None: ...  # argv that shows the worker's live window
