"""Live worker windows: one tmux window per model session, showing that session's transcript."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

from .bus import Bus, Event
from .engine import folder
from .shape import clean


class Windows:
    """Writes a readable transcript per session and mirrors it in tmux. tmux runs in a thread of its own, so a slow or
    broken one never holds up the solvers; the operator is told once if it does not work."""

    def __init__(self, live: Path, run_id: str, bus: Bus):
        self.live, self.session, self.bus = Path(live), f"ctfsolve-{run_id}", bus
        self.live.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmux = shutil.which("tmux")
        self.running: dict[tuple[str, int], Path] = {}      # (challenge, stage) -> transcript; two while racing
        self.open: dict[tuple[str, int], str] = {}          # -> tmux window id; a name like "1" would mean an index
        self.failed = self.told = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pool = ThreadPoolExecutor(1, "tmux")
        self._off = bus.subscribe(self._on_event)

    def _run(self, *args: str) -> str:
        """The output, or "" if it failed."""
        if not self.tmux:
            return ""
        try:
            p = subprocess.run([self.tmux, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return "" if p.returncode else p.stdout.strip()

    def _on_event(self, ev: Event) -> None:
        if ev.chal_id is None:
            return
        d, text = ev.data, ""
        key = ev.chal_id, d.get("stage")
        if ev.kind == "chal" and d.get("backend"):          # a session starts
            with suppress(RuntimeError):
                self.loop = asyncio.get_running_loop()
            path = self.running[key] = self.live / f"{folder(ev.chal_id)}-s{key[1]}.log"
            self.pool.submit(self._open, key, path)
        if ev.kind == "run":
            text = f"$ {d['cmd']}\n{d['preview']}\n[exit {d['exit_code']}, {d['chars']} bytes]"
        elif ev.kind == "log":
            text = d.get("text", "")
        elif ev.kind == "submit":
            text = f"submit {d.get('masked', '')}: {d.get('status', '')}"
        elif ev.kind == "chal" and d.get("status"):
            text = f"== {d['status']} {d.get('model', '')} {d.get('reason', '')}"
        if text:
            to = [self.running[key]] if key in self.running else \
                [p for (cid, _), p in self.running.items() if cid == ev.chal_id]
            for path in to:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(clean(text) + "\n")
        if ev.kind == "stage_end" and self.running.pop(key, None):
            self.pool.submit(self._close, key)
        self._tell()

    def _tell(self) -> None:
        if self.failed and not self.told:
            self.told = True
            self.bus.emit("notice", level="warn", text="no live worker windows: tmux is missing or does not start; "
                                                       "the log view still shows every worker")

    def _open(self, key: tuple[str, int], path: Path) -> None:
        if key in self.open:
            return
        view = ["-P", "-F", "#{window_id}", "-n", path.stem, "tail", "-n", "200", "-F", str(path)]
        if window := self._run("new-session", "-d", "-s", self.session, *view) \
                or self._run("new-window", "-d", "-t", self.session + ":", *view):
            self.open[key] = window
        else:
            self.failed = True
            if self.loop:
                with suppress(RuntimeError):        # closed: the run is over
                    self.loop.call_soon_threadsafe(self._tell)

    def _close(self, key: tuple[str, int]) -> None:
        if window := self.open.pop(key, ""):
            self._run("kill-window", "-t", window)

    def attach(self, cid: str) -> list[str] | None:
        """Shows the challenge's first session; a racing one is the next window in the same tmux session."""
        window = next((w for (c, _), w in list(self.open.items()) if c == cid), None)
        return window and [self.tmux, "attach-session", "-t", f"{self.session}:{window}"]

    def stop(self) -> None:
        """May wait for tmux; call it outside the event loop."""
        self._off()
        self.pool.shutdown(cancel_futures=True)
        if self.open:
            self._run("kill-session", "-t", self.session)
        self.open.clear()
