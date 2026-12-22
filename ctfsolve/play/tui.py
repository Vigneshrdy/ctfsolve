"""Textual UI for `ctfsolve play`: connect, dashboard, settings.

Bus subscribers only append to bounded queues; one timer drains them, so drawing never holds up solving.
Challenge text is untrusted: it goes through clean() and is only ever shown as rich Text or with markup=False.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import time
import unicodedata
import zlib
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.theme import Theme
from textual.widgets import (Button, Checkbox, Collapsible, DataTable, Footer, Input, Label, RichLog, Select,
                             Sparkline, Static)

from . import config
from .bus import Event
from .config import ConfigError, PlayConfig, Stage
from .control import ConnectError, ConnectInfo, Controller
from .types import Status

log = logging.getLogger(__name__)

TICK = 0.25            # seconds between redraws
SYNC = 5.0             # seconds between re-reads of the database (new challenges, dropped events)
QUEUE = 5000           # events kept between two redraws, per queue
BATCH = 1000           # events handled per queue in one redraw, so a flood cannot hold the event loop
LOG_LINES = 300        # per challenge
FEED_LINES = 200
FLASH = 2.5            # seconds a solved row stays highlighted
BUCKET, BUCKETS = 15, 20   # sparkline: seconds per bar, number of bars

GOOD, WARN, BAD, DIM = "#4ade80", "#fbbf24", "#f87171", "#a3adbb"

# status -> symbol, label, colour. The order here is the sort order of the table.
STATUS = {
    Status.SOLVING: ("▶", "solving", "#67e8f9"),
    Status.TRIAGE: ("◆", "triage", "#a5b4fc"),
    Status.NEEDS_YOU: ("!", "needs you", WARN),
    Status.WAITING: ("~", "waiting", "#c4b5fd"),
    Status.QUEUED: ("·", "queued", "#d1d5db"),
    Status.NEW: ("+", "new", "#d1d5db"),
    Status.PARKED: ("■", "parked", "#fb923c"),
    Status.REFUSED: ("×", "refused", BAD),
    Status.SKIPPED: ("»", "skipped", DIM),
    Status.SOLVED: ("✓", "solved", GOOD),
}
RANK = {s: i for i, s in enumerate(STATUS)}

CATEGORY = {"web": "#60a5fa", "crypto": "#fbbf24", "pwn": "#f87171", "rev": "#c084fc", "reverse": "#c084fc",
            "reversing": "#c084fc", "forensics": "#34d399", "misc": "#d1d5db", "osint": "#fb923c",
            "stego": "#f472b6", "hardware": "#a3e635", "blockchain": "#22d3ee", "mobile": "#2dd4bf"}
OTHER_CATEGORIES = ("#f472b6", "#a3e635", "#22d3ee", "#fb923c", "#818cf8", "#2dd4bf")

DARK = Theme(name="ctf-dark", primary="#7dd3fc", accent="#7dd3fc", secondary="#94a3b8", warning=WARN, error=BAD,
             success=GOOD, foreground="#f1f5f9", background="#0a0d12", surface="#11161d", panel="#1b222c", dark=True)

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x9b[0-?]*[ -/]*[@-~]|(?:\x1b[\]PX^_]|[\x9d\x90])[^\x07\x1b\x9c]*"
                  r"(?:\x07|\x1b\\|\x9c)?|\x1b.")


def clean(value: object, limit: int = 300) -> str:
    """One printable line: no escape sequences, control, bidi or other invisible characters."""
    s = str(value)[:limit * 4]
    if not s.isprintable():
        s = ANSI.sub("", s)
        s = "".join(" " if c.isspace() else c for c in s if c.isspace() or unicodedata.category(c)[0] != "C")
    return s if len(s) <= limit else s[:limit - 1] + "…"


def human(n: float) -> str:
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= size:
            return f"{n / size:.{0 if n >= size * 100 else 1}f}{unit}"
    return str(int(n))


def category_colour(name: str) -> str:
    key = name.lower().strip()
    return CATEGORY.get(key) or OTHER_CATEGORIES[zlib.crc32(key.encode("utf-8", "replace")) % len(OTHER_CATEGORIES)]


def number(text: str, name: str, kind: type = int):
    try:
        value = kind(text.strip())
    except ValueError:
        raise ConfigError(f"{name}: enter a {'whole ' if kind is int else ''}number") from None
    if not math.isfinite(value) or value < 0:
        raise ConfigError(f"{name}: must be 0 or more")
    return value


def names(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


class Check(Checkbox):
    """Textual draws an X in both states and only changes its colour."""
    BUTTON_INNER = property(lambda self: "X" if self.value else " ")


def row(label: str, *widgets) -> Horizontal:
    return Horizontal(Label(label, markup=False), *widgets, classes="row")


def limit_values(cfg: PlayConfig) -> dict[str, str]:
    return {"categories": ", ".join(cfg.filters.categories), "min_points": str(cfg.filters.min_points),
            "max_points": str(cfg.filters.max_points), "global_usd": str(cfg.limits.global_usd),
            "concurrency": str(cfg.limits.concurrency)}


def limit_rows(cfg: PlayConfig) -> list[Horizontal]:
    """Fields shared by the connect screen's Advanced section and the settings screen."""
    box = {name: Input(value, id=name, compact=True) for name, value in limit_values(cfg).items()}
    box["categories"].placeholder = "all, or for example: web, crypto"
    return [row("Categories", box["categories"]), row("Min points", box["min_points"]),
            row("Max points", box["max_points"], Label("0 = no maximum", classes="note")),
            row("Budget USD", box["global_usd"], Label("0 = no limit", classes="note")),
            row("Concurrency", box["concurrency"])]


