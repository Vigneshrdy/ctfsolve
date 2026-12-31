"""TUI against a fake controller. Set TUI_SHOTS=<dir> to also write SVG screenshots."""

import asyncio
import contextlib
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from textual.widgets import Button, Checkbox, Collapsible, DataTable, Input, Markdown, Select, Static

from ctfsolve.play import config, designs, tui
from ctfsolve.play.bus import Bus, Event
from ctfsolve.play.chat import Chat
from ctfsolve.play.control import ConnectError, ConnectInfo
from ctfsolve.play.db import DB
from ctfsolve.play.types import Chal, Status

from .fakes import FakeSession

SMALL, LARGE = (80, 24), (160, 50)
SECRET = "ctfd_s3cr3t_value"
INFO = ConnectInfo("https://play.example.com", token=SECRET, rules_ok=True)
EVIL = "[red]x[/red] [@click=app.quit]pwn[/] \x1b[31mred\x1b[0m\x1b]0;title\x07 \u202eab\x00[/nope]"


class Fake:
    def __init__(self, info, cfg, path, error=None, chals=()):
        self.info, self.cfg, self.error, self.calls = info, cfg, error, []
        self.bus, self.db, self.started, self.is_paused = Bus(), DB(path), time.time() - 754, False
        self.waves = []
        self.attach, self.opens_at, self.load, self.folder = None, 0, "", path.parent
        for c in chals:
            self.db.put_chal(c)

    async def start(self):
        if self.error:
            raise self.error

    async def stop(self):
        self.calls.append(("stop",))

    def paused(self):
        return self.is_paused

    def transcripts(self, cid):
        return []

    def writeup(self, cid):
        return self.folder / f"{cid}.md"

    async def pause(self, on):
        self.is_paused = on
        self.calls.append(("pause", on))

    async def set_config(self, cfg):
        self.cfg = cfg
        config.save(cfg, self.config_path)

    def worker_attach(self, cid):
        self.calls.append(("window", cid))
        return self.attach


def _method(name):
    async def call(self, *args):
        self.calls.append((name, *args))
        return f"{name} done"
    return call


for _name in ("skip", "retry", "race", "hint", "submit", "check_now", "set_waves"):
    setattr(Fake, _name, _method(_name))


def chals(n=3):
    cats = ("web", "crypto", "pwn", "forensics", "rev")
    return [Chal(f"c{i}", f"Challenge {i}", cats[i % 5], 100 + i) for i in range(n)]


class TuiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.dir / "config.toml"
        self.fakes = []

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)      # its slow-callback warnings drown the results

    def app(self, prefill=INFO, items=None, error=None, cfg=None, design="classic"):
        def make(info, cfg):
            fake = Fake(info, cfg, self.dir / f"s{len(self.fakes)}.sqlite", error, chals() if items is None else items)
            fake.config_path = self.path
            self.addCleanup(fake.db.close)
            self.fakes.append(fake)
            return fake
        if cfg is None:                 # these tests read the words of the classic design
            cfg = config.PlayConfig(look=config.Look(design=design))
        return tui.PlayApp(make, cfg, self.path, prefill)

    async def ready(self, pilot):
        await self.until(pilot, lambda: isinstance(pilot.app.screen, tui.Dashboard)
                         and any(t.row_count for t in pilot.app.screen.query(DataTable)))

    async def until(self, pilot, check):
        for _ in range(100):
            if check():
                return
            await pilot.pause(0.03)
        self.fail("condition not reached")

    @staticmethod
    def order(app):
        table = app.screen.query_one(DataTable)
        return [table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)]

    @staticmethod
    def cell(app, cid, column):
        return app.screen.query_one(DataTable).get_cell(cid, column)

    @staticmethod
    def message(app):
        return str(app.screen.query_one("#error", Static).render())

    # connect ------------------------------------------------------------------------------

    async def test_connect_validates_masks_and_forgets_secrets(self):
        for size in (SMALL, LARGE):
            app = self.app(prefill=None)
            before = len(self.fakes)
            with self.subTest(size=size):
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    screen = app.screen
                    self.assertIsInstance(screen, tui.ConnectScreen)
                    self.assertTrue(screen.query_one("#advanced", Collapsible).collapsed)
                    self.assertTrue(screen.query_one("#token", Input).password)
                    self.assertTrue(screen.query_one("#password", Input).password)
                    go = screen.query_one("#go", Button)
                    for field, value, expected in (("url", "play.example.com", "event URL"),
                                                   ("url", "https://play.example.com", "token, or a username"),
                                                   ("username", "me", "token, or a username"),
                                                   ("token", SECRET, "rules allow AI")):
                        screen.query_one(f"#{field}", Input).value = value
                        go.press()
                        await pilot.pause()
                        self.assertIn(expected, self.message(app))
                    self.assertNotIn(SECRET, app.export_screenshot())
                    self.assertEqual(len(self.fakes), before)
                    screen.query_one("#rules", Checkbox).value = True
                    screen.query_one("#concurrency", Input).value = "0"
                    go.press()
                    await pilot.pause()
                    self.assertIn("concurrency must be", self.message(app))
                    screen.query_one("#concurrency", Input).value = "3"
                    boxes = list(screen.query(Input))
                    go.press()
                    await self.ready(pilot)
                    self.assertEqual(self.fakes[-1].info.token, SECRET)
                    self.assertEqual(self.fakes[-1].cfg.limits.concurrency, 3)
                    self.assertEqual([b.value for b in boxes], [""] * len(boxes))
                    self.assertFalse(screen.is_attached)
                    self.assertFalse(self.path.exists())

    async def test_connect_error_is_shown_without_secrets(self):
        self.assertNotIn(SECRET, repr(ConnectInfo("u", SECRET, "n", SECRET)))
        for error, expected in ((ConnectError(f"login refused for {SECRET}"), "login refused for ***"),
                                (RuntimeError(SECRET), "Could not connect (RuntimeError)")):
            app = self.app(error=error)
            with self.subTest(error=type(error)), self.assertLogs(level="ERROR") as logs:
                tui.log.error("marker")
                async with app.run_test(size=SMALL) as pilot:
                    await self.until(pilot, lambda: isinstance(app.screen, tui.ConnectScreen))
                    await pilot.pause()
                    self.assertEqual(self.message(app), expected)
                    self.assertIn(("stop",), self.fakes[-1].calls)
            self.assertNotIn(SECRET, "".join(logs.output))

    # dashboard ---------------------------------------------------------------------------------

    async def test_rows_update_in_place_and_active_come_first(self):
        for size in (SMALL, LARGE):
            app = self.app()
            with self.subTest(size=size):
                async with app.run_test(size=size) as pilot:
                    await self.ready(pilot)
                    bus, table = self.fakes[-1].bus, app.screen.query_one(DataTable)
                    first = app.screen.selected()
                    last = self.order(app)[-1]
                    self.fakes[-1].db.set(last, status=Status.SOLVING)
                    bus.emit("chal", last, status="solving", stage=2, model="claude-sonnet-5-6", turns=4)
                    bus.emit("usage", last, model="m", stage=1, input=1000, cache_write=0, cache_read=500, output=0,
                             cost=0.25)
                    bus.emit("run", last, cmd="ls -la", exit_code=0, chars=9, preview="total 0")
                    app.screen.tick()
                    self.assertEqual(self.order(app)[0], last)
                    self.assertEqual(table.row_count, 3)
                    self.assertEqual(app.screen.selected(), first)       # the cursor follows the challenge
                    self.assertIn("▶ solving", self.cell(app, last, "Status").plain)
                    self.assertIn("S2 sonnet", self.cell(app, last, "Stage/model").plain)
                    self.assertEqual(self.cell(app, last, "Turns").plain, "4")
                    self.assertEqual(self.cell(app, last, "Tokens").plain, "1.5k")
                    self.assertIn("$ ls", self.cell(app, last, "Action").plain)
                    self.assertEqual((app.screen.tokens, app.screen.cost), (1500, 0.25))
                    self.fakes[-1].db.add_usage(last, 0, "claude", "m", turns=15, input=10, cache_write=0,
                                                cache_read=0, output=0, cost=0.1)
                    bus.emit("chal", last, stage=3, turns=0)              # a new session starts counting again
                    bus.emit("download", "not-stored", done=1, total=2)
                    app.screen.synced = 0
                    app.screen.tick()
                    self.assertEqual(self.cell(app, last, "Turns").plain, "0")
                    self.assertEqual((app.screen.tokens, table.row_count), (1500, 3))

    async def test_solved_is_highlighted_briefly(self):
        app = self.app()
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            self.fakes[-1].db.set("c1", status=Status.SOLVED)
            self.fakes[-1].bus.emit("solved", "c1", by="gate", model="haiku", points=101)
            app.screen.tick()
            self.assertIn(f"on {tui.GOOD}", str(self.cell(app, "c1", "Name").style))
            self.assertIn("✓ solved", self.cell(app, "c1", "Status").plain)
            self.assertIn("SOLVED Challenge 1", app.screen.feed[-1].plain)
            self.assertIn("solved 1/3", str(app.screen.query_one("#head", Static).render()))
            app.screen.rows["c1"].flash_until = 1.0
            app.screen.tick()
            self.assertNotIn("on ", str(self.cell(app, "c1", "Name").style))

    async def test_keys_call_the_controller(self):
        for size in (SMALL, LARGE):
            app = self.app()
            with self.subTest(size=size):
                async with app.run_test(size=size) as pilot:
                    await self.ready(pilot)
                    fake, cid = self.fakes[-1], app.screen.selected()
                    await pilot.press("p")
                    await pilot.pause()
                    await pilot.press("p", "s", "r", "x")
                    await pilot.press("h", *"try sql", "enter")
                    await pilot.press("f", *"flag{q}", "enter")
                    await pilot.press("h", "a", "escape", "w")
                    await self.until(pilot, lambda: ("window", cid) in fake.calls)
                    self.assertEqual(fake.calls, [("pause", True), ("pause", False), ("skip", cid), ("retry", cid),
                                                  ("race", cid), ("hint", cid, "try sql"), ("submit", cid, "flag{q}"),
                                                  ("window", cid)])
                    await pilot.press("c")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, tui.SettingsScreen)
                    await pilot.press("escape")
                    await pilot.pause()
                    await pilot.press("q")
                    await self.until(pilot, lambda: not app.is_running)
                    self.assertEqual(fake.calls.count(("stop",)), 1)

    async def test_failing_action_is_reported_without_details(self):
        app = self.app()
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            self.fakes[-1].skip = mock.AsyncMock(side_effect=RuntimeError(SECRET))
            with self.assertLogs(tui.log, "ERROR") as logs, mock.patch.object(app, "notify") as notify:
                await pilot.press("s")
                await self.until(pilot, lambda: notify.called)
            self.assertIn("RuntimeError", notify.call_args.args[0])
            self.assertNotIn(SECRET, notify.call_args.args[0] + "".join(logs.output))

    async def test_open_needs_a_display(self):
        item = Chal("c0", "a", dir=self.dir)
        app = self.app(items=[item])
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            with mock.patch.object(tui.subprocess, "Popen") as popen, mock.patch.object(app, "notify") as notify, \
                    mock.patch.object(tui.shutil, "which", return_value="/usr/bin/xdg-open"):
                with mock.patch.dict(os.environ):
                    os.environ.pop("DISPLAY", None)
                    os.environ.pop("WAYLAND_DISPLAY", None)
                    await pilot.press("o")
                    popen.assert_not_called()
                    self.assertIn(str(self.dir.resolve()), notify.call_args.args[0])
                    os.environ["DISPLAY"] = ":0"
                    await pilot.press("o")
                    self.assertEqual(popen.call_args.args[0], ["xdg-open", str(self.dir.resolve())])

    async def test_window_runs_the_attach_command_while_events_keep_flowing(self):
        app = self.app()
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            marker, cid = self.dir / "ran", app.screen.selected()
            code = f"import time,pathlib; time.sleep(.5); pathlib.Path({str(marker)!r}).touch()"
            self.fakes[-1].attach = [sys.executable, "-c", code]
            with mock.patch.object(app, "suspend", contextlib.nullcontext):
                await pilot.press("w")
                self.fakes[-1].bus.emit("chal", cid, turns=9)
                await self.until(pilot, lambda: app.screen.rows[cid].turns == 9)
                self.assertFalse(marker.exists())
                await self.until(pilot, marker.exists)
            with mock.patch.object(app, "notify") as notify:       # the test driver cannot suspend
                await pilot.press("w")
                await self.until(pilot, lambda: notify.called)
                self.assertIn("another terminal", notify.call_args.args[0])

    async def test_untrusted_text_is_shown_literally(self):
        item = Chal("c0", EVIL, EVIL, 5, description=EVIL)
        for size in (SMALL, LARGE):
            app = self.app(items=[item])
            with self.subTest(size=size):
                async with app.run_test(size=size) as pilot:
                    await self.ready(pilot)
                    fake = self.fakes[-1]
                    fake.db.set("c0", status=Status.NEEDS_YOU, note=EVIL, reason=EVIL)
                    fake.db.put_submission("c0", EVIL, "held")
                    fake.bus.emit("log", "c0", text=EVIL + "\nline two")
                    fake.bus.emit("log", None, text=EVIL)
                    fake.bus.emit("chal", "c0", action=EVIL, reason=EVIL, model=EVIL, status="needs_you")
                    fake.bus.emit("run", "c0", cmd=EVIL, exit_code=1, chars=1, preview=EVIL)
                    fake.bus.emit("submit", "c0", status="wrong", masked=EVIL)
                    fake.bus.emit("solved", "c0", by=EVIL, model=EVIL, points=1)
                    fake.bus.emit("score", name=EVIL, score=EVIL, rank=EVIL)
                    fake.bus.emit("notice", level="error", text=EVIL)
                    fake.bus.emit("chal", "c0", status="no such status")       # malformed: logged, not fatal
                    with self.assertLogs(tui.log, "ERROR"):
                        app.screen.tick()
                    app.screen.tell(EVIL)
                    await pilot.press("l")
                    await pilot.pause()
                    await pilot.press("h")
                    await pilot.pause()
                    app.export_screenshot()
                    self.assertTrue(app.is_running)
                    board = app.screen_stack[-2]
                    self.assertTrue(board.rows["c0"].name.startswith("[red]x[/red] [@click=app.quit]pwn[/] red"))
                    shown = [t.plain for t in (*board.logs["c0"], *board.feed)] + [board.notes("c0").plain]
                    for text in "".join(shown).replace("\n", ""), board.rows["c0"].name, board.rows["c0"].action:
                        self.assertTrue(text.isprintable(), ascii(text))

    async def test_burst_stays_responsive_and_bounded(self):
        app = self.app(items=chals(120))
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            bus, board = self.fakes[-1].bus, app.screen
            bus.emit("chal", "c7", status="solving")
            start = time.perf_counter()
            for i in range(5000):
                bus.emit("run", f"c{i % 120}", cmd=f"cmd {i}", exit_code=0, chars=i, preview="x" * 200)
            for i in range(5000):
                bus.emit("log", "c0", text=f"line {i}")
            emitted = time.perf_counter() - start
            start = time.perf_counter()
            board.tick()
            drained = time.perf_counter() - start
            self.assertLess(emitted, 0.5)
            self.assertLess(drained, 1.0)
            self.assertIs(board.rows["c7"].status, Status.SOLVING)       # not pushed out by the log flood
            self.assertLessEqual(max(map(len, board.logs.values())), tui.LOG_LINES)
            before = board.selected()
            start = time.perf_counter()
            await pilot.press("down")
            await pilot.pause()
            self.assertLess(time.perf_counter() - start, 1.5)
            self.assertNotEqual(board.selected(), before)

    @staticmethod
    def seen(app):
        """The text on the screen, line by line."""
        return ["".join(s.text for s in line) for line in app.screen._compositor.render_strips()]

    async def test_each_active_solver_has_a_moving_lane(self):
        for level, moves in (("full", True), ("none", False)):
            app = self.app(items=chals(20))
            app.animation_level = level
            with self.subTest(level), mock.patch.object(tui, "TICK", 60), mock.patch.object(tui, "SYNC", 60):
                async with app.run_test(size=LARGE) as pilot:
                    await self.ready(pilot)
                    bus, board = self.fakes[-1].bus, app.screen
                    for n in (1, 6, 18):
                        for i in range(n):
                            bus.emit("chal", f"c{i}", status="solving", model="m", turns=1)
                        board.tick()
                        await pilot.pause(0.1)
                        self.assertEqual(len(board.query(tui.SolverLane)), min(n, tui.MAX_LANES))
                    await pilot.pause(0.5)                       # entrances are over
                    lane = board.lane_widgets["c0"]
                    frames = set()
                    for _ in range(6):
                        frames.add(str(lane.render()))
                        await pilot.pause(0.12)
                    self.assertEqual(len(frames) > 1, moves)

    async def test_a_race_counts_as_two_sessions(self):
        app = self.app()
        with mock.patch.object(tui, "TICK", 60), mock.patch.object(tui, "SYNC", 60):
            async with app.run_test(size=LARGE) as pilot:
                await self.ready(pilot)
                bus, board = self.fakes[-1].bus, app.screen

                async def shows(text):
                    board.tick()
                    await pilot.pause(0.1)
                    self.assertIn(text, "\n".join(self.seen(app)))
                for stage in (1, 2):
                    bus.emit("chal", "c0", status="solving", stage=stage, model="m", backend="claude")
                await shows("2 live")
                await shows("racing S1+S2")
                bus.emit("stage_end", "c0", stage=1)
                bus.emit("chal", "c0", status="waiting", stage=1)
                await shows("1 live")               # the second model is still at it
                bus.emit("stage_end", "c0", stage=2)
                await shows("standby")

    async def test_every_captured_flag_is_announced(self):
        for size in (SMALL, LARGE):
            app = self.app()
            with self.subTest(size=size), mock.patch.multiple(tui, CELEBRATE=1.5, CELEBRATE_BURST=1.5):
                async with app.run_test(size=size) as pilot:
                    await self.ready(pilot)
                    for i in range(2):
                        self.fakes[-1].bus.emit("solved", f"c{i}", model="m", points=100 + i)
                    for i in range(2):
                        await self.until(pilot, lambda: any(
                            "FLAG CAPTURED" in line and f"Challenge {i}" in line for line in self.seen(app)))

    async def test_header_shows_every_budget(self):
        for size in (SMALL, LARGE):
            for usd, tokens in ((0, 0), (10, 0), (0, 1000), (10, 1000)):
                cfg = config.PlayConfig()
                cfg.limits.global_usd, cfg.limits.global_tokens = usd, tokens
                app = self.app(cfg=cfg)
                with self.subTest(size=size, usd=usd, tokens=tokens):
                    async with app.run_test(size=size) as pilot:
                        await self.ready(pilot)
                        self.fakes[-1].bus.emit("usage", "c0", input=900, cost=2.0)
                        app.screen.tick()
                        await pilot.pause(0.2)
                        head = "".join(self.seen(app)[:4])
                        self.assertEqual(("20%" in head, "90%" in head, "no limit" in head),
                                         (bool(usd), bool(tokens), not usd and not tokens))

    async def test_small_header_keeps_the_cents(self):
        cfg = config.PlayConfig()
        cfg.limits.global_usd = 0.25
        app = self.app(cfg=cfg)
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            app.screen.tick()
            await pilot.pause(0.2)
            self.assertIn("/$0.25", "".join(self.seen(app)[:4]))

    async def test_usage_still_queued_is_not_counted_twice(self):
        app = self.app()
        with mock.patch.object(tui, "BATCH", 10), mock.patch.object(tui, "TICK", 60):
            async with app.run_test(size=LARGE) as pilot:
                await self.ready(pilot)
                fake, board = self.fakes[-1], app.screen
                for i in range(25):
                    fake.db.add_usage("c0", 1, "claude", "m", turns=1, input=10, cache_write=0, cache_read=0, output=0,
                                      cost=0.5)
                    fake.bus.emit("usage", "c0", input=10, cost=0.5)
                for _ in range(4):
                    board.synced = 0                             # every redraw reads the database as well
                    board.tick()
                    self.assertLessEqual(board.tokens, 250)
                self.assertEqual((board.tokens, board.rows["c0"].tokens, board.cost), (250, 250, 12.5))

    async def test_a_card_opens_the_log_of_that_challenge_only(self):
        logs = {}
        for cid in ("c0", "c1"):
            logs[cid] = self.dir / f"{cid}-s1.log"
            logs[cid].write_text(f"$ command of {cid}\n")
        app = self.app()
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            fake = self.fakes[-1]
            fake.transcripts = lambda cid: [logs[cid]] if cid in logs else []
            fake.db.set("c1", status=Status.SOLVING, stage=1)
            fake.bus.emit("chal", "c1", status="solving", stage=1, backend="claude", model="m")
            await self.until(pilot, lambda: "c1" in app.screen.lane_widgets)
            await pilot.pause(0.1)
            await pilot.click(app.screen.lane_widgets["c1"])

            def text():
                return "\n".join(s.text for s in app.screen.query_one("#only-log").lines)
            await self.until(pilot, lambda: isinstance(app.screen, tui.LogScreen) and "command of c1" in text())
            with open(logs["c1"], "a") as f:
                f.write("found it\nhalf a li")
            await self.until(pilot, lambda: "found it" in text())
            self.assertNotIn("half", text())
            self.assertNotIn("c0", text())
            await pilot.press("q")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.Dashboard)
            app.screen.select_challenge("c2")
            await pilot.press("enter")
            await self.until(pilot, lambda: isinstance(app.screen, tui.LogScreen) and "No model" in text())

    async def test_chat(self):
        app = self.app()
        app.chat = Chat(lambda *a: FakeSession(*a, [("say", "Because [b]it[/b] ran out of turns")]))
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            await pilot.press("a")
            await self.until(pilot, lambda: isinstance(app.screen, tui.ChatScreen))
            await pilot.press(*"why", "enter")
            text = lambda: "\n".join(s.text for s in app.screen.query_one("#only-log").lines)
            await self.until(pilot, lambda: "[b]it[/b] ran out" in text())
            self.assertIn("why", text())
            self.assertIn("Selected challenge:", app.chat.session.messages[0])
            await pilot.press("escape")
            await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard))

    @staticmethod
    def screen_text(app):
        width, height = app.size
        return "\n".join("".join(seg.text for seg in strip) for strip in app.screen._compositor.render_strips(app.size))

    async def feed_all(self, app, items):
        """One of everything the dashboard can show."""
        fake, states = self.fakes[-1], [s.value for s in Status]
        for c, state in zip(items, states):
            fake.db.set(c.id, status=state, stage=1, reason="why " + EVIL)
            fake.bus.emit("chal", c.id, status=state, stage=1, model="claude-haiku-5-5", turns=3)
            fake.bus.emit("run", c.id, cmd="ls " + EVIL, exit_code=1, chars=4, preview="x")
        fake.bus.emit("usage", "c0", input=900, cost=1.0)
        fake.bus.emit("score", score=12, rank=3)
        fake.bus.emit("notice", level="warning", text="Rate limited")
        fake.bus.emit("submit", "c1", status="wrong", masked="f{..}")

    async def every_screen(self, design):
        """Names, states and numbers are visible in each design, size and view, and no frame is broken."""
        for size in ((80, 24), (110, 30), (133, 33), (230, 60)):
            with self.subTest(design=design, size=size):
                items = chals(len(Status))
                items[0].name = EVIL
                app = self.app(prefill=None, items=items, design=design)
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    self.assertIn("Event URL", self.screen_text(app))
                    app.screen.query_one("#url", Input).value = INFO.url
                    app.screen.query_one("#token", Input).value = SECRET
                    app.screen.query_one("#rules", Checkbox).value = True
                    app.screen.query_one("#go", Button).press()
                    await self.ready(pilot)
                    await self.feed_all(app, items)
                    fake = self.fakes[-1]
                    await pilot.pause(0.35)
                    text = self.screen_text(app)
                    for word in ("play.example.com", "Challenge 1", "solved"):
                        self.assertIn(word.lower(), text.lower())
                    self.assertNotIn(SECRET, text)
                    for key in "2341":
                        await pilot.press(key)
                        await pilot.pause()
                    fake.opens_at = time.time() + 3723
                    fake.load, fake.waves = "auto: up to 6 at once", [time.time() + 60]
                    if design != "classic" and size[0] >= 110:
                        await self.until(pilot, lambda: "██" in self.screen_text(app))
                    fake.opens_at = 0
                    for key, screen in (("a", tui.ChatScreen), ("l", tui.LogScreen), ("c", tui.SettingsScreen), ("h", tui.Ask)):
                        if key == "l":
                            if size[0] < 110:
                                continue
                        await pilot.press(key)
                        await self.until(pilot, lambda: isinstance(app.screen, screen))
                        await pilot.pause()
                        await pilot.press("escape")
                        await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard))
                    self.assertEqual(app.return_code or 0, 0)

    async def test_every_screen_control(self):
        await self.every_screen("control")

    async def test_every_screen_focus(self):
        await self.every_screen("focus")

    async def test_every_screen_btop(self):
        await self.every_screen("btop")

    async def test_every_screen_phosphor(self):
        await self.every_screen("phosphor")

    async def test_every_screen_classic(self):
        await self.every_screen("classic")

    async def test_design_changes_at_any_moment(self):
        items = chals(12)
        app = self.app(items=items, design="control")
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            await self.feed_all(app, items)
            await pilot.pause(0.3)
            dash = app.screen
            await pilot.press("3")
            dash.select_challenge("c5")
            dash.sizes["3:split-bottom"] = 9
            dash.place()
            before = dash.tokens, dash.cost, len(dash.feed), len(dash.rows)
            for i in range(11):                             # twice around while events keep coming
                self.fakes[-1].bus.emit("run", "c5", cmd=f"step {i}", exit_code=0, chars=1, preview="ok")
                self.fakes[-1].bus.emit("chal", "c6", status=("solving", "waiting")[i % 2], turns=i)
                await pilot.press("d")
                await pilot.pause(0.05)
            await pilot.pause(0.3)
            self.assertEqual((dash.selected(), dash.view, dash.sizes["3:split-bottom"]), ("c5", 3, 9))
            self.assertEqual((dash.tokens, dash.cost, len(dash.rows)), (before[0], before[1], before[3]))
            self.assertEqual(app.design.name, "focus")
            self.assertEqual(config.load(self.path).look.design, "focus")
            colours = {str(s.style) for line in dash.feed for s in line.spans}
            self.assertIn(designs.DESIGNS["focus"].theme.warning, colours)
            self.assertNotIn(designs.DESIGNS["control"].theme.warning, colours)
            self.assertIn("step 10", "\n".join(t.plain for t in dash.logs["c5"]))
            # from other screens, with text half typed
            for key, screen in (("a", tui.ChatScreen), ("l", tui.LogScreen), ("c", tui.SettingsScreen), ("h", tui.Ask)):
                await pilot.press(key)
                await self.until(pilot, lambda: isinstance(app.screen, screen))
                if key in "ah":
                    await pilot.press(*"half")
                for _ in designs.DESIGNS:
                    await pilot.press("f2")
                    await pilot.pause()
                if key in "ah":
                    self.assertEqual(app.screen.query_one(Input).value, "half")
                if key == "c":
                    self.assertEqual(app.screen.query_one("#design", Select).value, "focus")
                await pilot.press("escape")
                await self.until(pilot, lambda: app.screen is dash)
            await pilot.resize_terminal(80, 24)
            await pilot.press("d")
            await pilot.pause(0.2)
            await pilot.resize_terminal(160, 50)
            await pilot.press("1")
            await pilot.pause(0.3)
            self.assertIn("Challenge 5", self.screen_text(app))

    async def test_layouts_are_different_and_nothing_collapses(self):
        """In a 133x33 window: each design puts the sections elsewhere, and all of them have room."""
        items, places = chals(12), {}
        app = self.app(items=items, design="control")
        async with app.run_test(size=(133, 33)) as pilot:
            await self.ready(pilot)
            await self.feed_all(app, items)
            for design in designs.DESIGNS:
                app.set_design(design)
                for view in (2, 3, 4, 1):
                    await pilot.press(str(view))
                    dash = app.screen
                    await self.until(pilot, lambda: not dash.rebuilding and dash.wanted() == dash.built)
                    await pilot.pause(0.15)
                    seen = {n: w.region for n, s in dash.SECTIONS.items() for w in dash.query(s) if w.region and w.is_on_screen}
                    for name, r in seen.items():
                        self.assertGreater(r.width, 20, (design, view, name))
                        self.assertLessEqual(r.right, 133, (design, view, name))
                        self.assertLessEqual(r.bottom, 33, (design, view, name))
                        for other, o in seen.items():
                            self.assertTrue(other == name or not r.overlaps(o), (design, view, name, other))
                    main = {2: "lanes", 3: "table", 4: "log"}.get(view)
                    if main:
                        self.assertGreaterEqual(seen[main].height, 9, (design, view))
                    self.assertEqual(len(dash.query(DataTable)), 1)
                places[design] = seen
                self.fakes[-1].opens_at = time.time() + 3723
                await pilot.pause(0.5)
                for name in ("table", *(["lanes"] if design in ("btop", "phosphor") else [])):
                    self.assertGreaterEqual(dash.query_one(dash.SECTIONS[name]).region.height, 5, (design, name, "countdown"))
                self.fakes[-1].opens_at = 0
                await pilot.pause(0.5)
        for name in ("focus", "btop", "phosphor"):
            for other in designs.DESIGNS:
                if other != name:
                    a, b = places[name], places[other]
                    moved = [s for s in {*a, *b} if s not in a or s not in b or abs(a[s].x - b[s].x) + abs(a[s].y - b[s].y) > 5]
                    self.assertGreaterEqual(len(moved), 4, (name, other, moved))

    async def test_every_other_screen_has_its_own_layout_too(self):
        """Login, chat, log and settings: another place per design, everything reachable, nothing cut off at the side."""
        app, seen = self.app(prefill=None, design="control"), {}
        designs_ = [d for d in designs.DESIGNS if d != "classic"]
        parts = {"login": ("#hero", "#connect"), "chat": ("#only-log", "#context", "#say"), "log": ("#facts", "#only-log"),
                 "settings": ("#stage-box", "#rest")}

        async def look(pilot, name):
            for design in designs_:
                app.set_design(design)
                await pilot.pause(0.2)
                screen = app.screen
                where = {s: tuple(screen.query_one(s).region) for s in parts[name] if screen.query_one(s).region}
                for s, (x, y, w, h) in where.items():
                    self.assertTrue(x >= 0 and x + w <= 133 and w >= 40 and h >= 1, (name, design, s, (x, y, w, h)))
                for w in screen.query("Input, Select, Button, Checkbox"):
                    if w.region:
                        self.assertLessEqual(w.region.right, w.parent.region.right, (name, design, w))
                        self.assertGreater(w.region.width, 3, (name, design, w))
                seen[name, design] = where
            self.assertEqual(len({str(seen[name, d]) for d in designs_}), len(designs_), (name, seen))

        async with app.run_test(size=(133, 33)) as pilot:
            await pilot.pause()
            await pilot.press(*"abc")
            await look(pilot, "login")
            app.screen.query_one("#advanced", Collapsible).collapsed = False
            for design in designs.DESIGNS:
                app.set_design(design)
                await pilot.pause(0.2)
                for part in ("#go", "#connect-hint"):
                    r = app.screen.query_one(part).region
                    self.assertTrue(r.height and r.bottom <= 33, (design, part, r))
                    self.assertIs(app.screen.get_widget_at(r.x + r.width // 2, r.y)[0], app.screen.query_one(part), (design, part))
            self.assertEqual(app.screen.query_one("#url", Input).value, "abc")
            app.screen.query_one("#url", Input).value = INFO.url
            app.screen.query_one("#token", Input).value = SECRET
            app.screen.query_one("#rules", Checkbox).value = True
            app.screen.query_one("#go", Button).press()
            await self.ready(pilot)
            self.fakes[-1].db.set("c0", note="Known: the key is short")
            for key, name in (("a", "chat"), ("l", "log"), ("c", "settings")):
                app.screen.select_challenge("c0")
                await pilot.press(key)
                await pilot.pause(0.2)
                await look(pilot, name)
                if name == "log":
                    app.set_design("btop")
                    await self.until(pilot, lambda: "the key is short" in self.screen_text(app))
                await pilot.press("escape")
                await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard) and not app.screen.rebuilding)

    async def test_nothing_breaks_while_a_layout_is_built(self):
        """Keys, clicks, drags and new sizes without waiting for the layout before."""
        items = chals(12)
        app = self.app(items=items, design="btop")
        async with app.run_test(size=(133, 33)) as pilot:
            await self.ready(pilot)
            await self.feed_all(app, items)
            dash, rng = app.screen, random.Random(7)
            for i in range(150):
                what = rng.randrange(8)
                if what < 3:
                    app.action_design()
                elif what < 5:
                    dash.action_view(rng.randint(1, 4))
                elif what == 5:
                    dash.select_challenge(items[rng.randrange(12)].id)
                    dash.action_detail(False)
                elif what == 6:
                    dash.drag(rng.choice(["split-left", "split-side", "split-feed", "split-top"]), rng.randint(0, 132), rng.randint(0, 32))
                else:
                    await pilot.resize_terminal(*rng.choice([(133, 33), (80, 24), (200, 50)]))
                dash.place()
                dash.tick()
                await asyncio.sleep(rng.choice([0, 0, 0.005, 0.03]))
            dash.select_challenge(items[4].id)
            await pilot.resize_terminal(133, 33)
            await self.until(pilot, lambda: not dash.rebuilding and dash.wanted() == dash.built)
            await pilot.pause(0.3)
            self.assertEqual((dash.selected(), dash.query_one("#table", DataTable).row_count), (items[4].id, 12))

    async def test_borders_of_a_layout_can_be_dragged(self):
        app = self.app(items=chals(12), design="btop")
        async with app.run_test(size=(133, 33)) as pilot:
            await self.ready(pilot)
            await pilot.pause(0.2)
            dash = app.screen
            for split, target, by in (("split-left", "#left", (8, 0)), ("split-log-box", "#log-box", (0, -3)), ("split-top", "#top", (0, 2))):
                bar, before = dash.query_one(f"#{split}").region, dash.query_one(target).region
                await pilot.mouse_down(offset=(bar.x, bar.y))
                await pilot.hover(offset=(bar.x + by[0], bar.y + by[1]))
                await pilot.mouse_up(offset=(bar.x + by[0], bar.y + by[1]))
                await pilot.pause(0.1)
                after = dash.query_one(target).region
                self.assertEqual((after.width - before.width, after.height - before.height), (by[0], abs(by[1])), split)
            left = dash.query_one("#left").region.width
            await pilot.press("d", "d", "d", "d", "d")
            await pilot.pause(0.4)
            self.assertEqual((app.design.name, dash.query_one("#left").region.width), ("btop", left))
            dash.drag("split-left", 500, 0)                 # further than there is room
            await pilot.pause(0.1)
            self.assertGreater(dash.query_one("#right").region.width, 20)
            self.assertEqual(self.fakes[-1].db.get("layout")["view"], 1)

    async def test_the_prompt_on_the_dashboard(self):
        app = self.app(design="focus")
        app.chat = Chat(lambda *a: FakeSession(*a, [("say", "Because of p and q")]))
        async with app.run_test(size=(133, 33)) as pilot:
            await self.ready(pilot)
            await pilot.pause(0.2)
            await pilot.press("slash", *"skip q")
            self.assertEqual(app.screen.query_one("#quick", Input).value, "skip q")
            self.assertEqual(self.fakes[-1].calls, [], "letters are not keys while typing")
            await pilot.press("escape", "p")
            await self.until(pilot, lambda: ("pause", True) in self.fakes[-1].calls)
            await pilot.press("slash", "enter")
            await self.until(pilot, lambda: isinstance(app.screen, tui.ChatScreen) and len(app.chat.history) == 2)
            self.assertEqual(app.chat.history, [("you", "skip q"), ("claude", "Because of p and q")])
            await pilot.press("escape")
            await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard))
            app.set_design("btop")                          # no prompt there: the same key opens the chat
            await pilot.pause(0.3)
            await pilot.press("slash")
            await self.until(pilot, lambda: isinstance(app.screen, tui.ChatScreen))

    async def test_design_on_the_login_keeps_the_input(self):
        app = self.app(prefill=None, design="classic")
        async with app.run_test(size=LARGE) as pilot:
            await pilot.pause()
            await pilot.press(*"abc", "f2")
            await pilot.pause()
            self.assertEqual((app.design.name, app.screen.query_one("#url", Input).value), ("control", "abc"))

    def test_designs_are_complete(self):
        self.assertIn(config.Look().design, designs.DESIGNS)
        self.assertFalse(designs.DESIGNS["classic"].tags, "it looks as it always did")
        for d in designs.DESIGNS.values():
            colours = [*d.palette.values(), *dict.fromkeys(d.status_colours().values())]
            for c in colours:
                self.assertRegex(c, tui.HEX_RE)
            self.assertEqual(set(d.status_colours()), set(Status))

    async def test_chat_acts_and_asks_first(self):
        """The model calls tools over HTTP as the real one does; a flag is only sent after a yes."""
        script = [("call", "hint", {"challenge": "Challenge 1", "text": "try xor"}), ("call", "design", {"name": "btop"}),
                  ("call", "submit", {"challenge": "c2", "flag": "ctf{no}"}), ("call", "submit", {"challenge": "c2", "flag": "ctf{yes}"}),
                  ("say", "All done")]
        app = self.app(design="control")
        app.chat = Chat(lambda *a: FakeSession(*a, list(script)))
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            calls = self.fakes[-1].calls
            await pilot.press("a")
            await self.until(pilot, lambda: isinstance(app.screen, tui.ChatScreen))
            await pilot.press(*"go", "enter")
            await self.until(pilot, lambda: app.chat.pending)
            self.assertIn(("hint", "c1", "try xor"), calls)
            self.assertEqual(app.design.name, "btop")
            await pilot.pause(0.3)
            self.assertIn("ctf{no}", self.screen_text(app))
            await pilot.press(*"hm", "enter")               # neither yes nor no: still waiting
            self.assertTrue(app.chat.pending)
            app.screen.query_one("#say", Input).value = "no"
            await pilot.press("enter")
            await self.until(pilot, lambda: app.chat.pending and "ctf{yes}" in app.chat.pending[0])
            self.assertFalse([c for c in calls if c[0] == "submit"])
            await pilot.press("ctrl+b")                     # answering goes on after leaving the chat
            await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard))
            await pilot.press("a")
            await self.until(pilot, lambda: isinstance(app.screen, tui.ChatScreen))
            await self.until(pilot, lambda: app.screen.query_one("#answer-row").display)
            await pilot.pause()
            await pilot.click("#yes")
            await self.until(pilot, lambda: not app.chat.busy)
            self.assertEqual([c for c in calls if c[0] == "submit"], [("submit", "c2", "ctf{yes}")])
            self.assertEqual(app.chat.history[-1], ("claude", "All done"))

    async def test_writeup_next_to_the_log(self):
        app = self.app()
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            app.screen.open_log("c0")
            await pilot.pause()
            page, log = app.screen.query_one("#only-writeup"), app.screen.query_one("#only-log")
            await pilot.press("w")
            self.assertEqual((page.display, log.display), (False, True), "nothing written yet")
            (self.dir / "c0.md").write_text("# How\n\n[x](https://evil.example)\n")
            await pilot.press("w")
            await self.until(pilot, lambda: page.display and not log.display)
            self.assertIn("How", app.screen.query_one(Markdown).source)
            await pilot.press("w")
            await self.until(pilot, lambda: log.display and not page.display)

    def test_models_to_choose_from(self):
        cfg = config.PlayConfig(prices={"my-model": [1, 1, 1, 1]})
        claude, codex, other = ([v for _, v in tui.model_options(b, cfg)] for b in ("claude", "codex", "opencode"))
        self.assertTrue(all(m.startswith("claude-") for m in claude) and "claude-opus-5-6" in claude)
        self.assertTrue({"gpt-6-luna", "my-model"} <= set(codex) and not set(codex) & set(claude))
        self.assertIn("openai/gpt-6-luna", other)
        self.assertEqual(tui.model_options("codex", cfg, "gpt-6-luna")[0][0], "gpt-6-luna")

    async def test_wave_buttons_and_keys(self):
        for size in (LARGE, SMALL):
            with self.subTest(size=size):
                app = self.app()
                async with app.run_test(size=size) as pilot:
                    await self.ready(pilot)
                    ctl, shown = self.fakes[-1], lambda: str(app.screen.query_one("#wave-text").render())
                    await self.until(pilot, lambda: "every 20 s" in shown())
                    await pilot.click("#check-now")
                    await pilot.press("n")
                    await self.until(pilot, lambda: ctl.calls.count(("check_now",)) == 2)
                    self.assertEqual(app.focused.id, "table")
                    ctl.waves = [time.time() + 3725, time.time() + 9000]
                    await self.until(pilot, lambda: "next wave in 1:0" in shown() and "+1 more" in shown())
                    await pilot.click("#wave-times")
                    await self.until(pilot, lambda: isinstance(app.screen, tui.Ask))
                    self.assertEqual(app.screen.query_one("#answer", Input).value.count(":"), 2, "the current times")
                    app.screen.query_one("#answer", Input).value = ""
                    await pilot.press("enter")
                    await self.until(pilot, lambda: ("set_waves", "") in ctl.calls)
                    await pilot.press("t")
                    await self.until(pilot, lambda: isinstance(app.screen, tui.Ask))
                    await pilot.press("escape")
                    await self.until(pilot, lambda: not isinstance(app.screen, tui.Ask))
                    self.assertEqual(sum(c[0] == "set_waves" for c in ctl.calls), 1, "escape changes nothing")

    async def test_countdown_and_start_time(self):
        app = self.app(prefill=None)
        async with app.run_test(size=LARGE) as pilot:
            await self.until(pilot, lambda: isinstance(app.screen, tui.ConnectScreen))
            for name, value in (("url", INFO.url), ("token", "t"), ("start", "soon")):
                app.screen.query_one(f"#{name}", Input).value = value
            app.screen.query_one("#rules", Checkbox).value = True
            app.screen.query_one("#go", Button).press()
            await self.until(pilot, lambda: "Start time" in self.message(app))
            app.screen.query_one("#start", Input).value = "2099-01-01 10:30"
            app.screen.query_one("#go", Button).press()
            await self.ready(pilot)
            self.assertEqual(self.fakes[-1].info.start, "2099-01-01 10:30")
            self.fakes[-1].opens_at = time.time() + 3725
            await self.until(pilot, lambda: "STARTS IN 1:0" in str(app.screen.query_one("#head").render()))
            self.fakes[-1].opens_at = time.time() - 5
            await self.until(pilot, lambda: "WAITING FOR" in str(app.screen.query_one("#head").render()))

    async def test_views_and_dragged_borders_are_kept(self):
        app = self.app()
        async with app.run_test(size=LARGE) as pilot:
            await self.ready(pilot)
            board, fake = app.screen, self.fakes[-1]
            fake.db.set("c1", status=Status.SOLVING, stage=1)
            fake.bus.emit("chal", "c1", status="solving", stage=1, backend="claude", model="m")
            await self.until(pilot, lambda: "c1" in board.lane_widgets)

            def shown():
                return {s for s in ("lanes", "table", "side", "bottom") if board.query_one(f"#{s}").region.area}
            for key, want in (("2", {"lanes", "bottom"}), ("3", {"table", "bottom"}), ("4", {"table", "side"}),
                              ("1", {"lanes", "table", "side", "bottom"})):
                await pilot.press(key)
                await self.until(pilot, lambda: shown() == want)
            for name, part, rule, dx, dy in (("side", "side", "width", -9, 0), ("bottom", "bottom", "height", 0, -4),
                                             ("lanes", "lanes", "height", 0, 3)):
                box, line = board.query_one(f"#{part}"), board.query_one(f"#split-{name}")
                before = getattr(box.region, rule)
                x, y = line.region.x + line.region.width // 2, line.region.y + line.region.height // 2
                await pilot.mouse_down(offset=(x, y))
                await pilot.hover(offset=(x + dx, y + dy))
                await pilot.mouse_up(offset=(x + dx, y + dy))
                await self.until(pilot, lambda: getattr(box.region, rule) == before + abs(dx + dy))
            await pilot.press("3")
            await pilot.pause()
            self.assertEqual(fake.db.get("layout")["view"], 3)
            self.assertEqual(len(fake.db.get("layout")["sizes"]), 3)
            await pilot.press("1")
            board.drag("split-side", -500, 0)
            await self.until(pilot, lambda: board.query_one("#table").region.width >= 38)
            board.drag("split-side", None, None)
            self.assertNotIn("1:split-side", board.sizes)
            await pilot.resize_terminal(*SMALL)
            await self.until(pilot, lambda: shown() == {"table", "bottom"})

    async def test_small_screen_switches_between_table_and_log(self):
        app = self.app()
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            table, side = app.screen.query_one("#table"), app.screen.query_one("#side")
            self.assertEqual((table.display, side.display), (True, False))
            self.fakes[-1].bus.emit("log", app.screen.selected(), text="hello log")
            await pilot.press("enter")
            await self.until(pilot, lambda: "hello log" in "".join(
                s.text for s in app.screen.query_one("#log").lines))
            self.assertEqual((table.display, side.display), (False, True))
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual((table.display, side.display), (True, False))
            await pilot.resize_terminal(*LARGE)
            await pilot.pause()
            self.assertEqual((table.display, side.display), (True, True))

    # settings --------------------------------------------------------------------------------------

    async def test_settings_round_trip(self):
        for size in (SMALL, LARGE):
            cfg = config.PlayConfig(machines=[config.Machine("omen", "http://100.64.0.2:1", 2)])
            app = self.app(cfg=cfg)
            with self.subTest(size=size):
                async with app.run_test(size=size) as pilot:
                    await self.ready(pilot)
                    await pilot.press("c")
                    await pilot.pause()
                    screen = app.screen
                    screen.query(".remove").first(Button).press()
                    await pilot.pause()
                    screen.query_one("#add", Button).press()
                    await pilot.pause()
                    panel = screen.query(tui.StagePanel).last()
                    self.assertEqual(panel.border_title, "Stage 3")
                    panel.query_one(".backend", Select).value = "codex"
                    panel.query_one(".effort", Select).value = "high"
                    await self.until(pilot, lambda: panel.query_one(".model", Select).value.startswith("gpt-"))
                    panel.query_one(".model", Select).value = "gpt-6.2-sol"
                    for name, value in (("max_turns", "7"), ("budget_usd", "1.5"),
                                        ("max_context", "90000"), ("retries", "2")):
                        panel.query_one(f".{name}", Input).value = value
                    for name, value in (("categories", "web, pwn"), ("min_points", "50"), ("max_points", "400"),
                                        ("global_usd", "12.5"), ("concurrency", "9"), ("global_tokens", "1000"),
                                        ("writeup_skip", "misc"), ("accent", "#ff8800")):
                        screen.query_one(f"#{name}", Input).value = value
                    screen.query_one("#writeup", Checkbox).value = False
                    screen.query_one("#writeup_ai", Checkbox).value = False
                    screen.query_one("#race", Checkbox).value = True
                    screen.query_one("#design", Select).value = "classic"
                    screen.query_one("#theme", Select).value = "nord"
                    await pilot.press("ctrl+s")
                    await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard))
                    want = config.PlayConfig()
                    want.stages = [*want.stages[1:], config.Stage("codex", "gpt-6.2-sol", "high", 7, 1.5, 90000, 2)]
                    want.filters = config.Filters(["web", "pwn"], 50, 400)
                    want.limits.global_usd, want.limits.concurrency, want.limits.global_tokens = 12.5, 9, 1000
                    want.options.writeup, want.options.writeup_skip, want.options.race = False, ["misc"], True
                    want.options.writeup_ai = False
                    want.look, want.machines = config.Look("classic", "nord", "#ff8800"), cfg.machines
                    self.assertEqual(config.load(self.path), want)
                    self.assertEqual(self.fakes[-1].cfg, want)
                    self.assertEqual((app.theme, app.accent), ("nord|#ff8800", "#ff8800"))

    async def test_worker_machines_are_edited_on_a_small_screen(self):
        cfg = config.PlayConfig(machines=[config.Machine("old", "http://100.64.0.2:1", 2)])
        app = self.app(cfg=cfg)
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            await pilot.press("c")
            await pilot.pause(0.4)
            screen = app.screen
            screen.query_one(".remove-machine", Button).press()
            await pilot.pause()
            screen.query_one("#add-machine", Button).press()
            await pilot.pause()
            for name, value in (("name", "omen"), ("url", "http://example.com:7799"), ("concurrency", "3")):
                box = screen.query_one(f".machine-{name}", Input)
                box.focus()
                await self.until(pilot, lambda: screen.region.contains_region(box.region) and box.region.width > 3)
                box.value = ""
                await pilot.press(*value)
            await pilot.press("ctrl+s")
            await pilot.pause()
            self.assertIs(app.screen, screen)                    # not a private address
            self.assertTrue(self.message(app))
            screen.query_one(".machine-url", Input).value = "http://100.64.0.3:7799"
            await pilot.press("ctrl+s")
            await self.until(pilot, lambda: isinstance(app.screen, tui.Dashboard))
            self.assertEqual(config.load(self.path).machines, [config.Machine("omen", "http://100.64.0.3:7799", 3)])

    async def test_settings_reject_bad_values(self):
        app = self.app()
        async with app.run_test(size=SMALL) as pilot:
            await self.ready(pilot)
            await pilot.press("c")
            await pilot.pause()
            for selector, value, expected in (("#concurrency", "99", "1..64"), ("#concurrency", "x", "whole number"),
                                              ("#global_usd", "nan", "0 or more"), ("#accent", "[red]", "#7dd3fc"),
                                              (".max_context", "100000", "Haiku"), (".max_turns", "0", "positive")):
                box = app.screen.query(selector).first(Input)
                old, box.value = box.value, value
                await pilot.press("ctrl+s")
                await pilot.pause()
                self.assertIsInstance(app.screen, tui.SettingsScreen)
                self.assertIn(expected, self.message(app))
                box.value = old
            self.assertFalse(self.path.exists())

    # looks -------------------------------------------------------------------------------------------

    @unittest.skipUnless(os.environ.get("TUI_SHOTS"), "set TUI_SHOTS to write screenshots")
    async def test_screenshots(self):
        out = Path(os.environ["TUI_SHOTS"])
        out.mkdir(parents=True, exist_ok=True)
        real = ["Baby SQL", "Lattice Lullaby", "ret2nowhere", "Lost Packets", "VM in a VM", "Cookie Monster",
                "RSA for Dummies", "House of Cards", "Deleted Scenes", "Obfuscated Oracle", "Prototype Party", "日本語 [b]x"]
        states = ("solving", "solving", "triage", "waiting", "solved", "needs_you", "queued", "parked", "refused",
                  "skipped", "new", "solved")
        items = chals(12)
        for c, name in zip(items, real):
            c.name = name
        for size, design in ((s, d) for d in os.environ.get("TUI_DESIGNS", ",".join(designs.DESIGNS)).split(",") for s in (SMALL, (133, 33), LARGE)):
            tag = f"{design}-{size[0]}x{size[1]}"
            app = self.app(prefill=None, items=items, design=design)
            async with app.run_test(size=size) as pilot:
                await pilot.pause()
                app.save_screenshot(str(out / f"connect-{tag}.svg"))
                app.screen.query_one("#advanced", Collapsible).collapsed = False
                app.screen.query_one("#url", Input).value = INFO.url
                app.screen.query_one("#token", Input).value = SECRET
                app.screen.query_one("#rules", Checkbox).value = True
                await pilot.pause()
                app.save_screenshot(str(out / f"connect-advanced-{tag}.svg"))
                app.screen.query_one("#go", Button).press()
                await self.ready(pilot)
                fake = self.fakes[-1]
                for c, state in zip(items, states):
                    fake.db.set(c.id, status=state, stage=1)
                    fake.bus.emit("chal", c.id, status=state, stage=1, model="claude-haiku-5-5", turns=3)
                fake.db.set("c0", note="Login form is injectable: ' OR 1=1 works.\nTable users has 3 columns.")
                for i in range(20):
                    fake.bus._subs[0](Event("usage", "c0", {"input": 900 * (i % 7), "cost": 1.03}, time.time() - i * 15))
                    fake.bus.emit("run", "c0", cmd=f"curl -s http://web:8080/?id={i}", exit_code=i % 2, chars=412,
                                  preview="<html><body>Welcome back, guest")
                fake.bus.emit("score", name="us", score=1204, rank=12)
                fake.bus.emit("submit", "c4", status="wrong", masked="flag{a...z}")
                fake.bus.emit("submit", "c4", status="correct", masked="flag{b...y}")
                fake.bus.emit("notice", level="warning", text="Rate limited, waiting 30 s")
                fake.bus.emit("solved", "c4", model="claude-haiku-5-5", points=104)
                app.screen.query_one(DataTable).move_cursor(row=app.screen.query_one(DataTable).get_row_index("c0"))
                await pilot.pause(0.6)
                app.save_screenshot(str(out / f"dashboard-{tag}.svg"))
                app.screen.celebration = None
                fake.load = "auto: up to 6 at once, CPU 36%, memory 56%"
                await pilot.pause(0.4)
                app.save_screenshot(str(out / f"calm-{tag}.svg"))
                fake.opens_at = time.time() + 3723
                await pilot.pause(0.4)
                app.save_screenshot(str(out / f"countdown-{tag}.svg"))
                fake.opens_at = 0
                app.chat.history = [("you", "why is House of Cards stuck?"), ("tool", "look House of Cards\nHouse of Cards [forensics, 107]"),
                                    ("claude", "The image has a second partition nobody mounted.\nI can send that as a hint."),
                                    ("you", "do it"), ("tool", "hint House of Cards mount the second partition\nhint sent"),
                                    ("claude", "Done. It is back in the queue.")]
                await pilot.press("a")
                await pilot.pause(0.4)
                app.save_screenshot(str(out / f"chat-{tag}.svg"))
                await pilot.press("escape")
                await pilot.pause()
                await pilot.press("l")
                await pilot.pause(0.4)
                app.save_screenshot(str(out / f"log-{tag}.svg"))
                await pilot.press("l")
                await pilot.press("h")
                await pilot.pause()
                app.save_screenshot(str(out / f"hint-{tag}.svg"))
                await pilot.press("escape", "c")
                await pilot.pause()
                app.save_screenshot(str(out / f"settings-{tag}.svg"))


if __name__ == "__main__":
    unittest.main()
