"""`ctfsolve` without a command: the current folder is the event."""

import asyncio
import contextlib
import io
import os
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from ctfsolve.__main__ import main
from ctfsolve.play import app, config, tui
from ctfsolve.play.config import PlayConfig
from ctfsolve.play.control import ConnectInfo
from ctfsolve.play.db import DB
from ctfsolve.play.types import Chal


class HereTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.enterContext(mock.patch.dict(os.environ, {"CTF_TOKEN": "", "XDG_CONFIG_HOME": str(self.root / "etc")}))

    def launch(self, *argv):
        with mock.patch.object(tui, "PlayApp") as ui, mock.patch.object(app, "build") as build:
            self.assertEqual(main(list(argv)), 0)
            make, _, _, info = ui.call_args[0]
            make(info, None)
        self.info = info
        return info.url, build.call_args[1]

    def test_the_folder_is_the_event_and_is_continued(self):
        url, how = self.launch()
        self.assertEqual((url, how["out"]), ("", self.root))
        self.assertEqual(self.launch("https://a.example", "--budget", "5")[0], "https://a.example")
        (self.root / ".ctfsolve").mkdir()
        db = DB(self.root / ".ctfsolve" / "state.sqlite")
        db.put("event", "https://ctf.example")
        for cid in "12":
            db.put_chal(Chal(cid, cid))
        db.set("1", status="solved")
        db.close()
        url, how = self.launch("--budget", "5")
        self.assertEqual((url, how["out"], how["resume"]), ("https://ctf.example", self.root, True))
        self.assertIn("1 of 2 solved", self.info.saved)

        async def screen():
            ui = tui.PlayApp(None, PlayConfig(), None, self.info)
            async with ui.run_test() as pilot:
                await pilot.pause(0.2)
                return str(ui.screen.query_one("#saved").render()), str(ui.screen.query_one("#go").label)
        self.assertEqual(asyncio.run(screen()), (self.info.saved, "Continue"))

    def test_the_login_is_kept_for_this_folder_and_site_only(self):
        path = self.root / ".ctfsolve" / ".env"
        path.parent.mkdir()
        info = ConnectInfo("https://a.example", username="me", password='p"=\n #', rules_ok=True)
        app.save_login(path, info)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.launch()
        self.assertEqual(self.info, info)
        self.launch("https://b.example")
        self.assertEqual(self.info, ConnectInfo("https://b.example"))
        path.write_text("CTF_URL=https://a.example\nCTF_TOKEN=123\n")
        with mock.patch.dict(os.environ, {"CTF_TOKEN": ""}):
            self.launch()
        self.assertEqual((self.info.token, self.info.rules_ok), ("123", False))

    def test_new_folders_start_with_the_saved_defaults(self):
        cfg = PlayConfig()
        cfg.stages, cfg.filters.categories = cfg.stages[1:], ["web"]
        config.save_defaults(cfg)
        args = Namespace(here=True, config=Path("config.toml"), concurrency=None, budget=None, category=None, only=None,
                         min_points=None, max_points=None, local_lab=False, stages=None, no_memory=False)
        got = app.configure(args)
        self.assertEqual((got.stages, got.filters.categories), (cfg.stages, []))
        config.save(PlayConfig(), self.root / "config.toml")
        self.assertEqual(app.configure(args).stages, PlayConfig().stages)

    def test_not_in_the_home_folder(self):
        err = io.StringIO()
        with mock.patch.object(Path, "home", return_value=self.root), contextlib.redirect_stderr(err):
            self.assertEqual(main([]), 2)
        self.assertIn("make a folder", err.getvalue())
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