def read_limits(screen: Screen, cfg: PlayConfig) -> None:
    def value(name: str) -> str:
        return screen.query_one(f"#{name}", Input).value
    cfg.filters.categories = names(value("categories"))
    cfg.filters.min_points = number(value("min_points"), "min points")
    cfg.filters.max_points = number(value("max_points"), "max points")
    if 0 < cfg.filters.max_points < cfg.filters.min_points:
        raise ConfigError("max points must not be below min points")
    cfg.limits.global_usd = number(value("global_usd"), "budget", float)
    cfg.limits.concurrency = number(value("concurrency"), "concurrency")


# connect ------------------------------------------------------------------------

class ConnectScreen(Screen):
    def __init__(self, info: ConnectInfo, error: str = "") -> None:
        super().__init__()
        self.info, self.error = info, error

    def compose(self) -> ComposeResult:
        i = self.info
        with VerticalScroll(id="connect", classes="panel") as box:
            box.border_title, box.border_subtitle = "ctfsolve play", "ctrl+q quits"
            yield row("Event URL", Input(i.url, placeholder="https://ctf.example.com", id="url", compact=True))
            yield row("Token", Input(i.token, password=True, placeholder="API token", id="token", compact=True))
            yield Label("or log in with", classes="note")
            yield row("Username", Input(i.username, id="username", compact=True))
            yield row("Password", Input(i.password, password=True, id="password", compact=True))
            yield Check("This event's rules allow AI agents (required)", i.rules_ok, id="rules", compact=True)
            with Collapsible(title="Advanced", collapsed=True, id="advanced"):
                yield from limit_rows(self.app.cfg)
        with Horizontal(classes="bar"):
            yield Button("Connect", variant="primary", id="go", compact=True)
            yield Button("Settings", id="settings", compact=True)
            yield Static(self.error, id="error", markup=False)

    def on_mount(self) -> None:
        self.info = ConnectInfo()      # the inputs hold the values now
        self.query_one("#url").focus()

    def fail(self, message: str) -> None:
        self.query_one("#error", Static).update(message)

    @on(Button.Pressed, "#settings")
    def settings(self) -> None:
        def refresh(saved: bool | None) -> None:
            if saved:
                for name, value in limit_values(self.app.cfg).items():
                    self.query_one(f"#{name}", Input).value = value
        self.app.push_screen(SettingsScreen(), refresh)

    @on(Button.Pressed, "#go")
    @on(Input.Submitted)
    def connect(self) -> None:
        def value(name: str) -> str:
            return self.query_one(f"#{name}", Input).value
        info = ConnectInfo(value("url").strip(), value("token").strip(), value("username").strip(),
                           value("password"), self.query_one("#rules", Checkbox).value)
        cfg = copy.deepcopy(self.app.cfg)
        try:
            read_limits(self, cfg)
            cfg.validate()
        except ConfigError as e:
            return self.fail(str(e))
        if problem := info.problem():
            return self.fail(problem)
        self.fail("Connecting...")
        self.query_one("#connect").disabled = self.query_one(".bar").disabled = True
        self.run_worker(self._connect(info, cfg), exclusive=True)

    async def _connect(self, info: ConnectInfo, cfg: PlayConfig) -> None:
        error = await self.app.connect(info, cfg)
        if error is None:
            for box in self.query(Input):
                box.value = ""
            self.app.switch_screen(Dashboard())
        else:
            self.query_one("#connect").disabled = self.query_one(".bar").disabled = False
            self.fail(error)


# dialogs --------------------------------------------------------------------------

class Ask(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "dismiss", "Cancel")]

    def __init__(self, title: str, name: str, placeholder: str) -> None:
        super().__init__()
        self.heading, self.chal_name, self.placeholder = title, name, placeholder

    def compose(self) -> ComposeResult:
        with Vertical(id="ask", classes="panel") as box:
            box.border_title = self.heading
            yield Static(self.chal_name, markup=False)
            yield Input(placeholder=self.placeholder, id="answer", compact=True)
            yield Static("enter to send, esc to cancel", classes="note")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)


# settings ----------------------------------------------------------------------------

