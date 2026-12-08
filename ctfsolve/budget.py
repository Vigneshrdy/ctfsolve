"""Token, dollar, turn and wall-clock budgets. Prices come from config, never from code."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .models import Usage


@dataclass(frozen=True)
class Limits:
    max_tokens: int = 300_000   # billed tokens per challenge (input + cached + cache_write + output)
    max_usd: float = 1.0
    max_turns: int = 30
    max_wall_s: float = 900.0


@dataclass(frozen=True)
class Prices:
    """USD per 1M tokens."""
    input: float
    output: float
    cache_read: float
    cache_write: float


class Meter:
    def __init__(self, limits: Limits, prices: dict[str, Prices], clock=time.monotonic):
        self.limits = limits
        self.prices = prices
        self._clock = clock
        self._t0 = clock()
        self.tokens = 0
        self.usd = 0.0
        self.turns = 0
        self.unpriced_turns = 0

    def charge(self, model: str, usage: Usage) -> float:
        self.turns += 1
        self.tokens += usage.input + usage.cached + usage.cache_write + usage.output
        p = self.prices.get(model)
        if p is None:
            self.unpriced_turns += 1
            return 0.0
        cost = (usage.input * p.input + usage.output * p.output
                + usage.cached * p.cache_read + usage.cache_write * p.cache_write) / 1e6
        self.usd += cost
        return cost

    def stop_reason(self) -> str | None:
        if self.turns >= self.limits.max_turns:
            return "max_turns"
        if self.tokens >= self.limits.max_tokens:
            return "max_tokens"
        if self.usd >= self.limits.max_usd:
            return "max_usd"
        if self._clock() - self._t0 >= self.limits.max_wall_s:
            return "max_wall"
        return None
