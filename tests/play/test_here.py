"""`ctfsolve` without a command: the current folder is the event."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ctfsolve.__main__ import main
from ctfsolve.play import app, tui
from ctfsolve.play.db import DB


class HereTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.enterContext(mock.patch.dict(os.environ, {"CTF_TOKEN": ""}))

    def launch(self, *argv):
        with mock.patch.object(tui, "PlayApp") as ui, mock.patch.object(app, "build") as build:
            self.assertEqual(main(list(argv)), 0)
            make, _, _, info = ui.call_args[0]
            make(info, None)
        return info.url, build.call_args[1]

    def test_the_folder_is_the_event_and_is_continued(self):
        url, how = self.launch()
        self.assertEqual((url, how["out"]), ("", self.root))
        self.assertEqual(self.launch("https://a.example", "--budget", "5")[0], "https://a.example")
        (self.root / ".ctfsolve").mkdir()
        db = DB(self.root / ".ctfsolve" / "state.sqlite")
        db.put("event", "https://ctf.example")
        db.close()
        url, how = self.launch("--budget", "5")
        self.assertEqual((url, how["out"], how["resume"]), ("https://ctf.example", self.root, True))

    def test_not_in_the_home_folder(self):
        err = io.StringIO()
        with mock.patch.object(Path, "home", return_value=self.root), contextlib.redirect_stderr(err):
            self.assertEqual(main([]), 2)
        self.assertIn("make a folder", err.getvalue())
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
