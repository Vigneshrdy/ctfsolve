"""What the UI needs from the scheduler, and the login details it hands over."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .bus import Bus
from .config import PlayConfig
from .db import DB


class ConnectError(Exception):
    """Login or setup failed. The message is shown to the operator, so it must not contain secrets."""


@dataclass
class ConnectInfo:
    url: str = ""
    token: str = field(default="", repr=False)       # used instead of the password when both are given
    username: str = ""
    password: str = field(default="", repr=False)
    rules_ok: bool = False                           # operator confirmed that the event allows AI agents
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

    def transcripts(self, cid: str) -> list[Path]: ...      # one file per stage, in order; kept between runs
    async def start(self) -> None: ...            # connect, download, then solve; returns after connecting;
    #                                               raises ConnectError with a safe message
    async def stop(self) -> None: ...             # clean shutdown, state stays resumable; also called after a failed start
    def paused(self) -> bool: ...
    async def pause(self, on: bool) -> None: ...
    async def skip(self, cid: str) -> str: ...    # these return a short result message
    async def retry(self, cid: str) -> str: ...
    async def race(self, cid: str) -> str: ...
    async def hint(self, cid: str, text: str) -> str: ...
    async def submit(self, cid: str, flag: str) -> str: ...
    async def set_config(self, cfg: PlayConfig) -> None: ...   # apply and save config.toml
    def worker_attach(self, cid: str) -> list[str] | None: ...  # argv that shows the worker's live window
