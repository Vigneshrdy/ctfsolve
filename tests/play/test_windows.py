"""Live windows in a real tmux server that belongs to this test alone."""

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

    def test_one_window_per_active_challenge(self):
        for cid in ("1", "2/x"):
            self.bus.emit("chal", cid, status="solving", model="m")
        self.assertEqual(self.names(), {"ctfsolve-abc:1", "ctfsolve-abc:2_x"})
        self.bus.emit("run", "1", cmd="ls", exit_code=0, chars=9, preview="\x1b[31mhello.txt")
        end = time.monotonic() + 5
        while "hello.txt" not in (screen := self.tmux("capture-pane", "-p", "-t", self.windows.attach("1")[-1])):
            self.assertLess(time.monotonic(), end, screen)
            time.sleep(0.05)
        self.assertNotIn("hello.txt", self.tmux("capture-pane", "-p", "-t", self.windows.attach("2/x")[-1]))
        log = self.root / "live" / "1.log"
        self.assertEqual((stat.S_IMODE(log.stat().st_mode), "\x1b" in log.read_text()), (0o600, False))
        self.bus.emit("chal", "1", status="solved")
        self.assertEqual((self.names(), self.windows.attach("1")), ({"ctfsolve-abc:2_x"}, None))
        self.windows.stop()
        self.assertEqual(self.names(), set())

    def test_without_tmux_the_transcript_is_still_written(self):
        self.windows.tmux = None
        self.bus.emit("chal", "1", status="solving", model="m")
        self.assertIsNone(self.windows.attach("1"))
        self.assertIn("solving", (self.root / "live" / "1.log").read_text())


if __name__ == "__main__":
    unittest.main()