class StagePanel(Vertical):
    def __init__(self, stage: Stage) -> None:
        super().__init__(classes="panel stage")
        self.stage = stage

    def compose(self) -> ComposeResult:
        s = self.stage
        with Horizontal(classes="fields"):
            yield Select([(b, b) for b in config.BACKENDS], value=s.backend, allow_blank=False, compact=True,
                         classes="backend")
            yield Input(s.model, placeholder="model", compact=True, classes="model")
            yield Label("effort")
            yield Select([(e or "default", e) for e in config.EFFORTS], value=s.effort, allow_blank=False,
                         compact=True, classes="effort")
        with Horizontal(classes="fields"):
            for label, name in (("turns", "max_turns"), ("USD", "budget_usd"), ("context", "max_context"),
                                ("retries", "retries")):
                yield Label(label)
                yield Input(str(getattr(s, name)), compact=True, classes=name)
            yield Button("Remove", compact=True, classes="remove")

    def read(self) -> Stage:
        where = self.border_title
        text = {n: self.query_one(f".{n}", Input).value for n in
                ("model", "max_turns", "budget_usd", "max_context", "retries")}
        if not text["model"].strip():
            raise ConfigError(f"{where}: enter a model")
        return Stage(self.query_one(".backend", Select).value, text["model"].strip(),
                     self.query_one(".effort", Select).value,
                     number(text["max_turns"], f"{where} turns"),
                     number(text["budget_usd"], f"{where} USD", float),
                     number(text["max_context"], f"{where} context"),
                     number(text["retries"], f"{where} retries"))


class SettingsScreen(Screen[bool]):
    BINDINGS = [Binding("ctrl+s", "save", "Save"), Binding("escape", "dismiss(False)", "Cancel")]

    def compose(self) -> ComposeResult:
        cfg = self.app.cfg
        themes = sorted(self.app.dark_themes())
        theme = cfg.look.theme if cfg.look.theme in themes else DARK.name
        with VerticalScroll(id="settings-body"):
            with Vertical(id="stages"):
                for s in cfg.stages:
                    yield StagePanel(s)
            yield Button("Add stage", id="add", compact=True)
            with Vertical(classes="panel") as box:
                box.border_title = "Limits and filters"
                yield from limit_rows(cfg)
                yield row("Token limit", Input(str(cfg.limits.global_tokens), id="global_tokens", compact=True),
                          Label("0 = no limit", classes="note"))
            with Vertical(classes="panel") as box:
                box.border_title = "Options"
                yield Check("Write a writeup after each solve", cfg.options.writeup, id="writeup", compact=True)
                yield row("No writeup", Input(", ".join(cfg.options.writeup_skip), id="writeup_skip", compact=True,
                                              placeholder="categories to leave out, for example: misc, osint"))
                yield Check("Allow racing two models on one challenge", cfg.options.race, id="race", compact=True)
            with Vertical(classes="panel") as box:
                box.border_title = "Look"
                yield row("Theme", Select([(t, t) for t in themes], value=theme, allow_blank=False, id="theme",
                                          compact=True))
                yield row("Accent", Input(cfg.look.accent, id="accent", compact=True),
                          Label("like #7dd3fc", classes="note"))
        with Horizontal(classes="bar"):
            yield Button("Save", variant="primary", id="save", compact=True)
            yield Button("Cancel", id="cancel", compact=True)
            yield Static("", id="error", markup=False)
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        self.renumber()

    def renumber(self) -> None:
        for i, panel in enumerate(self.query(StagePanel), 1):
            panel.border_title = f"Stage {i}"

    @on(Button.Pressed, "#add")
    async def add_stage(self) -> None:
        await self.query_one("#stages").mount(StagePanel(Stage()))
        self.renumber()

    @on(Button.Pressed, ".remove")
    async def remove_stage(self, event: Button.Pressed) -> None:
        await next(p for p in event.button.ancestors if isinstance(p, StagePanel)).remove()
        self.renumber()

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(False)

    def read(self) -> PlayConfig:
        cfg = copy.deepcopy(self.app.cfg)       # keeps everything that has no field here
        cfg.stages = [p.read() for p in self.query(StagePanel)]
        read_limits(self, cfg)
        cfg.limits.global_tokens = number(self.query_one("#global_tokens", Input).value, "token limit")
        cfg.options.writeup = self.query_one("#writeup", Checkbox).value
        cfg.options.writeup_skip = names(self.query_one("#writeup_skip", Input).value)
        cfg.options.race = self.query_one("#race", Checkbox).value
        cfg.look.theme = self.query_one("#theme", Select).value
        cfg.look.accent = self.query_one("#accent", Input).value.strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", cfg.look.accent):
            raise ConfigError("accent: use a colour like #7dd3fc")
        return cfg.validate()

    @on(Button.Pressed, "#save")
    async def action_save(self) -> None:
        try:
            await self.app.apply_config(self.read())
        except (ConfigError, OSError) as e:
            self.query_one("#error", Static).update(clean(e))
        except Exception as e:
            log.error("saving settings failed: %s", type(e).__name__)
            self.query_one("#error", Static).update(f"Could not apply the settings ({type(e).__name__})")
        else:
            self.dismiss(True)


# dashboard ---------------------------------------------------------------------------------

@dataclass
class Row:
    cid: str
    name: str = ""
    category: str = ""
    points: int = 0
    status: Status = Status.NEW
    stage: int = 0
    model: str = ""
    turns: int | None = None       # of the current solver session; None until one reports
    tokens: int = 0
    action: str = ""
    flash_until: float = 0.0
    shown: list = field(default_factory=list)      # what the table currently holds, to skip unchanged cells

    def order(self) -> tuple:
        return RANK[self.status], self.category.lower(), self.points, self.name.lower(), self.cid


