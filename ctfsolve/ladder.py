"""Model ladder: escalate to a stronger rung only when progress stalls.

MVP has no parallel rung. A race of solvers is added only after a benchmark shows it pays.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rung:
    name: str
    provider: str          # anthropic | claude-cli | codex-cli | scripted
    model: str = ""        # empty = the CLI's own default model
    session: str = "stateless"  # stateless | resume (CLI-native session continuation)


class Ladder:
    def __init__(self, rungs: list[Rung] | tuple[Rung, ...], stall_turns: int = 6):
        if not rungs:
            raise ValueError("ladder needs at least one rung")
        self.rungs = tuple(rungs)
        self.stall_turns = stall_turns
        self.index = 0
        self._idle = 0

    @property
    def rung(self) -> Rung:
        return self.rungs[self.index]

    def observe(self, *, new_info: bool) -> str:
        """Record one turn. Returns 'ok', 'escalated' or 'exhausted'."""
        if new_info:
            self._idle = 0
            return "ok"
        self._idle += 1
        if self._idle < self.stall_turns:
            return "ok"
        if self.index + 1 < len(self.rungs):
            self.index += 1
            self._idle = 0
            return "escalated"
        return "exhausted"
