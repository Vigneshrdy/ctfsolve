"""Live worker windows: one tmux window per active challenge, showing that worker's transcript."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .bus import Bus, Event
from .shape import clean


class Windows:
    """Writes a readable transcript per worker and mirrors it in tmux. Its failures never reach the solvers."""

    def __init__(self, live: Path, run_id: str, bus: Bus):
        self.live, self.session = Path(live), f"ctfsolve-{run_id}"
        self.live.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmux = shutil.which("tmux")
        self.open: dict[str, str] = {}      # challenge -> tmux window id; a name like "1" would mean an index
        self._off = bus.subscribe(self._on_event)

    def _path(self, cid: str) -> Path:
        return self.live / ("".join(c if c.isalnum() or c in "-_" else "_" for c in cid)[:80] + ".log")

    def _run(self, *args: str) -> str:
        """The output, or "" if it failed."""
        if not self.tmux:
            return ""
        p = subprocess.run([self.tmux, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        return "" if p.returncode else p.stdout.strip()

    def _on_event(self, ev: Event) -> None:
        if ev.chal_id is None:
            return
        d, text = ev.data, ""
        if ev.kind == "run":
            text = f"$ {d['cmd']}\n{d['preview']}\n[exit {d['exit_code']}, {d['chars']} bytes]"
        elif ev.kind == "log":
            text = d.get("text", "")
        elif ev.kind == "submit":
            text = f"submit {d.get('masked', '')}: {d.get('status', '')}"
        elif ev.kind == "chal" and d.get("status"):
            text = f"== {d['status']} {d.get('model', '')} {d.get('reason', '')}"
        if text:
            fd = os.open(self._path(ev.chal_id), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(clean(text) + "\n")
        if ev.kind == "chal" and d.get("status"):
            if d["status"] == "solving":
                self._open(ev.chal_id)
            else:
                self._close(ev.chal_id)

    def _open(self, cid: str) -> None:
        if cid in self.open:
            return
        path = self._path(cid)
        view = ["-P", "-F", "#{window_id}", "-n", path.stem, "tail", "-n", "200", "-F", str(path)]
        if window := self._run("new-session", "-d", "-s", self.session, *view) \
                or self._run("new-window", "-d", "-t", self.session + ":", *view):
            self.open[cid] = window

    def _close(self, cid: str) -> None:
        if window := self.open.pop(cid, ""):
            self._run("kill-window", "-t", window)

    def attach(self, cid: str) -> list[str] | None:
        if cid not in self.open:
            return None
        return [self.tmux, "attach-session", "-t", f"{self.session}:{self.open[cid]}"]

    def stop(self) -> None:
        self._off()
        if self.open:
            self._run("kill-session", "-t", self.session)
        self.open.clear()
