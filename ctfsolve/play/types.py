"""Shared contracts between the platform, sandbox, triage, gate, scheduler and UI. No logic lives here."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol


@dataclass
class Chal:
    id: str
    name: str
    category: str = "misc"
    points: int = 0
    description: str = ""
    connection_info: str = ""
    tags: list[str] = field(default_factory=list)
    solves: int | None = None
    solved: bool = False
    hints: list[dict] = field(default_factory=list)   # {"id","cost","content"}; content only when already visible
    max_attempts: int = 0                             # 0 = unlimited
    attempts: int = 0
    type: str = "standard"
    dir: Path | None = None                           # <ctf>/<category>/<challenge>/
    files: list[Path] = field(default_factory=list)   # downloaded attachments
    missing_files: list[str] = field(default_factory=list)  # attachments that could not be downloaded


class Status(str, Enum):
    """Challenge lifecycle, stored in SQLite."""
    NEW = "new"
    QUEUED = "queued"
    TRIAGE = "triage"
    SOLVING = "solving"
    WAITING = "waiting"        # ready for its next stage
    SOLVED = "solved"
    PARKED = "parked"          # every stage failed
    NEEDS_YOU = "needs_you"
    REFUSED = "refused"
    SKIPPED = "skipped"


class Submit(str, Enum):
    CORRECT = "correct"
    ALREADY = "already_solved"
    WRONG = "wrong"
    RATE_LIMITED = "rate_limited"   # not a wrong flag; retry after retry_after
    PAUSED = "paused"               # event paused/closed: hold the submission queue
    UNKNOWN = "unknown"             # timeout or unreadable answer: check solved state before re-sending
    AUTH = "auth"                   # login expired


@dataclass(frozen=True)
class SubmitResult:
    status: Submit
    message: str = ""
    retry_after: float | None = None


@dataclass(frozen=True)
class Score:
    name: str = ""
    score: int = 0
    rank: int | None = None


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    output: bytes                  # stdout+stderr merged, already capped in the container
    timed_out: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class Service:
    host: str                      # as written by the platform (hostname or IP)
    port: int
    alias: str                     # name that resolves inside the challenge network


class Platform(Protocol):
    base_url: str

    async def connect(self) -> None: ...
    async def download(self, dest: Path) -> list[Chal]: ...      # download everything, return the full index
    async def poll(self, fresh=()) -> list[Chal]: ...            # fresh index; details too for the ids in `fresh`
    async def submit(self, chal_id: str, flag: str) -> SubmitResult: ...   # ONLY gate.py calls this
    async def is_solved(self, chal_id: str) -> bool: ...
    async def attempts(self, chal_id: str) -> tuple[int | None, int | None]: ...   # used by the account or team, allowed
    async def identity(self) -> str: ...                         # stable id of the account; raises if it is unknown
    async def score(self) -> Score: ...
    async def close(self) -> None: ...


class Box(Protocol):
    """One challenge container. `work` is the host directory mounted read-write at /work."""
    work: Path
    services: list[Service]

    async def start(self) -> None: ...
    async def exec(self, cmd: str, timeout: int = 60) -> ExecResult: ...
    async def stop(self) -> None: ...                            # idempotent; removes container, sidecars, network