class StatusCell(Text):
    """Carries the row's sort key, because DataTable.sort only hands over cell values."""
    order: tuple = ()


class Dashboard(Screen):
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (110, "-wide")]
    BINDINGS = [
        Binding("p", "pause", "Pause"), Binding("s", "act('skip')", "Skip"), Binding("r", "act('retry')", "Retry"),
        Binding("x", "act('race')", "Race"), Binding("h", "ask('hint')", "Hint"), Binding("f", "ask('submit')", "Flag"),
        Binding("o", "open", "Open"), Binding("w", "window", "Win"), Binding("l", "detail", "Log"),
        Binding("c", "settings", "Conf"), Binding("q", "app.quit", "Quit"),
        Binding("escape", "detail(False)", show=False),
    ]
    COLUMNS = ("Status", "Category", "Name", "Pts", "Stage/model", "Turns", "Tokens", "Action")

    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[str, Row] = {}
        self.logs: dict[str, deque[Text]] = {}
        self.feed: deque[Text] = deque(maxlen=FEED_LINES)
        self.fresh_log: deque[Text] = deque(maxlen=LOG_LINES)
        self.fresh_feed: deque[Text] = deque(maxlen=FEED_LINES)
        self.dirty: set[str] = set()
        self.log_cid: str | None = None          # challenge shown in the side panel
        self.log_width = self.feed_width = self.table_width = 0
        self.tokens, self.cost = 0, 0.0
        self.buckets: dict[int, int] = {}
        self.score: dict = {}
        self.download = ""
        self.unknown = False
        self.synced = 0.0
        self.painted: dict[str, object] = {}

    @property
    def ctl(self) -> Controller:
        return self.app.controller

    def compose(self) -> ComposeResult:
        yield Static(id="head", classes="panel")
        with Horizontal(id="main"):
            table = DataTable(id="table", classes="panel", cursor_type="row", cell_padding=0, zebra_stripes=False)
            table.border_title = "Challenges"
            yield table
            with Vertical(id="side", classes="panel") as side:
                side.border_title = "Selected"
                with VerticalScroll(id="notes-box"):
                    yield Static(id="notes")
                yield RichLog(id="log", max_lines=LOG_LINES * 4, min_width=10, wrap=True)
        with Horizontal(id="bottom"):
            feed = RichLog(id="feed", classes="panel", max_lines=FEED_LINES * 2, min_width=10, wrap=True)
            feed.border_title = "Feed"
            yield feed
            with Vertical(id="rate", classes="panel"):
                yield Sparkline([0] * BUCKETS, id="spark")
        yield Footer(show_command_palette=False, compact=True)

    def on_mount(self) -> None:
        self.query_one("#table").focus()
        self.call_after_refresh(self.tick)
        self.set_interval(TICK, self.tick)

    # events -> state ------------------------------------------------------------------

    def tick(self) -> None:
        now = time.time()
        for queue in self.app.queues:
            for _ in range(min(len(queue), BATCH)):
                ev = queue.popleft()
                try:
                    self.apply(ev, now)
                except Exception as e:           # a malformed event must not take the run down with the UI
                    log.error("cannot show %s event: %s", ev.kind, type(e).__name__)
        if self.unknown or now - self.synced >= SYNC:
            self.sync()
            self.unknown, self.synced = False, now
        for r in self.rows.values():
            if r.flash_until and now >= r.flash_until:
                r.flash_until = 0.0
                self.dirty.add(r.cid)
        self.draw_table()
        self.draw_side()
        self.draw_feed()
        self.draw_head(now)

    def sync(self) -> None:
        db = self.ctl.db
        for c in db.chals():
            r = self.rows.setdefault(c.id, Row(c.id))
            s = db.state(c.id)
            r.name, r.category, r.points = clean(c.name, 120), clean(c.category, 30), c.points
            r.status, r.stage = Status(s["status"]), s["stage"]
            r.action = r.action or clean(s["reason"])
            self.dirty.add(c.id)
        tokens: dict[str, int] = {}
        turns: dict[str, int] = {}
        cost = 0.0
        for u in db.usage():
            cid = u["chal_id"]
            tokens[cid] = tokens.get(cid, 0) + u["input"] + u["cache_write"] + u["cache_read"] + u["output"]
            turns[cid] = turns.get(cid, 0) + u["turns"]
            cost += u["cost"]
            if cid in self.rows and not self.rows[cid].model:
                self.rows[cid].model = clean(u["model"], 60)
        for cid, n in tokens.items():
            if r := self.rows.get(cid):
                r.tokens = max(r.tokens, n)
                r.turns = turns[cid] if r.turns is None else r.turns
        # events can be ahead of the database, or behind it after a resume or a dropped event
        self.tokens, self.cost = max(self.tokens, sum(tokens.values())), max(self.cost, cost)

    def apply(self, ev: Event, now: float) -> None:
        d, cid = ev.data, ev.chal_id
        r = self.rows.get(cid) if cid else None
        if cid and r is None and ev.kind != "download":     # downloads run before the database knows the id
            self.unknown = True
            r = self.rows[cid] = Row(cid, name=clean(cid, 120))
        if r:
            self.dirty.add(cid)
        who = r.name if r else ""
        stamp = time.strftime("%H:%M:%S ", time.localtime(ev.ts))
        if ev.kind == "chal" and r:
            if "status" in d:
                r.status = Status(d["status"])
            if d.get("stage") is not None:
                r.stage = int(d["stage"])
            if d.get("model"):
                r.model = clean(d["model"], 60)
            if d.get("turns") is not None:
                r.turns = int(d["turns"])
            if text := d.get("action") or d.get("reason"):
                r.action = clean(text)
            if d.get("reason") or r.status is Status.NEEDS_YOU and "status" in d:
                symbol, label, colour = STATUS[r.status]
                self.say(stamp, f"{symbol} {who}: {label}. {clean(d.get('reason', ''))}", colour)
        elif ev.kind == "usage":
            n = sum(int(d.get(k) or 0) for k in ("input", "cache_write", "cache_read", "output"))
            self.tokens += n
            self.cost += float(d.get("cost") or 0)
            bucket = int(ev.ts // BUCKET)
            self.buckets[bucket] = self.buckets.get(bucket, 0) + n
            if r:
                r.tokens += n
                r.model = r.model or clean(d.get("model", ""), 60)
        elif ev.kind == "run" and r:
            r.action = "$ " + clean(d.get("cmd", ""))
            self.write(cid, stamp, r.action, self.app.accent)
            code = d.get("exit_code")
            self.write(cid, "", f"exit {clean(code, 20)}, {clean(d.get('chars', 0), 20)} chars. "
                                f"{clean(d.get('preview', ''))}", DIM if code == 0 else WARN)
        elif ev.kind == "log":
            lines = [t for t in str(d.get("text", ""))[:8000].splitlines()[:40] if t.strip()]
            for i, line in enumerate(lines):
                if r:
                    self.write(cid, "" if i else stamp, clean(line, 1000))
                else:
                    self.say("" if i else stamp, clean(line), DIM)
        elif ev.kind == "submit":
            status = clean(d.get("status", ""), 30)
            good = status in ("correct", "already_solved")
            self.say(stamp, f"{'✓' if good else '×' if status == 'wrong' else '!'} {who}: flag "
                            f"{clean(d.get('masked', ''), 80)} {status.replace('_', ' ')}",
                     GOOD if good else BAD if status == "wrong" else WARN)
        elif ev.kind == "solved" and r:
            r.status, r.flash_until, r.action = Status.SOLVED, now + FLASH, "flag accepted"
            by = clean(d.get("model") or d.get("by") or "", 60)
            self.say(stamp, f"✓ SOLVED {who}, {r.points} points{', ' + by if by else ''}", f"bold {GOOD}")
        elif ev.kind == "score":
            self.score.update(d)
        elif ev.kind == "download":
            done, total = int(d.get("done") or 0), int(d.get("total") or 0)
            self.download = f"downloading {done}/{total}" if done < total else ""
            self.unknown = self.unknown or done >= total
        elif ev.kind == "notice":
            level = str(d.get("level", "info"))
            colour = {"error": BAD, "warning": WARN, "warn": WARN}.get(level, "")
            self.say(stamp, f"{'!' if colour else 'i'} {clean(d.get('text', ''))}", colour)

    def say(self, stamp: str, text: str, style: str = "") -> None:
        line = Text.assemble((stamp, DIM), (text, style))
        self.feed.append(line)
        self.fresh_feed.append(line)

    def write(self, cid: str, stamp: str, text: str, style: str = "") -> None:
        line = Text.assemble((stamp, DIM), (text, style))
        self.logs.setdefault(cid, deque(maxlen=LOG_LINES)).append(line)
        if cid == self.log_cid:
            self.fresh_log.append(line)

    # state -> widgets ---------------------------------------------------------------------

    def selected(self) -> str | None:
        table = self.query_one("#table", DataTable)
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value if table.row_count else None

    def widths(self, total: int) -> list[int]:
        wide = total >= 100
        fixed = [12, 12 if wide else 10, 6 if wide else 5, 18 if wide else 14, 6, 7]
        rest = max(23, total - sum(fixed))
        name = max(14, rest * 2 // 5)
        return [fixed[0], fixed[1], name, *fixed[2:], rest - name]

    def cells(self, r: Row, now: float) -> list[tuple[str, str]]:
        symbol, label, colour = STATUS[r.status]
        model = r.model.removeprefix("claude-")
        values = [(f"{symbol} {label}", colour), (r.category, category_colour(r.category)),
                  (r.name, "bold"), (str(r.points), ""), (f"S{r.stage} {model}" if model and r.stage else "-", ""),
                  (str(r.turns or 0), ""), (human(r.tokens), ""), (r.action, DIM)]
        if r.flash_until > now:
            return [(text, f"bold #04130a on {GOOD}") for text, _ in values]
        return values

    def draw_table(self) -> None:
        table = self.query_one("#table", DataTable)
        width = table.content_size.width - 1          # room for the scrollbar
        if width <= 0:                                # hidden behind the log on a small screen
            return
        now, keep, moved = time.time(), self.selected(), False
        if width != self.table_width:
            self.table_width = width
            table.clear(columns=True)
            for title, w in zip(self.COLUMNS, self.widths(width)):
                table.add_column(title, width=w, key=title)
            for r in self.rows.values():
                r.shown = []
            self.dirty = set(self.rows)
        widths = self.widths(width)
        for cid in self.dirty:
            r = self.rows[cid]
            cells = [*self.cells(r, now), r.order()]
            if cells == r.shown:
                continue
            made = []
            for i, ((text, style), w) in enumerate(zip(cells, widths)):
                cell = (StatusCell if i == 0 else Text)(text, style=style, no_wrap=True, end="")
                cell.truncate(w - 1, overflow="ellipsis")
                if "on " in style:
                    cell.pad_right(max(0, w - cell.cell_len))     # the highlight covers the whole row
                made.append(cell)
            made[0].order = r.order()
            moved = moved or not r.shown or r.shown[-1] != cells[-1]
            if not r.shown:
                table.add_row(*made, key=cid)
            else:
                for i, title in enumerate(self.COLUMNS):
                    if i == 0 or cells[i] != r.shown[i]:
                        table.update_cell(cid, title, made[i])
            r.shown = cells
        self.dirty.clear()
        if moved:
            table.sort("Status", key=lambda cell: cell.order)
            # the cursor stays on the challenge, not on the line number
            table.move_cursor(row=table.get_row_index(keep) if keep else 0)

    def draw_side(self) -> None:
        box = self.query_one("#log", RichLog)
        cid, width = self.selected(), box.content_size.width
        if not width:                                 # hidden: RichLog would queue writes without a limit
            self.log_cid = None
            return
        if cid != self.log_cid or width != self.log_width:
            self.log_cid, self.log_width = cid, width
            box.clear()
            self.fresh_log.clear()
            self.fresh_log.extend(self.logs.get(cid, ()))
        for line in self.fresh_log:
            box.write(line)
        self.fresh_log.clear()
        self.paint("#notes", self.notes(cid) if cid else Text("No challenge yet", style=DIM))

    def notes(self, cid: str) -> Text:
        r, s = self.rows[cid], self.ctl.db.state(cid)
        symbol, label, colour = STATUS[r.status]
        out = Text.assemble((r.name, "bold"), "\n", (r.category, category_colour(r.category)),
                            f"  {r.points} points  ", (f"{symbol} {label}", colour))
        if s is None:
            return out
        if s["reason"]:
            out.append(f"\n{clean(s['reason'], 500)}", WARN)
        if r.status is Status.NEEDS_YOU:
            for sub in self.ctl.db.submissions(cid)[-3:]:
                if sub["status"] != "wrong":
                    out.append(f"\nCandidate: {clean(sub['flag'])} ({clean(sub['status'], 30)})", self.app.accent)
        for line in s["note"][:3000].splitlines():
            out.append("\n" + clean(line, 500))
        return out

    def draw_feed(self) -> None:
        box = self.query_one("#feed", RichLog)
        width = box.content_size.width
        if width and width != self.feed_width:
            self.feed_width = width
            box.clear()
            self.fresh_feed = deque(self.feed, maxlen=FEED_LINES)
        if width:
            for line in self.fresh_feed:
                box.write(line)
            self.fresh_feed.clear()

    def draw_head(self, now: float) -> None:
        solved = sum(r.status is Status.SOLVED for r in self.rows.values())
        secs = max(0, int(now - self.ctl.started))
        rank, accent = self.score.get("rank"), self.app.accent
        out = Text(no_wrap=True, overflow="ellipsis")
        out.append(clean(self.app.event_name, 28), f"bold {accent}")
        out.append(f"  rank {clean(rank, 8) if rank else '-'}  {clean(self.score.get('score', 0), 10)} pts  ")
        out.append(f"solved {solved}/{len(self.rows)}", "bold")
        out.append(f"  {secs // 3600:02}:{secs // 60 % 60:02}:{secs % 60:02}")
        if self.ctl.paused():
            out.append("  ‖ PAUSED", f"bold {WARN}")
        elif self.download:
            out.append(f"  {self.download}", DIM)
        out.append(f"\ntokens {human(self.tokens)}  cost ${self.cost:.2f}  budget ")
        if limit := self.app.cfg.limits.global_usd:
            used = self.cost / limit
            bars = 24 if self.size.width >= 110 else 12
            full = min(bars, round(used * bars))
            colour = BAD if used >= 1 else WARN if used >= 0.8 else accent
            out.append("█" * full, colour).append("░" * (bars - full), DIM)
            out.append(f" {used:.0%} of ${limit:.2f}{' !' if used >= 0.8 else ''}")
        else:
            out.append("no limit")
        self.paint("#head", out)

        last = int(now // BUCKET)
        self.buckets = {b: n for b, n in self.buckets.items() if b > last - BUCKETS}
        data = [self.buckets.get(b, 0) for b in range(last - BUCKETS + 1, last + 1)]
        if data != self.painted.get("spark"):
            self.painted["spark"] = data
            self.query_one("#spark", Sparkline).data = data
            self.query_one("#rate").border_title = f"{human(sum(data[-60 // BUCKET:]))} tok/min"

    def paint(self, selector: str, text: Text) -> None:
        if self.painted.get(selector) != (key := (text.plain, text.spans)):
            self.painted[selector] = key
            self.query_one(selector, Static).update(text)

    # keys ---------------------------------------------------------------------------------------

    def tell(self, message: str, severity: str = "information") -> None:
        self.app.notify(clean(message), severity=severity, markup=False)

    def current(self) -> str | None:
        cid = self.selected()
        if cid is None:
            self.tell("No challenge selected", "warning")
        return cid

    def call(self, label: str, work: Awaitable[str | None]) -> None:
        """Run a controller call without holding up the UI, then show its result."""
        async def run() -> None:
            try:
                self.tell(await work or label)
            except Exception as e:           # the message could contain anything, so only name the error
                log.error("%s failed: %s", label, type(e).__name__)
                self.tell(f"{label} failed ({type(e).__name__})", "error")
        self.run_worker(run())

    def action_pause(self) -> None:
        on_ = not self.ctl.paused()
        self.call("Paused" if on_ else "Resumed", self.ctl.pause(on_))

    def action_act(self, name: str) -> None:
        if cid := self.current():
            self.call(name.capitalize(), getattr(self.ctl, name)(cid))

    def action_ask(self, name: str) -> None:
        if not (cid := self.current()):
            return

        def send(text: str | None) -> None:
            if text:
                self.call(name.capitalize(), getattr(self.ctl, name)(cid, text))
        title, placeholder = (("Hint for the solver", "what should it try?") if name == "hint"
                              else ("Submit a flag", "flag{...}"))
        self.app.push_screen(Ask(title, self.rows[cid].name, placeholder), send)

    def action_open(self) -> None:
        if not (cid := self.current()):
            return
        chal = self.ctl.db.chal(cid)
        if not chal or not chal.dir or not chal.dir.is_dir():
            return self.tell("No files yet for this challenge", "warning")
        path = str(chal.dir.resolve())
        if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            self.tell(f"Files: {path}")

    def action_window(self) -> None:
        if cid := self.current():
            argv = self.ctl.worker_attach(cid)
            if argv:
                self.run_worker(self.attach(argv), group="attach", exclusive=True)
            else:
                self.tell("No live worker window for this challenge", "warning")

    async def attach(self, argv: list[str]) -> None:
        """Hand the terminal to the worker's window. The event loop, and so the solving, keeps running."""
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}     # tmux refuses to attach inside tmux otherwise
        failed = False
        try:
            with self.app.batch_update(), self.app.suspend():
                try:
                    failed = await (await asyncio.create_subprocess_exec(*argv, env=env)).wait() != 0
                except OSError:       # must not leave suspend() as an exception: it would not restore the screen
                    failed = True
        except SuspendNotSupported:
            failed = True
        if failed:
            self.tell(f"Could not open it here. In another terminal run: {shlex.join(argv)}", "warning")

    def action_detail(self, on_: bool | None = None) -> None:
        """Small screens show either the table or the log."""
        show = not self.has_class("-detail") if on_ is None else on_
        self.set_class(show, "-detail")
        if self.has_class("-narrow"):
            self.call_after_refresh(self.query_one("#log" if show else "#table").focus)
            self.call_after_refresh(self.tick)

    @on(DataTable.RowSelected)
    def row_chosen(self) -> None:
        if self.has_class("-narrow"):
            self.action_detail(True)

    @on(DataTable.RowHighlighted)
    def row_changed(self) -> None:
        self.draw_side()

    def action_settings(self) -> None:
        self.app.push_screen(SettingsScreen())


# app --------------------------------------------------------------------------------------------

class PlayApp(App):
    TITLE = "ctfsolve play"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: $background; color: $foreground; }
    .panel { border: round $foreground 30%; border-title-color: $accent; padding: 0 1; height: auto;
             background: $background; }
    .panel:focus, .panel:focus-within { border: round $accent; }
    .note { color: $foreground 70%; }
    #error { color: $error; text-style: bold; width: 1fr; }
    Input { background: $panel; }
    Input:focus { background: $accent 25%; }
    Button.-textual-compact { margin-right: 2; min-width: 8; width: auto; }
    Check:focus { background: $accent 25%; }
    .row { height: 1; }
    .row Label { width: 13; }
    .row Input, .row Select { width: 1fr; max-width: 60; }
    .row Label.note { width: auto; margin-left: 2; }
    .bar { height: auto; max-height: 3; margin: 0 1; }

    ConnectScreen { align: center middle; }
    #connect { width: 76; max-width: 100%; height: 1fr; max-height: 24; padding: 1 2;
               scrollbar-size-vertical: 1; }
    ConnectScreen .bar { width: 76; max-width: 100%; margin: 0; }
    #connect > .row, #connect > .note, #connect > Check { margin-bottom: 1; }
    #connect Collapsible { background: $background; border: none; padding: 0; margin: 0; }
    #connecting { width: 100%; height: 100%; content-align: center middle; }

    #head { height: 4; }
    #main { height: 1fr; }
    #table:focus, RichLog:focus { background-tint: transparent; }
    #table { width: 1fr; height: 100%; padding: 0; scrollbar-size-vertical: 1; scrollbar-size-horizontal: 0; }
    #table > .datatable--header { background: $background; color: $accent; text-style: bold; }
    #table > .datatable--cursor { background: $accent; color: $background; text-style: bold; }
    #table > .datatable--even-row, #table > .datatable--odd-row { background: $background; }
    #side { width: 40%; height: 100%; }
    #notes-box { height: auto; max-height: 40%; scrollbar-size-vertical: 1; border-bottom: solid $foreground 30%; }
    #notes { height: auto; }
    RichLog { background: $background; scrollbar-size-vertical: 1; }
    #log { height: 1fr; }
    #bottom { height: 8; }
    #feed { width: 1fr; height: 100%; }
    #rate { width: 24; height: 100%; }
    #spark { height: 1fr; }
    #spark > .sparkline--min-color { color: $accent 50%; }
    #spark > .sparkline--max-color { color: $accent; }
    .-narrow #bottom { height: 5; }
    .-narrow #side { display: none; }
    .-narrow.-detail #side { display: block; width: 100%; }
    .-narrow.-detail #table { display: none; }

    Ask { align: center middle; background: $background 60%; }
    #ask { width: 70; max-width: 95%; }
    #ask Input { margin: 1 0; }

    #settings-body { height: 1fr; scrollbar-size-vertical: 1; }
    #stages { height: auto; }
    #add { margin: 0 0 1 2; }
    .fields { height: 1; }
    .fields Label { margin: 0 1 0 0; }
    .fields Input { width: 8; margin-right: 2; }
    .fields .model { width: 1fr; }
    .fields .backend { width: 14; margin-right: 2; }
    .fields .effort { width: 14; }
    .fields .retries { width: 5; }
    """

    def __init__(self, make_controller: Callable[[ConnectInfo, PlayConfig], Controller], cfg: PlayConfig,
                 config_path: Path | None = None, prefill: ConnectInfo | None = None) -> None:
        super().__init__()
        self.make_controller, self.cfg, self.config_path, self.prefill = make_controller, cfg, config_path, prefill
        self.controller: Controller | None = None
        self.event_name = ""
        self.accent = DARK.accent
        self.quitting = False
        # chatty kinds have their own queue, so a flood of log lines cannot push out a status change
        self.queues: tuple[deque[Event], deque[Event]] = (deque(maxlen=QUEUE), deque(maxlen=QUEUE))
        self.register_theme(DARK)

    def compose(self) -> ComposeResult:
        yield Static("Connecting...", id="connecting", markup=False)

    def on_mount(self) -> None:
        self.apply_look()
        info, self.prefill = self.prefill or ConnectInfo(), None
        if info.problem():
            self.push_screen(ConnectScreen(info))
        else:
            self.run_worker(self.connect_prefilled(info))

    async def connect_prefilled(self, info: ConnectInfo) -> None:
        error = await self.connect(info, self.cfg)
        self.push_screen(Dashboard() if error is None else ConnectScreen(info, error))

    def receive(self, ev: Event) -> None:
        self.queues[ev.kind in ("log", "run")].append(ev)

    async def connect(self, info: ConnectInfo, cfg: PlayConfig) -> str | None:
        """Start a controller. Returns what went wrong, or None."""
        try:
            self.controller = self.make_controller(info, cfg)
            self.controller.bus.subscribe(self.receive)
            await self.controller.start()
        except Exception as e:
            await self.stop_controller()
            self.controller = None
            for queue in self.queues:
                queue.clear()
            if not isinstance(e, (ConnectError, ConfigError)):
                log.error("connecting failed: %s", type(e).__name__)
                return f"Could not connect ({type(e).__name__})"
            message = str(e)
            for secret in filter(None, (info.token, info.password)):
                message = message.replace(secret, "***")
            return clean(message)
        self.cfg = cfg
        self.event_name = urlsplit(info.url).hostname or ""
        return None

    async def stop_controller(self) -> None:
        if self.controller:
            try:
                await self.controller.stop()
            except Exception as e:
                log.error("stopping failed: %s", type(e).__name__)

    async def apply_config(self, cfg: PlayConfig) -> None:
        if self.controller:
            await self.controller.set_config(cfg)
        elif self.config_path:
            config.save(cfg, self.config_path)
        self.cfg = cfg
        self.apply_look()

    def dark_themes(self) -> list[str]:
        return [n for n, t in self.available_themes.items() if t.dark and not t.ansi and "|" not in n]

    def apply_look(self) -> None:
        look = self.cfg.look
        self.accent = look.accent if re.fullmatch(r"#[0-9a-fA-F]{6}", look.accent) else DARK.accent
        base = self.available_themes[look.theme if look.theme in self.dark_themes() else DARK.name]
        name = f"{base.name}|{self.accent}"
        self.register_theme(replace(base, name=name, primary=self.accent, accent=self.accent))
        self.theme = name

    async def action_quit(self) -> None:
        if self.quitting or self.controller is None:
            self.exit()
            return
        self.quitting = True
        self.notify("Stopping the workers. Press the key again to leave at once.", timeout=30)

        async def leave() -> None:
            await self.stop_controller()
            self.exit()
        self.run_worker(leave())

    async def on_unmount(self) -> None:
        if self.controller and not self.quitting:      # the UI ended some other way, for example an error
            self.quitting = True
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.stop_controller(), 15)
