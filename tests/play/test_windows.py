"""Live windows in a real tmux server that belongs to this test alone."""

import asyncio
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.play.bus import Bus
from ctfsolve.play.engine import folder
from ctfsolve.play.windows import Windows


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class WindowsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, TMUX_TMPDIR=str(self.root), TERM="xterm"))
        os.environ.pop("TMUX", None)
        self.addCleanup(self.tmux, "kill-server")
        self.bus = Bus()
        self.windows = Windows(self.root / "live", "abc", self.bus)

    def tmux(self, *args) -> str:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10).stdout

    def names(self) -> set[str]:
        return set(self.tmux("list-windows", "-a", "-F", "#{session_name}:#{window_name}").split())

    def start(self, cid, stage=1):
        self.bus.emit("chal", cid, status="solving", stage=stage, model="m", backend="claude")

    def until(self, check):
        end = time.monotonic() + 5
        while not check():
            self.assertLess(time.monotonic(), end, self.names())
            time.sleep(0.05)

    def screen(self, key) -> str:
        return self.tmux("capture-pane", "-p", "-t", self.windows.open[key])

    def test_one_window_per_session(self):
        for cid, stage in (("1", 1), ("2/x", 1), ("1", 2)):         # challenge 1 is raced by two models
            self.start(cid, stage)
        other = f"ctfsolve-abc:{folder('2/x')}-s1"
        self.until(lambda: self.names() == {"ctfsolve-abc:1-s1", "ctfsolve-abc:1-s2", other})
        self.until(lambda: len(self.windows.open) == 3)
        self.bus.emit("run", "1", stage=1, cmd="ls", exit_code=0, chars=9, preview="\x1b[31mhello.txt")
        self.until(lambda: "hello.txt" in self.screen(("1", 1)))
        for key in (("1", 2), ("2/x", 1)):
            self.assertNotIn("hello.txt", self.screen(key))
        self.assertTrue(self.windows.attach("1")[-1].endswith(self.windows.open["1", 1]))
        log = self.root / "live" / "1-s1.log"
        self.assertEqual((stat.S_IMODE(log.stat().st_mode), "\x1b" in log.read_text()), (0o600, False))
        self.bus.emit("stage_end", "1", stage=1)
        self.until(lambda: self.names() == {"ctfsolve-abc:1-s2", other})
        self.windows.stop()
        self.assertEqual((self.names(), self.windows.attach("1")), (set(), None))

    def test_broken_or_slow_tmux_is_reported_once_and_holds_nobody_up(self):
        notices = []
        self.bus.subscribe(lambda ev: notices.append(ev) if ev.kind == "notice" else None)
        for script in ("exit 1", "sleep 1; exit 1"):
            fake = self.root / "tmux"
            fake.write_text(f"#!/bin/sh\n{script}\n")
            fake.chmod(0o700)
            self.windows.tmux = str(fake)
            begin = time.monotonic()
            self.start("1")
            self.assertLess(time.monotonic() - begin, 0.3)
            self.until(lambda: self.windows.failed)
            for i in range(3):
                self.bus.emit("log", "1", stage=1, text=f"line {i}")
            self.assertEqual(len(notices), 1)
            self.assertIn("tmux", notices[0].data["text"])
            self.bus.emit("stage_end", "1", stage=1)
        self.assertIsNone(self.windows.attach("1"))
        self.assertIn("line 2", (self.root / "live" / "1-s1.log").read_text())
        self.windows.stop()

    def test_a_late_failure_is_reported_without_another_event(self):
        notices = []
        self.bus.subscribe(lambda ev: notices.append(ev) if ev.kind == "notice" else None)
        fake = self.root / "tmux"
        fake.write_text("#!/bin/sh\nsleep 0.2; exit 1\n")
        fake.chmod(0o700)
        self.windows.tmux = str(fake)

        async def run():
            self.start("1")
            self.bus.emit("stage_end", "1", stage=1)
            self.assertEqual(notices, [])
            async with asyncio.timeout(5):
                while not notices:
                    await asyncio.sleep(0.02)
        asyncio.run(run())
        self.assertEqual(len(notices), 1)
        self.windows.stop()


if __name__ == "__main__":
    unittest.main()
