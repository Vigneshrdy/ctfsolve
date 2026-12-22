"""In-process event bus. Publishing never blocks and never raises, so a slow or broken UI cannot stall solving."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger(__name__)

KINDS = (
    "log",          # {"text"} free log line; also per-challenge model/tool activity
    "download",     # {"done","total","name"}
    "chal",         # {"status","stage","model","backend","action","turns","reason"} any subset; UI updates the row
    "stage_end",    # {"stage"} a model session of this challenge is over
    "usage",        # {"model","stage","input","cache_write","cache_read","output","cost"} deltas
    "run",          # {"stage","cmd","exit_code","chars","preview"} one sandbox command
    "submit",       # {"status","masked"} outcome of a gate submission (never the plaintext flag)
    "solved",       # {"by","model","points"}
    "score",        # {"name","score","rank"}
    "notice",       # {"level","text"} event-wide state: paused, rate limited, budget reached
)


@dataclass(frozen=True)
class Event:
    kind: str                 # one of KINDS
    chal_id: str | None = None
    data: dict = field(default_factory=dict)
    ts: float = field(default_factory=time.time)


class Bus:
    def __init__(self) -> None:
        self._subs: list[Callable[[Event], None]] = []

    def subscribe(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        self._subs.append(fn)
        return lambda: self._subs.remove(fn) if fn in self._subs else None

    def emit(self, kind: str, chal_id: str | None = None, **data) -> None:
        ev = Event(kind, chal_id, data)
        for fn in list(self._subs):
            try:
                fn(ev)
            except Exception:
                log.exception("event subscriber failed")
