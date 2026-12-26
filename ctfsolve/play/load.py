"""How many challenges this computer can solve at once without getting in the way of the person using it."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

AWAY_MS = 120_000                       # no key or mouse for this long: nobody is using the computer
GOAL_HERE, GOAL_AWAY = 0.60, 0.85       # share of all CPU cores that may be busy, whoever uses them
LOWER_EVERY, RAISE_EVERY = 10, 15       # seconds between two steps


class Meter:
    """CPU use since the last call, free memory, and whether the operator is away. Linux; elsewhere read() is None."""

    def __init__(self) -> None:
        self.last = self._cpu()

    @staticmethod
    def _cpu() -> tuple[int, int] | None:
        try:
            ticks = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
        except (OSError, ValueError):
            return None
        return sum(ticks), ticks[3] + ticks[4]          # idle and waiting for the disk

    def read(self) -> tuple[float, float, bool] | None:
        """May take a moment; call it outside the event loop."""
        last, self.last = self.last, self._cpu()
        if not last or not self.last or self.last[0] <= last[0]:
            return None
        busy = 1 - (self.last[1] - last[1]) / (self.last[0] - last[0])
        mem = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
        return max(0.0, busy), int(mem["MemAvailable"]) / int(mem["MemTotal"]), self._away()

    @staticmethod
    def _away() -> bool:
        """Known on KDE; where this service is missing, assume that somebody is here."""
        try:
            p = subprocess.run(["busctl", "--user", "call", "org.freedesktop.ScreenSaver", "/ScreenSaver",
                                "org.freedesktop.ScreenSaver", "GetSessionIdleTime"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2)
            return p.returncode == 0 and int(p.stdout.split()[-1]) >= AWAY_MS
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            return False


@dataclass
class Governor:
    slots: int                          # sessions that may run at once
    cores: float = field(default_factory=lambda: float(os.cpu_count() or 1))
    share: float = 0.0                  # cores that all containers together may use
    changed: float = float("-inf")
    text: str = ""

    def __post_init__(self) -> None:
        self.share = self.share or self.cores * GOAL_HERE

    def step(self, cpu: float, free: float, away: bool, busy: int, most: int, now: float) -> None:
        goal = GOAL_AWAY if away else GOAL_HERE
        self.share = min(self.share, self.cores * goal)
        if (cpu > goal + 0.05 or free < 0.12) and now - self.changed >= LOWER_EVERY:
            self.slots = max(1, min(self.slots, busy) - 1)      # never idle; running sessions end by themselves
            self.share, self.changed = max(1.0, self.share * 0.7), now
        elif cpu < goal - 0.10 and free > 0.25 and now - self.changed >= RAISE_EVERY:
            if busy >= self.slots:
                self.slots += 1
            self.share, self.changed = min(self.cores * goal, self.share * 1.3), now
        self.slots = min(self.slots, most)
        self.text = f"auto: up to {self.slots} at once, CPU {cpu:.0%}, memory {1 - free:.0%}, " + \
            ("you are away" if away else "you are here")

    def cpus(self, boxes: int) -> float:
        """The limit for each container."""
        return round(max(0.25, min(2.0, self.share / max(1, boxes))), 2)
