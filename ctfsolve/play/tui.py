"""Textual UI for `ctfsolve play`: hero solver lanes, signal scope, mission deck, settings.

Bus subscribers only append to bounded queues; one data timer drains them and a separate
~12 FPS animation timer repaints only live visual widgets, so drawing never stalls solving.
Challenge text is untrusted: it goes through clean() and is only shown as Rich Text or markup=False.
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
from textual.css.scalar import ScalarOffset
from textual.containers import Center, Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.theme import Theme
from textual.widgets import Button, Checkbox, Collapsible, DataTable, Footer, Input, Label, Markdown, RichLog, Select, Static

from . import config, designs, tui_art
from .bus import Event
from .chat import Chat, snapshot
from .config import ConfigError, Machine, PlayConfig, Stage
from .control import ConnectError, ConnectInfo, Controller
from .prices import PRICES
from .types import Status

log = logging.getLogger(__name__)

TICK = 0.25              # seconds between event drains & DB/table updates
ANIM_TICK = 0.25         # every frame redraws the screen, which costs about 40 ms of CPU
BLURRED = 8              # draw only every 8th frame while another window has the focus
SYNC = 5.0               # seconds between DB re-reads (new challenges, dropped events)
QUEUE = 5000             # events kept between two redraws, per queue
BATCH = 1000             # events handled per queue in one redraw
HOME = ScalarOffset.from_offset((0, 0))      # where every slide ends
LOG_LINES = 300          # per challenge
FEED_LINES = 200
TRANSCRIPT = 1 << 20     # bytes of a stage's transcript shown at most when its log is opened
TRACE_LEN = 32           # per-solver activity trace ring buffer
MAX_LANES = 16           # cap mounted SolverLane widgets to bound DOM cost
FLASH = 2.5              # seconds a solved row stays highlighted
CELEBRATE = 3.2          # seconds the flag-captured banner stays up
CELEBRATE_BURST = 2.0    # shorter pacing when more solves are queued behind it
LANE_EXIT = 0.65         # seconds a non-solved lane lingers while fading out
LANE_SOLVED_EXIT = 2.2   # seconds a solved hero lane celebrates before exiting
BUCKET, BUCKETS = 15, 24 # oscilloscope: seconds per bucket, history window (6 min)

GOOD, WARN, BAD, DIM = "#4ade80", "#fbbf24", "#f87171", "#8b98ad"

# status -> symbol, label, colour. The order here is the sort order of the table.
STATUS = {
    Status.SOLVING: ("▶", "solving", "#67e8f9"),
    Status.TRIAGE: ("◆", "triage", "#a5b4fc"),
    Status.NEEDS_YOU: ("!", "needs you", WARN),
    Status.WAITING: ("~", "waiting", "#c4b5fd"),
    Status.QUEUED: ("·", "queued", "#cbd5e1"),
    Status.NEW: ("+", "new", "#cbd5e1"),
    Status.PARKED: ("■", "parked", "#fb923c"),
    Status.REFUSED: ("×", "refused", BAD),
    Status.SKIPPED: ("»", "skipped", DIM),
    Status.SOLVED: ("✓", "solved", GOOD),
}
RANK = {s: i for i, s in enumerate(STATUS)}
LOOK = designs.DESIGNS["classic"]       # the design in use; use_design() also sets the colours above

CATEGORY = {
    "web": "#60a5fa", "crypto": "#fbbf24", "pwn": "#f87171", "rev": "#c084fc", "reverse": "#c084fc",
    "reversing": "#c084fc", "forensics": "#34d399", "misc": "#cbd5e1", "osint": "#fb923c",
    "stego": "#f472b6", "hardware": "#a3e635", "blockchain": "#22d3ee", "mobile": "#2dd4bf",
}
OTHER_CATEGORIES = ("#f472b6", "#a3e635", "#22d3ee", "#fb923c", "#818cf8", "#2dd4bf")

DARK = Theme(
    name="ctf-dark", primary="#7dd3fc", accent="#7dd3fc", secondary="#7c8da6",
    warning=WARN, error=BAD, success=GOOD,
    foreground="#e6edf5", background="#070a0f", surface="#0e131b", panel="#171f2b", dark=True,
)

ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x9b[0-?]*[ -/]*[@-~]|(?:\x1b[\]PX^_]|[\x9d\x90])[^\x07\x1b\x9c]*"
    r"(?:\x07|\x1b\\|\x9c)?|\x1b."
)
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")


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


def age_label(secs: float) -> str:
    secs = max(0, int(secs))
    if secs < 2:
        return "now"
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h"


def category_colour(name: str) -> str:
    key = name.lower().strip()
    own = CATEGORY.get(key) or OTHER_CATEGORIES[zlib.crc32(key.encode("utf-8", "replace")) % len(OTHER_CATEGORIES)]
    return own if LOOK.classic else tui_art.blend(LOOK.quiet, own, LOOK.category)


def use_design(design: designs.Design, accent: str) -> Callable[[Text], None]:
    """Set the colours of a design. Returns what changes them in lines that were already written."""
    colours = design.status_colours()
    changes = {globals()[k]: v for k, v in design.palette.items()}
    changes = {STATUS[s][2]: c for s, c in colours.items()} | changes
    globals().update(design.palette, LOOK=design)
    for s, c in colours.items():
        STATUS[s] = (*STATUS[s][:2], c)

    def recolour(line: Text) -> None:
        line.spans[:] = [s._replace(style=HEX_RE.sub(lambda m: changes.get(m[0], m[0]), s.style)) if isinstance(s.style, str) else s
                         for s in line.spans]
    if accent:
        changes.setdefault(accent, design.theme.accent)
    return recolour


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


def theme_palette(app: "PlayApp") -> tuple[str, str, str, str]:
    """Active (background, surface, foreground, accent) hex tuple."""
    t = app.available_themes.get(app.theme) or DARK
    return (
        t.background or DARK.background,
        t.surface or DARK.surface,
        t.foreground or DARK.foreground,
        app.accent,
    )


def _usage_delta(ev: Event) -> tuple[int, float]:
    """Safely extract (tokens, cost) from a usage event without failing on malformed payloads."""
    d = ev.data
    try:
        n = sum(int(d.get(k) or 0) for k in ("input", "cache_write", "cache_read", "output"))
        c = float(d.get("cost") or 0)
    except (TypeError, ValueError):
        return 0, 0.0
    return n, c if math.isfinite(c) else 0.0


class Check(Checkbox):
    """Textual draws an X in both states and only changes its colour."""
    BUTTON_INNER = property(lambda self: "X" if self.value else " ")


def row(label: str, *widgets) -> Horizontal:
    return Horizontal(Label(label, markup=False), *widgets, classes="row")


def limit_values(cfg: PlayConfig) -> dict[str, str]:
    return {
        "categories": ", ".join(cfg.filters.categories), "min_points": str(cfg.filters.min_points),
        "max_points": str(cfg.filters.max_points), "global_usd": str(cfg.limits.global_usd),
        "concurrency": str(cfg.limits.concurrency), "auto_max": str(cfg.limits.auto_max),
    }


def limit_rows(cfg: PlayConfig) -> list[Horizontal]:
    """Fields shared by the connect screen's Advanced section and the settings screen."""
    box = {name: Input(value, id=name, compact=True) for name, value in limit_values(cfg).items()}
    box["categories"].placeholder = "all, or for example: web, crypto"
    return [
        row("Categories", box["categories"]),
        row("Min points", box["min_points"]),
        row("Max points", box["max_points"], Label("0 = no maximum", classes="note")),
        row("Budget USD", box["global_usd"], Label("0 = no limit", classes="note")),
        row("Concurrency", box["concurrency"], Label("at the start", classes="note")),
        Check("Then follow the load of this computer", cfg.limits.auto, id="auto", compact=True),
        row("  but at most", box["auto_max"]),
    ]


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
    cfg.limits.auto_max = number(value("auto_max"), "automatic maximum")
    cfg.limits.auto = screen.query_one("#auto", Checkbox).value


# connect ------------------------------------------------------------------------

class ConnectScreen(Screen):
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (110, "-wide")]
    VERTICAL_BREAKPOINTS = [(0, "-short"), (42, "-tall")]

    def __init__(self, info: ConnectInfo, error: str = "") -> None:
        super().__init__()
        self.info, self.error = info, error
        self.connecting = False
        self.phase = 0.0

    def compose(self) -> ComposeResult:
        i = self.info
        yield Static(id="hero", markup=False)
        with Center(id="connect-place"), Vertical(id="connect-shell"):
            with VerticalScroll(id="connect"):
                if i.saved:
                    yield Label(i.saved, id="saved")
                yield row("Event URL", Input(i.url, placeholder="https://ctf.example.com", id="url", compact=True))
                yield row("Token", Input(i.token, password=True, placeholder="API token", id="token", compact=True))
                yield Label("── or sign in with credentials", classes="divider")
                yield row("Username", Input(i.username, id="username", compact=True))
                yield row("Password", Input(i.password, password=True, id="password", compact=True))
                yield row("Start time", Input(i.start, placeholder="10:30 or 2026-12-27 10:30; empty = it is running",
                                              id="start", compact=True))
                yield Check("This event's rules allow AI agents (required)", i.rules_ok, id="rules", compact=True)
                with Collapsible(title="Advanced", collapsed=True, id="advanced"):
                    yield from limit_rows(self.app.cfg)
            with Horizontal(classes="bar"):
                yield Button("Continue" if i.saved else "Connect", variant="primary", id="go", compact=True)
                yield Button("Settings", id="settings", compact=True)
                yield Static(self.error, id="error", markup=False)
            yield Static("f2 change the design  ·  ctrl+q quit", id="connect-hint", classes="note", markup=False)
        yield Static(id="connect-horizon", markup=False)

    def on_mount(self) -> None:
        self.query_one("#token" if self.info.url else "#url").focus()
        self.info = ConnectInfo()      # the inputs hold the values now
        self.draw_hero()
        self.restyle()
        if self.app.animation_level != "none":
            self.set_interval(ANIM_TICK, self.anim_tick)
            shell = self.query_one("#connect-shell")
            shell.styles.opacity = 0.55
            shell.styles.animate("opacity", value=1.0, duration=0.22, easing="out_cubic")

    def on_resize(self) -> None:
        if self.is_mounted:
            self.draw_hero()

    def anim_tick(self) -> None:
        if not self.is_current or self.app.animation_level == "none":
            return
        self.phase += ANIM_TICK
        self.draw_hero()

    def restyle(self) -> None:
        self.query_one("#connect").border_title = designs.title(LOOK, 72, ["Connect to CTF event"])
        self.draw_hero()

    def draw_hero(self) -> None:
        hero = self.query_one("#hero", Static)
        width = hero.content_size.width or (self.app.size.width or 80)
        compact = (self.app.size.height or 24) < 32 or (self.app.size.width or 80) < 110
        bg, _, fg, accent = theme_palette(self.app)
        animated = self.app.animation_level != "none"
        if not compact and not LOOK.classic:
            hero.update(designs.hero(LOOK, width, self.connecting))
            return self.query_one("#connect-horizon", Static).update("")
        hero.update(tui_art.render_connect_hero(width, self.phase, accent, fg, DIM, bg, self.connecting, animated, compact))
        if not compact:
            hz = self.query_one("#connect-horizon", Static)
            hz.update(tui_art.render_horizon(hz.content_size.width or width, self.phase, accent, DIM, bg, animated))

    def fail(self, message: str) -> None:
        self.query_one("#error", Static).update(message)

    @on(Button.Pressed, "#settings")
    def settings(self) -> None:
        def refresh(saved: bool | None) -> None:
            if saved:
                for name, value in limit_values(self.app.cfg).items():
                    self.query_one(f"#{name}", Input).value = value
                self.draw_hero()
        self.app.push_screen(SettingsScreen(), refresh)

    @on(Button.Pressed, "#go")
    @on(Input.Submitted)
    def connect(self) -> None:
        def value(name: str) -> str:
            return self.query_one(f"#{name}", Input).value

        info = ConnectInfo(
            value("url").strip(), value("token").strip(), value("username").strip(),
            value("password"), self.query_one("#rules", Checkbox).value, value("start").strip(),
        )
        cfg = copy.deepcopy(self.app.cfg)
        try:
            read_limits(self, cfg)
            cfg.validate()
        except ConfigError as e:
            return self.fail(str(e))
        if problem := info.problem():
            return self.fail(problem)
        self.connecting = True
        self.fail("Connecting...")
        self.draw_hero()
        self.query_one("#connect").disabled = self.query_one(".bar").disabled = True
        self.run_worker(self._connect(info, cfg), exclusive=True)

    async def _connect(self, info: ConnectInfo, cfg: PlayConfig) -> None:
        error = await self.app.connect(info, cfg)
        self.connecting = False
        if error is None:
            for box in self.query(Input):
                box.value = ""
            self.app.switch_screen(Dashboard())
        else:
            self.query_one("#connect").disabled = self.query_one(".bar").disabled = False
            self.fail(error)
            self.draw_hero()


# dialogs --------------------------------------------------------------------------

class Ask(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "dismiss", "Cancel")]

    def __init__(self, title: str, name: str, placeholder: str, value: str = "") -> None:
        super().__init__()
        self.heading, self.chal_name, self.placeholder, self.value = title, name, placeholder, value

    def compose(self) -> ComposeResult:
        is_flag = "flag" in self.heading.lower()
        with Vertical(id="ask", classes="flag-ask" if is_flag else "hint-ask"):
            yield Static(self.heading.upper(), id="ask-title", markup=False)
            yield Static(self.chal_name, id="ask-name", markup=False)
            yield Input(self.value, placeholder=self.placeholder, id="answer", compact=True)
            yield Static("enter send  ·  esc cancel", classes="note", markup=False)

    def on_mount(self) -> None:
        self.query_one("#answer", Input).focus()
        if self.app.animation_level != "none":
            card = self.query_one("#ask")
            card.styles.opacity = 0.5
            card.styles.offset = (0, -1)
            card.styles.animate("opacity", value=1.0, duration=0.18, easing="out_cubic")
            card.styles.animate("offset", value=HOME, duration=0.18, easing="out_cubic")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())           # None only when cancelled


# settings ----------------------------------------------------------------------------

def model_options(backend: str, cfg: PlayConfig, current: str = "") -> list[tuple[str, str]]:
    """Every model with a known price; add others under [prices] in config.toml."""
    known = [m for m in {**PRICES, **cfg.prices} if m.startswith("claude-") == (backend == "claude")]
    if backend == "opencode":
        known = [m if "/" in m else f"openai/{m}" for m in known]
    return [(m, m) for m in dict.fromkeys(filter(None, (current, *known)))]


class StagePanel(Vertical):
    def __init__(self, stage: Stage) -> None:
        super().__init__(classes="section stage")
        self.stage = stage

    def compose(self) -> ComposeResult:
        s = self.stage
        with Horizontal(classes="fields"):
            yield Select([(b, b) for b in config.BACKENDS], value=s.backend, allow_blank=False,
                         compact=True, classes="backend")
            yield Select(model_options(s.backend, self.app.cfg, s.model), value=s.model, allow_blank=False,
                         compact=True, classes="model")
            yield Label("effort")
            yield Select([(e or "default", e) for e in config.EFFORTS], value=s.effort, allow_blank=False,
                         compact=True, classes="effort")
        with Horizontal(classes="fields"):
            for label, name in (("turns", "max_turns"), ("USD", "budget_usd"), ("context", "max_context"),
                                ("retries", "retries")):
                yield Label(label)
                yield Input(str(getattr(s, name)), compact=True, classes=name)
            yield Button("Remove", compact=True, classes="remove")

    @on(Select.Changed, ".backend")
    def backend_chosen(self, event: Select.Changed) -> None:
        s, box = self.stage, self.query_one(".model", Select)
        options = model_options(event.value, self.app.cfg, s.model if event.value == s.backend else "")
        if (box.value, box.value) not in options:
            box.set_options(options)
            box.value = options[0][1]

    def read(self) -> Stage:
        where = self.border_title
        text = {n: self.query_one(f".{n}", Input).value for n in
                ("max_turns", "budget_usd", "max_context", "retries")}
        return Stage(
            self.query_one(".backend", Select).value, self.query_one(".model", Select).value,
            self.query_one(".effort", Select).value,
            number(text["max_turns"], f"{where} turns"),
            number(text["budget_usd"], f"{where} USD", float),
            number(text["max_context"], f"{where} context"),
            number(text["retries"], f"{where} retries"),
        )


class MachinePanel(Vertical):
    def __init__(self, machine: Machine) -> None:
        super().__init__(classes="machine-item")
        self.machine = machine

    def compose(self) -> ComposeResult:
        m = self.machine
        with Horizontal(classes="machine-fields"):
            yield Label("name")
            yield Input(m.name, placeholder="worker-1", compact=True, classes="machine-name")
            yield Label("conc")
            yield Input(str(m.concurrency), compact=True, classes="machine-concurrency")
            yield Button("Remove", compact=True, classes="remove-machine")
        with Horizontal(classes="machine-fields"):
            yield Label("url")
            yield Input(m.url, placeholder="http://100.64.0.2:8765", compact=True, classes="machine-url")

    def read(self, index: int) -> Machine:
        return Machine(
            name=self.query_one(".machine-name", Input).value.strip(),
            url=self.query_one(".machine-url", Input).value.strip(),
            concurrency=number(self.query_one(".machine-concurrency", Input).value, f"machine {index} concurrency"),
        )


class SettingsScreen(Screen[bool]):
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (110, "-wide")]
    BINDINGS = [Binding("ctrl+s", "save", "Save"), Binding("escape", "dismiss(False)", "Cancel")]

    def compose(self) -> ComposeResult:
        cfg = self.app.cfg
        themes = sorted(self.app.dark_themes())
        theme = cfg.look.theme if cfg.look.theme in themes else DARK.name
        with VerticalScroll(id="settings-body"):
            with Vertical(id="stage-box"):
                yield Static("SOLVER STAGES", classes="sec-kicker", markup=False)
                with Vertical(id="stages"):
                    for s in cfg.stages:
                        yield StagePanel(s)
                yield Button("+ Add stage", id="add", compact=True)
            with Vertical(id="rest"):
                yield from self.compose_rest(cfg, themes, theme)
        with Horizontal(classes="bar"):
            yield Button("Save", variant="primary", id="save", compact=True)
            yield Button("Save, also for new events", id="default", compact=True)
            yield Button("Cancel", id="cancel", compact=True)
            yield Static("", id="error", markup=False)
        yield Footer(show_command_palette=False)

    def compose_rest(self, cfg: PlayConfig, themes: list[str], theme: str) -> ComposeResult:
        with Vertical(classes="section") as box:
            box.border_title = "Limits and filters"
            yield from limit_rows(cfg)
            yield row("Token limit", Input(str(cfg.limits.global_tokens), id="global_tokens", compact=True),
                      Label("0 = no limit", classes="note"))
        with Vertical(classes="section") as box:
            box.border_title = "Options"
            yield Check("Learn from finished challenges", cfg.options.memory, id="memory",
                        compact=True)
            yield Check("Write writeups, solved or not", cfg.options.writeup, id="writeup", compact=True)
            yield Check("Let a model explain them (uses tokens)", cfg.options.writeup_ai, id="writeup_ai", compact=True)
            yield row("No writeup", Input(", ".join(cfg.options.writeup_skip), id="writeup_skip", compact=True,
                                          placeholder="categories to leave out, for example: misc, osint"))
            yield Check("Allow racing two models on one challenge", cfg.options.race, id="race", compact=True)
        with Vertical(classes="section") as box:
            box.border_title = "Worker machines"
            yield Static(
                "Added or removed machines apply on next start. Key comes from env CTFSOLVE_WORKER_KEY.",
                classes="note", markup=False,
            )
            with Vertical(id="machines"):
                for m in cfg.machines:
                    yield MachinePanel(m)
            yield Button("+ Add machine", id="add-machine", compact=True)
        with Vertical(classes="section") as box:
            box.border_title = "Look"
            yield row("Design", Select([(f"{d.name}: {d.about}", d.name) for d in designs.DESIGNS.values()],
                                       value=self.app.design.name, allow_blank=False, id="design", compact=True))
            yield Static("Theme and accent belong to the classic design.", classes="note", markup=False)
            yield row("Theme", Select([(t, t) for t in themes], value=theme, allow_blank=False, id="theme",
                                      compact=True))
            yield row("Accent", Input(cfg.look.accent, id="accent", compact=True),
                      Static("", id="accent-swatch", markup=False),
                      Label("like #7dd3fc", classes="note"))

    def restyle(self) -> None:
        self.query_one("#design", Select).value = self.app.design.name

    def on_mount(self) -> None:
        self.renumber()
        self.update_swatch(self.app.cfg.look.accent)
        if self.app.animation_level != "none":
            body = self.query_one("#settings-body")
            body.styles.opacity = 0.55
            body.styles.offset = (0, 1)
            body.styles.animate("opacity", value=1.0, duration=0.20, easing="out_cubic")
            body.styles.animate("offset", value=HOME, duration=0.20, easing="out_cubic")

    @on(Input.Changed, "#accent")
    def accent_typed(self, event: Input.Changed) -> None:
        self.update_swatch(event.value.strip())

    def update_swatch(self, value: str) -> None:
        sw = self.query_one("#accent-swatch", Static)
        if HEX_RE.fullmatch(value):
            sw.update(Text("  ██  ", style=value))
        else:
            sw.update(Text("  ··  ", style=DIM))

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

    @on(Button.Pressed, "#add-machine")
    async def add_machine(self) -> None:
        await self.query_one("#machines").mount(MachinePanel(Machine()))

    @on(Button.Pressed, ".remove-machine")
    async def remove_machine(self, event: Button.Pressed) -> None:
        await next(p for p in event.button.ancestors if isinstance(p, MachinePanel)).remove()

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(False)

    def read(self) -> PlayConfig:
        cfg = copy.deepcopy(self.app.cfg)       # keeps everything that has no field here
        cfg.stages = [p.read() for p in self.query(StagePanel)]
        cfg.machines = [p.read(i) for i, p in enumerate(self.query(MachinePanel), 1)]
        read_limits(self, cfg)
        cfg.limits.global_tokens = number(self.query_one("#global_tokens", Input).value, "token limit")
        cfg.options.memory = self.query_one("#memory", Checkbox).value
        cfg.options.writeup = self.query_one("#writeup", Checkbox).value
        cfg.options.writeup_ai = self.query_one("#writeup_ai", Checkbox).value
        cfg.options.writeup_skip = names(self.query_one("#writeup_skip", Input).value)
        cfg.options.race = self.query_one("#race", Checkbox).value
        cfg.look.design = self.query_one("#design", Select).value
        cfg.look.theme = self.query_one("#theme", Select).value
        cfg.look.accent = self.query_one("#accent", Input).value.strip()
        if not HEX_RE.fullmatch(cfg.look.accent):
            raise ConfigError("accent: use a colour like #7dd3fc")
        return cfg.validate()

    @on(Button.Pressed, "#save")
    async def save_pressed(self) -> None:
        await self.action_save()

    @on(Button.Pressed, "#default")
    async def default_pressed(self) -> None:
        await self.action_save(default=True)

    async def action_save(self, default: bool = False) -> None:
        try:
            cfg = self.read()
            if default:
                config.save_defaults(cfg)
            await self.app.apply_config(cfg)
        except (ConfigError, OSError) as e:
            self.query_one("#error", Static).update(clean(e))
        except Exception as e:
            log.error("saving settings failed: %s", type(e).__name__)
            self.query_one("#error", Static).update(f"Could not apply the settings ({type(e).__name__})")
        else:
            self.dismiss(True)


# dashboard ---------------------------------------------------------------------------------

def dollars(limit: float) -> str:
    return f"${limit:.2f}".removesuffix(".00")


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
    last_event_ts: float = 0.0     # updated strictly when this solver really emits activity
    trace: deque[float] = field(default_factory=lambda: deque(maxlen=TRACE_LEN))
    shown: list = field(default_factory=list)
    sessions: set[int] = field(default_factory=set)     # stages with a running model session; two in a race

    @property
    def live(self) -> int:
        return len(self.sessions) or int(self.status in (Status.SOLVING, Status.TRIAGE))

    def order(self) -> tuple:
        return RANK[self.status], self.category.lower(), self.points, self.name.lower(), self.cid

    def bump(self, energy: float, ts: float) -> None:
        self.trace.append(energy)
        self.last_event_ts = max(self.last_event_ts, ts)


class StatusCell(Text):
    """Carries the row's sort key, because DataTable.sort only hands over cell values."""
    order: tuple = ()


class SolverLane(Static):
    """One live hero card representing an active or just-exiting solver."""

    def __init__(self, cid: str) -> None:
        super().__init__(classes="lane")
        self.cid = cid
        self.can_focus = False

    def on_click(self) -> None:
        if isinstance(self.screen, Dashboard):
            self.screen.select_challenge(self.cid)
            self.screen.open_log(self.cid)


class LogScreen(Screen):
    """Everything the models did on one challenge, also in earlier runs, and in most designs what is known about it."""
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (110, "-wide")]
    BINDINGS = [Binding("escape,q,l", "app.pop_screen", "Back", key_display="esc"),
                Binding("w", "writeup", "Log/writeup")]

    def __init__(self, cid: str, title: Text, writeup: Path | None = None) -> None:
        super().__init__()
        self.cid, self.head, self.writeup = cid, title, writeup
        self.read: dict[Path, int] = {}
        self.last: Path | None = None

    def compose(self) -> ComposeResult:
        yield Static(self.head, id="only-head")
        with Vertical(id="pages"):
            with VerticalScroll(id="facts"):
                yield Static(id="facts-text", markup=False)
            yield RichLog(id="only-log", max_lines=20_000, min_width=10, wrap=True)
            with VerticalScroll(id="only-writeup"):
                yield Markdown(open_links=False)    # it quotes the challenge, which is not to be trusted
        yield Footer(show_command_palette=False, compact=True)

    def on_mount(self) -> None:
        self.query_one("#only-log").focus()
        self.name_frames()
        self.poll()
        if not self.read:
            self.query_one("#only-log", RichLog).write(Text("No model has worked on this challenge yet.", style=DIM))
        self.set_interval(0.5, self.poll)

    def name_frames(self) -> None:
        for selector, name in (("#facts", "Overview"), ("#only-log", "Solver log"), ("#only-writeup", "Writeup")):
            self.query_one(selector).border_title = designs.title(LOOK, 40, [name])

    def restyle(self) -> None:
        self.name_frames()
        self.read, self.last = {}, None
        self.query_one("#only-log", RichLog).clear()
        self.poll()

    async def action_writeup(self) -> None:
        log_, page = self.query_one("#only-log"), self.query_one("#only-writeup")
        if not page.display:
            try:
                text = self.writeup.read_text(errors="replace")
            except (AttributeError, OSError):
                return self.app.notify("No writeup yet. It is written when the work on the challenge ends.", severity="warning")
            await page.query_one(Markdown).update("\n".join(clean(line) for line in text.splitlines()))
        page.display, log_.display = not page.display, page.display
        (page if page.display else log_).focus()

    def poll(self) -> None:
        dash = next((s for s in self.app.screen_stack if isinstance(s, Dashboard)), None)
        if dash and self.cid in dash.rows:
            self.query_one("#facts-text", Static).update(dash.notes(self.cid))
        box = self.query_one("#only-log", RichLog)
        end = not self.read or box.is_vertical_scroll_end      # do not pull the reader away from older lines
        for path in self.app.controller.transcripts(self.cid):
            if not self.read:
                box.clear()
            try:
                with open(path, "rb") as f:
                    at = f.seek(self.read.get(path, max(0, path.stat().st_size - TRANSCRIPT)))
                    data = f.read(TRANSCRIPT)
            except OSError:
                continue
            data = data[:data.rfind(b"\n") + 1]       # a line still being written comes next time
            self.read[path] = at + len(data)
            if data and path != self.last:
                self.last = path
                box.write(Text(f"── stage {path.stem.rpartition('-s')[2]} ──", style=f"bold {DIM}"), scroll_end=end)
            for line in data.decode(errors="replace").splitlines():
                style = self.app.accent if line.startswith("$ ") else DIM if line.startswith(("[exit ", "== ")) else ""
                box.write(Text(clean(line), style=style), scroll_end=end)


class ChatScreen(Screen):
    """Talk to Claude about the run or anything else, and let it act on the run. It goes on while this screen is closed."""
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (110, "-wide")]
    BINDINGS = [Binding("escape", "back", "Stop or back"), Binding("ctrl+b", "app.pop_screen", "Back, keep working", priority=True)]

    def __init__(self, cid: str | None, name: str, first: str = "") -> None:
        super().__init__()
        self.cid, self.about, self.drawn, self.first = cid, name, None, first

    PROMPT = "Ask, or say what to do: hint, retry, skip, pause, settings, run a command... enter sends, /help"

    def compose(self) -> ComposeResult:
        yield Static(id="only-head", markup=False)
        with Horizontal(id="talk"):
            yield RichLog(id="only-log", min_width=10, wrap=True)
            with VerticalScroll(id="context"):
                yield Static(id="context-text", markup=False)
        with Horizontal(id="answer-row"):
            for label, name, variant in (("Yes", "yes", "success"), ("No", "no", "error")):
                button = Button(label, id=name, variant=variant, compact=True)
                button.can_focus = False                # the keys stay with the input
                yield button
            yield Static("or type yes or no", classes="note")
        with Horizontal(id="say-row"):
            yield Input(placeholder=self.PROMPT, id="say", compact=True)
        yield Footer(show_command_palette=False, compact=True)

    def on_mount(self) -> None:
        say = self.query_one("#say", Input)
        say.focus()
        if self.first:                      # typed into the prompt of the dashboard
            say.value = self.first
            self.call_after_refresh(say.action_submit)
        self.restyle()
        self.set_interval(0.2, self.draw)

    def restyle(self) -> None:
        self.drawn = None
        self.query_one("#only-log").border_title = designs.title(LOOK, 60, ["Claude CTF assistant"])
        self.query_one("#context").border_title = designs.title(LOOK, 40, ["Run"])
        self.draw()

    def action_back(self) -> None:
        if self.app.chat.busy:
            self.app.chat.stop()
        else:
            self.app.pop_screen()

    def draw(self) -> None:
        chat = self.app.chat
        dash = next((s for s in self.app.screen_stack if isinstance(s, Dashboard)), None)
        if dash and self.query_one("#context").display:
            text = designs.context(dash, chat, self.size.width - 6)
            if text != getattr(self, "beside", None):
                self.beside = text
                self.query_one("#context-text", Static).update(text)
        question = chat.pending[0] if chat.pending else ""
        self.query_one("#answer-row").display = bool(question)
        now = (len(chat.history), chat.history[-1:], chat.busy, question, self.size.width)
        if now == self.drawn:
            return
        self.drawn = now
        self.query_one("#only-head", Static).update(
            "Chat" + (f"  about {self.about}" if self.about else "") + f"   {chat.tokens:,} tokens, ${chat.usd:.3f}")
        box = self.query_one("#only-log", RichLog)
        box.clear()
        for who, text in chat.history:
            if who == "tool":
                call, _, result = text.partition("\n")
                box.write(Text.assemble(("● ", GOOD), (call, "bold"), (f"\n  └ {result or 'working...'}\n", DIM)))
                continue
            box.write(Text(who, style=f"bold {self.app.accent if who == 'you' else BAD if who == 'error' else GOOD}"))
            box.write(Text(text + "\n"))
        if question:
            box.write(Text(f"? {question}", style=f"bold {WARN}"))
        elif chat.busy:
            box.write(Text("thinking... (esc stops it)", style=DIM))

    @on(Button.Pressed, "#yes, #no")
    def answered(self, event: Button.Pressed) -> None:
        self.app.chat.answer(event.button.id == "yes")

    @on(Input.Submitted, "#say")
    async def say(self, event: Input.Submitted) -> None:
        text, chat = event.value.strip(), self.app.chat
        if chat.pending:
            if text.lower() in ("y", "yes", "n", "no"):
                event.input.clear()
                chat.answer(text.lower() in ("y", "yes"))
            else:
                self.app.notify("Answer the question first: yes or no", severity="warning")
        elif text and chat.busy:
            self.app.notify("Still answering; esc stops it", severity="warning")
        elif text.startswith("/"):
            event.input.clear()
            self.app.notify(await chat.command(text), markup=False)
            self.drawn = None
        elif text:
            event.input.clear()
            # on the app, so an answer still arrives after this screen is closed
            self.app.run_worker(self.app.chat.ask(text, snapshot(self.app.controller.db.con, self.cid)))


class Splitter(Static):
    """The border between two sections. Drag it to resize them, double-click it to undo that."""
    can_focus = False

    def __init__(self, id: str, column: bool = False, after: bool = True) -> None:
        """In a layout of designs.py it belongs to the section in its id, which it comes after or before."""
        super().__init__("", id=id, classes="-column" if column else "")
        self.column, self.after = column, after
        self.dragging = False

    def on_mouse_down(self) -> None:
        self.dragging = True
        self.capture_mouse()

    def on_mouse_move(self, event) -> None:
        if self.dragging:
            self.screen.drag(self.id, int(event.screen_x), int(event.screen_y))

    def on_mouse_up(self) -> None:
        if self.dragging:
            self.dragging = False
            self.release_mouse()
            self.screen.keep_layout()

    def on_click(self, event) -> None:
        if event.chain == 2:
            self.screen.drag(self.id, None, None)
            self.screen.keep_layout()


class Dashboard(Screen):
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (110, "-wide")]
    VERTICAL_BREAKPOINTS = [(0, "-short"), (42, "-tall")]
    BINDINGS = [
        Binding("p", "pause", "Pause"), Binding("s", "act('skip')", "Skip"), Binding("r", "act('retry')", "Retry"),
        Binding("x", "act('race')", "Race"), Binding("h", "ask('hint')", "Hint"), Binding("f", "ask('submit')", "Flag"),
        Binding("o", "open", "Open"), Binding("w", "window", "Win"), Binding("l", "detail", "Log"),
        Binding("a", "chat", "Chat"), Binding("c", "settings", "Conf"), Binding("q", "app.quit", "Quit"),
        Binding("d", "app.design", "Design"),
        Binding("n", "check", show=False), Binding("t", "waves", show=False),       # on the buttons
        Binding("escape", "detail(False)", show=False), Binding("slash", "prompt", show=False),
        Binding("1", "view(1)", "View", key_display="1-4"),
        *(Binding(str(n), f"view({n})", show=False) for n in (2, 3, 4)),
    ]
    VIEWS = {1: "everything", 2: "solvers", 3: "challenges", 4: "logs"}
    COLUMNS = ("Status", "Category", "Name", "Pts", "Stage/model", "Turns", "Tokens", "Action")
    NARROW_LABELS = ("Status", "Cat", "Name", "Pts", "Stage", "T", "Tok", "Action")

    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[str, Row] = {}
        self.logs: dict[str, deque[Text]] = {}
        self.feed: deque[Text] = deque(maxlen=FEED_LINES)
        self.fresh_log: deque[Text] = deque(maxlen=LOG_LINES)
        self.fresh_feed: deque[Text] = deque(maxlen=FEED_LINES)
        self.dirty: set[str] = set()
        self.log_cid: str | None = None
        self.log_width = self.feed_width = self.table_width = 0
        self.table_narrow: bool | None = None
        self.tokens, self.cost = 0, 0.0
        self.shown_tokens, self.shown_cost, self.shown_score = 0.0, 0.0, 0.0
        self.buckets: dict[int, int] = {}
        self.score: dict = {}
        self.download = ""
        self.unknown = False
        self.synced = 0.0
        self.painted: dict[str, object] = {}
        self.spinner_shown: dict[str, tuple[str, str]] = {}
        self.lane_widgets: dict[str, SolverLane] = {}
        self.lane_painted: dict[str, tuple] = {}
        self.exiting_lanes: dict[str, tuple[Status, float, float, int, str]] = {}  # cid -> (status, start, until, pts, model)
        self.lane_cols = 0
        self.view = 1
        self.titled: dict[str, str] = {}
        self.built: tuple[str, int] | None = None       # design and view whose own layout is on the screen
        self.rebuilding = self.loaded = False
        self.chosen: str | None = None                  # the selected challenge while there is no table
        self.sizes: dict[str, int] = {}         # "<view>:<splitter>" -> cells, only where the operator dragged
        self.phase = 0.0
        self.anim_frame = 0
        self.celebration: tuple[str, int, str, float, float] | None = None
        self.celebration_queue: deque[tuple[str, int, str]] = deque(maxlen=12)

    @property
    def ctl(self) -> Controller:
        return self.app.controller

    @property
    def animated(self) -> bool:
        return self.app.animation_level != "none"

    def compose(self) -> ComposeResult:
        if not self.loaded:
            saved, self.loaded = self.ctl.db.get("layout", {}), True
            self.sizes = dict(saved.get("sizes", {}))
            self.view = saved.get("view", 1) if saved.get("view") in self.VIEWS else 1
        self.built = self.wanted()
        if self.built:
            yield from self.compose_layout(designs.LAYOUTS[self.built[0]][self.built[1]])
        else:
            yield from self.compose_stack()

    SECTIONS = {"head": "#head", "pipeline": "#pipeline", "waves": "#waves", "countdown": "#countdown", "lanes": "#lanes",
                "table": "#table", "rate": "#rate-box", "notes": "#notes-box", "log-head": "#log-head", "log": "#log",
                "feed": "#feed-wrap", "quick": "#quick"}

    def compose_layout(self, nodes: list) -> ComposeResult:
        """The arrangement of a design. Sections it leaves out exist unseen, so nothing that draws has to care."""
        yield from self.section_widgets("countdown")
        yield from self.compose_nodes(nodes)
        used = {name for name, _, _ in designs.parts(nodes)} | {"countdown"}
        with Vertical(id="unused"):
            for name in self.SECTIONS:
                if name not in used:
                    yield from self.section_widgets(name)
        yield Static(id="celebrate")
        yield Footer(show_command_palette=False, compact=True)

    def compose_nodes(self, nodes: list, across: bool = False) -> ComposeResult:
        for name, size, *inner in nodes:
            if name == "|":
                yield Splitter(f"split-{size}", across, inner[0])
            elif name in ("row", "col"):
                with (Horizontal if name == "row" else Vertical)(id=inner[0]):
                    yield from self.compose_nodes(inner[1], name == "row")
            else:
                yield from self.section_widgets(name)

    def section_widgets(self, name: str) -> ComposeResult:
        if name in ("head", "pipeline", "countdown", "log-head"):
            yield Static(id=name)
        elif name == "waves":
            yield from self.compose_waves()
        elif name == "lanes":
            yield from self.compose_lanes()
        elif name == "table":
            yield DataTable(id="table", cursor_type="row", cell_padding=0, zebra_stripes=False)
        elif name == "rate":
            with Vertical(id="rate-box"):
                yield Static(id="rate-head")
                yield Static(id="scope")
        elif name == "notes":
            with VerticalScroll(id="notes-box"):
                yield Static(id="notes")
        elif name == "log":
            yield RichLog(id="log", max_lines=LOG_LINES * 4, min_width=10, wrap=True)
        elif name == "feed":
            with Vertical(id="feed-wrap"):
                yield Static(id="feed-bar")
                yield RichLog(id="feed", max_lines=FEED_LINES * 2, min_width=10, wrap=True)
        elif name == "quick":
            yield Input(placeholder="Ask Claude, or tell it what to do   (press / to type here, esc to leave)", id="quick")

    def compose_waves(self) -> ComposeResult:
        with Horizontal(id="waves"):
            for label, name in (("Check for new challenges (n)", "check-now"), ("Wave times (t)", "wave-times")):
                button = Button(label, id=name, compact=True)
                button.can_focus = False            # the keys stay with the table
                yield button
            yield Static(id="wave-text")

    def compose_lanes(self) -> ComposeResult:
        with Vertical(id="lanes", classes="-empty"):
            yield Static(id="lanes-head")
            with VerticalScroll(id="lanes-scroll"):
                yield Container(id="lanes-grid", classes="-cols-3")

    def compose_stack(self) -> ComposeResult:
        """Everything below each other: classic, control, and every design in a small window."""
        for name in ("head", "pipeline", "waves", "countdown"):
            yield from self.section_widgets(name)
        yield Static(id="celebrate")
        yield from self.section_widgets("lanes")
        yield Splitter("split-lanes")
        with Horizontal(id="main"):
            yield from self.section_widgets("table")
            yield Splitter("split-side", column=True)
            with Vertical(id="side"):
                for name in ("rate", "notes", "log-head", "log"):
                    yield from self.section_widgets(name)
        yield Splitter("split-bottom")
        with Horizontal(id="bottom"):
            yield from self.section_widgets("feed")
            with Vertical(id="rate-mini"):
                yield Static(id="rate-mini-head")
                yield Static(id="spark-mini")
                yield Static(id="rate-mini-peak")
        yield Footer(show_command_palette=False, compact=True)

    def on_mount(self) -> None:
        self.query_one("#table").focus()
        self.show_view(self.view)
        if self.animated:
            for w in self.query("#head, #main, #middle"):
                w.styles.opacity = 0.55
                w.styles.animate("opacity", value=1.0, duration=0.22, easing="out_cubic")
        self.call_after_refresh(self.tick)
        self.set_interval(TICK, self.tick)
        self.set_interval(ANIM_TICK, self.anim_tick)

    def on_resize(self) -> None:
        if not self.is_mounted:
            return
        self.painted.clear()
        self.lane_painted.clear()
        if not self.has_class("-narrow"):
            for w in self.query("#table, #side"):
                w.styles.offset = (0, 0)
                w.styles.opacity = 1.0
        self.call_after_refresh(self.settle)

    # design -----------------------------------------------------------------------------
    # what designs.py needs from here
    clean, human, age_label = staticmethod(clean), staticmethod(human), staticmethod(age_label)
    category_colour = staticmethod(category_colour)
    status = STATUS

    @property
    def framed(self) -> bool:
        """Drawn by designs.py. Small windows and the classic design are drawn here."""
        return not LOOK.classic and (self.size.width or self.app.size.width) >= 110

    def event_label(self) -> str:
        return clean(self.app.event_name, 30) or "ctfsolve"

    def entitle(self, selector: str, title: Text) -> None:
        if self.titled.get(selector) != title:
            self.titled[selector] = title
            self.query_one(selector).border_title = title

    def section(self, selector: str, drawn: tuple[Text, Text]) -> None:
        """A title in the border, or above the content in a design without borders."""
        title, text = drawn
        if LOOK.frames:
            self.entitle(selector, title)
        self.paint(selector, text)

    def restyle(self) -> None:
        """Everything was drawn in another design: draw it again. Selection, view and sizes stay."""
        for cache in (self.painted, self.titled, self.lane_painted, self.spinner_shown):
            cache.clear()
        self.table_width = self.feed_width = self.log_width = 0
        self.log_cid = None
        self.settle()

    def wanted(self) -> tuple[str, int] | None:
        """The layout that belongs on the screen now; None is the stack."""
        return (LOOK.name, self.view) if self.framed and LOOK.name in designs.LAYOUTS else None

    def settle(self) -> None:
        """Bring the sections where the design, the view and the window want them."""
        if self.wanted() != self.built:
            self.run_worker(self.rebuild())
        else:
            self.place()
            self.call_after_refresh(self.tick)

    async def rebuild(self) -> None:
        """Compose another layout. What was shown lives in this object, not in the widgets, so nothing is lost."""
        if self.rebuilding or self.wanted() == self.built:
            return
        self.chosen, typed = self.selected(), "".join(i.value for i in self.query("#quick").results(Input))
        self.rebuilding = True
        try:
            while self.wanted() != self.built:          # it can change again meanwhile
                self.lane_widgets.clear()
                await self.recompose()
        finally:
            self.rebuilding = False
        self.lane_cols = 0
        for box in self.query("#quick").results(Input):
            box.value = typed
        self.restyle()
        self.focus_table()

    def focus_table(self) -> None:
        if not self.rebuilding:                 # rebuild() does it at its end
            self.query_one("#table").focus()

    def width_of(self, selector: str) -> int:
        return self.query_one(selector).outer_size.width or self.size.width

    def recolour(self, change: Callable[[Text], None]) -> None:
        for line in {id(t): t for lines in (self.feed, self.fresh_feed, self.fresh_log, *self.logs.values()) for t in lines}.values():
            change(line)

    # layout -----------------------------------------------------------------------------

    def show_view(self, n: int) -> None:
        self.view = n if n in self.VIEWS else 1
        for i in self.VIEWS:
            self.set_class(i == self.view, f"-view-{i}")
        self.settle()

    def action_view(self, n: int) -> None:
        if n == 2 and self.has_class("-narrow"):
            return self.tell("The solver view needs a window of 110 columns", "warning")
        self.show_view(n)
        if n != 2:
            self.focus_table()
        self.keep_layout()

    def keep_layout(self) -> None:
        self.ctl.db.put("layout", {"view": self.view, "sizes": self.sizes})

    def drag(self, splitter: str, x: int | None, y: int | None) -> None:
        """Move a border to this place on the screen, or back to where it belongs."""
        if self.rebuilding or not self.query(f"#{splitter}"):
            return
        key = self.size_key(splitter)
        if x is None:
            self.sizes.pop(key, None)
        elif self.built:
            bar = self.query_one(f"#{splitter}", Splitter)
            name = splitter.removeprefix("split-")
            box = self.query_one(self.SECTIONS.get(name, f"#{name}")).region
            at, start, end = (x, box.x, box.right) if bar.column else (y, box.y, box.bottom)
            self.sizes[key] = at - start if bar.after else end - at - 1
        elif splitter == "split-lanes":
            self.sizes[key] = y - self.query_one("#lanes").region.y
        elif splitter == "split-side":
            self.sizes[key] = self.query_one("#main").region.right - x - 1
        else:
            self.sizes[key] = self.query_one("#bottom").region.bottom - y - 1
        self.place()

    def size_key(self, splitter: str) -> str:
        return ":".join(map(str, (*(self.built or (self.view,)), splitter)))

    def place(self) -> None:
        """Apply the dragged sizes of this view, within what the window has room for."""
        if self.rebuilding:
            return
        width, height = self.app.size.width, self.app.size.height
        if self.built:
            for name, size, across in designs.parts(designs.LAYOUTS[self.built[0]][self.built[1]]):
                key = self.size_key(f"split-{name}")
                if key in self.sizes:
                    least, most = (24, width - 40) if across else (3, height - 14)
                    size = self.sizes[key] = max(least, min(self.sizes[key], max(least, most)))
                styles = self.query_one(self.SECTIONS.get(name, f"#{name}")).styles
                styles.width, styles.height = (size, "100%") if across else ("100%", size)
            return
        most = {"split-lanes": height - 18, "split-side": width - 40, "split-bottom": height - 18}
        for splitter, (selector, rule, least) in {"split-lanes": ("#lanes", "height", 3), "split-side": ("#side", "width", 24),
                                                  "split-bottom": ("#bottom", "height", 3)}.items():
            size = self.sizes.get(key := f"{self.view}:{splitter}")
            if size is not None:
                size = self.sizes[key] = max(least, min(size, max(least, most[splitter])))
            unused = self.has_class("-narrow") or splitter == "split-lanes" and not self.lane_widgets
            setattr(self.query_one(selector).styles, rule, None if unused else size)

    def on_screen_resume(self) -> None:
        if self.is_mounted:
            self.painted.clear()
            self.lane_painted.clear()
            self.spinner_shown.clear()
            self.dirty = set(self.rows)
            self.call_after_refresh(self.tick)

    # events -> state ------------------------------------------------------------------

    def tick(self) -> None:
        if self.rebuilding or not self.is_mounted:
            return
        if self.wanted() != self.built:         # drawing for a layout that is not on the screen yet
            return self.settle()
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
        if not self.animated:
            self.snap_counters()
        elif self.shown_tokens == 0 and self.tokens > 0:
            self.shown_tokens, self.shown_cost = float(self.tokens), self.cost
        self.draw_table()
        self.sync_lanes(now)
        self.draw_lanes(now)
        self.draw_side()
        self.draw_feed()
        self.draw_live_widgets(now)

    def anim_tick(self) -> None:
        if not self.is_current or not self.animated or self.rebuilding or self.wanted() != self.built:
            return
        self.phase += ANIM_TICK
        self.anim_frame += 1
        if not self.app.app_focus and self.anim_frame % BLURRED:
            return
        now = time.time()
        self.ease_counters()
        self.draw_live_widgets(now)
        self.draw_active_status(now)            # never sorts or moves the cursor
        self.draw_lanes(now)

    def ease_counters(self) -> None:
        self.shown_tokens = tui_art.approach(self.shown_tokens, float(self.tokens), 0.28)
        self.shown_cost = tui_art.approach(self.shown_cost, self.cost, 0.28)
        raw_score = self.score.get("score", 0)
        if type(raw_score) in (int, float):
            self.shown_score = tui_art.approach(self.shown_score, float(raw_score), 0.3)

    def snap_counters(self) -> None:
        self.shown_tokens = float(self.tokens)
        self.shown_cost = self.cost
        raw_score = self.score.get("score", 0)
        if type(raw_score) in (int, float):
            self.shown_score = float(raw_score)

    def draw_live_widgets(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.draw_head(now)
        self.draw_pipeline()
        self.draw_scope(now)
        self.draw_celebration(now)
        self.draw_feed_bar(now)
        self.draw_log_head()

    def sync(self) -> None:
        db = self.ctl.db
        for c in db.chals():
            r = self.rows.setdefault(c.id, Row(c.id))
            s = db.state(c.id)
            r.name, r.category, r.points = clean(c.name, 120), clean(c.category, 30), c.points
            r.status, r.stage = Status(s["status"]), s["stage"]
            r.action = r.action or clean(s["reason"])
            if r.status in (Status.SOLVED, Status.SKIPPED):
                r.sessions.clear()              # in case the end of one was dropped from a full queue
            self.dirty.add(c.id)

        # Subtract usage events still waiting in queues[0] so draining them later cannot double-count.
        pending_tok: dict[str, int] = {}
        pending_all_tok = 0
        pending_cost = 0.0
        for ev in self.app.queues[0]:
            if ev.kind == "usage":
                n, c = _usage_delta(ev)
                pending_all_tok += n
                pending_cost += c
                if ev.chal_id:
                    pending_tok[ev.chal_id] = pending_tok.get(ev.chal_id, 0) + n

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
                r.tokens = max(r.tokens, max(0, n - pending_tok.get(cid, 0)))
                r.turns = turns[cid] if r.turns is None else r.turns
        self.tokens = max(self.tokens, max(0, sum(tokens.values()) - pending_all_tok))
        self.cost = max(self.cost, max(0.0, cost - pending_cost))

    def _enqueue_celebration(self, name: str, pts: int, model: str, now: float) -> None:
        self.celebration_queue.append((name, pts, model))
        if self.celebration is None:
            self._pop_celebration(now)

    def _pop_celebration(self, now: float) -> None:
        if not self.celebration_queue:
            self.celebration = None
            return
        name, pts, model = self.celebration_queue.popleft()
        dur = CELEBRATE_BURST if self.celebration_queue else CELEBRATE
        self.celebration = (name, pts, model, now, now + dur)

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
            prev_status = r.status
            if "status" in d:
                r.status = Status(d["status"])
            if d.get("stage") is not None:
                r.stage = int(d["stage"])
            if d.get("model"):
                r.model = clean(d["model"], 60)
            if d.get("backend"):
                r.sessions.add(r.stage)
            if d.get("turns") is not None:
                r.turns = int(d["turns"])
            if text := d.get("action") or d.get("reason"):
                r.action = clean(text)
            if r.live:
                self.exiting_lanes.pop(cid, None)
            elif self.animated and prev_status in (Status.SOLVING, Status.TRIAGE) and r.status is not Status.SOLVED:
                self.exiting_lanes[cid] = (r.status, now, now + LANE_EXIT, r.points, r.model.removeprefix("claude-"))
            if d.get("reason") or r.status is Status.NEEDS_YOU and "status" in d:
                symbol, label, colour = STATUS[r.status]
                self.say(stamp, f"{symbol} {who}: {label}. {clean(d.get('reason', ''))}", colour)
        elif ev.kind == "stage_end" and r:
            r.sessions.discard(d.get("stage"))
        elif ev.kind == "usage":
            n, cost_delta = _usage_delta(ev)
            self.tokens += n
            self.cost += cost_delta
            bucket = int(ev.ts // BUCKET)
            self.buckets[bucket] = self.buckets.get(bucket, 0) + n
            if r:
                r.tokens += n
                r.model = r.model or clean(d.get("model", ""), 60)
                if n > 0:
                    r.bump(math.log10(n + 10.0), ev.ts)
        elif ev.kind == "run" and r:
            r.action = "$ " + clean(d.get("cmd", ""))
            r.bump(3.2 if d.get("exit_code") == 0 else 4.2, ev.ts)
            self.write(cid, stamp, r.action, self.app.accent)
            code = d.get("exit_code")
            self.write(cid, "", f"exit {clean(code, 20)}, {clean(d.get('chars', 0), 20)} chars. "
                                f"{clean(d.get('preview', ''))}", DIM if code == 0 else WARN)
        elif ev.kind == "log":
            lines = [t for t in str(d.get("text", ""))[:8000].splitlines()[:40] if t.strip()]
            if r and lines:
                r.bump(1.6, ev.ts)
            for i, line in enumerate(lines):
                if r:
                    self.write(cid, "" if i else stamp, clean(line, 1000))
                else:
                    self.say("" if i else stamp, clean(line), DIM)
        elif ev.kind == "submit":
            status = clean(d.get("status", ""), 30)
            good = status in ("correct", "already_solved")
            self.say(
                stamp,
                f"{'✓' if good else '×' if status == 'wrong' else '!'} {who}: flag "
                f"{clean(d.get('masked', ''), 80)} {status.replace('_', ' ')}",
                GOOD if good else BAD if status == "wrong" else WARN,
            )
        elif ev.kind == "solved" and r:
            r.status, r.flash_until, r.action = Status.SOLVED, now + FLASH, "flag accepted"
            pts = int(d.get("points") or r.points or 0) if str(d.get("points", r.points)).isdigit() else r.points
            by = clean(d.get("model") or d.get("by") or "", 60)
            short_by = by.removeprefix("claude-")
            self._enqueue_celebration(r.name, pts, short_by, now)
            if self.animated:
                self.exiting_lanes[cid] = (Status.SOLVED, now, now + LANE_SOLVED_EXIT, pts, short_by)
            self.say(stamp, f"✓ SOLVED {who}, {r.points} points{', ' + by if by else ''}", f"bold {GOOD}")
        elif ev.kind == "score":
            self.score.update(d)
            raw = d.get("score")
            if type(raw) in (int, float) and not self.animated:
                self.shown_score = float(raw)
        elif ev.kind == "download":
            done, total = int(d.get("done") or 0), int(d.get("total") or 0)
            self.download = f"sync {done}/{total}" if done < total else ""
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

    # hero solver lanes (wide only) --------------------------------------------------------

    def _lane_order(self, now: float) -> tuple[list[str], int]:
        expired = [cid for cid, info in self.exiting_lanes.items() if now >= info[2]]
        for cid in expired:
            del self.exiting_lanes[cid]
        active = [
            r for r in self.rows.values()
            if r.live or r.cid in self.exiting_lanes
        ]
        active.sort(key=lambda r: (
            0 if r.status is Status.SOLVING else 1 if r.status is Status.TRIAGE
            else 2 if self.exiting_lanes.get(r.cid, (None,))[0] is Status.SOLVED else 3,
            r.name.lower(), r.cid,
        ))
        overflow = max(0, len(active) - MAX_LANES)
        return [r.cid for r in active[:MAX_LANES]], overflow

    def sync_lanes(self, now: float) -> None:
        lanes = self.query_one("#lanes", Vertical)
        width = self.size.width or self.app.size.width or 80
        if width < 110:
            return
        wanted, overflow = self._lane_order(now)
        wanted_set = set(wanted)
        grid = self.query_one("#lanes-grid", Container)

        # Remove departed lanes
        for cid in list(self.lane_widgets):
            if cid not in wanted_set:
                self.lane_widgets.pop(cid).remove()
                self.lane_painted.pop(cid, None)

        # Mount newly arrived lanes with subtle entrance fade
        for cid in wanted:
            if cid not in self.lane_widgets:
                card = SolverLane(cid)
                self.lane_widgets[cid] = card
                grid.mount(card)
                if self.animated:
                    card.styles.opacity = 0.45
                    card.styles.animate("opacity", value=1.0, duration=0.22, easing="out_cubic")

        # Adapt columns & band height cleanly for 0, 1, 2-3, 4-6, 7-12, 13-16+ solvers
        n = len(wanted)
        cols = 1 if n <= 1 else 2 if n == 2 else 3 if n <= 6 else 4
        if self.built:
            cols = designs.lane_columns(LOOK, n, lanes.size.width or width)
        if cols != self.lane_cols:
            for c in (1, 2, 3, 4):
                grid.set_class(c == cols, f"-cols-{c}")
            self.lane_cols = cols
        if lanes.has_class("-empty") != (n == 0):
            self.call_after_refresh(self.place)
        lanes.set_class(n == 0, "-empty")
        lanes.set_class(1 <= n <= 3, "-one-row")
        lanes.set_class(4 <= n <= 6, "-two-rows")
        lanes.set_class(n >= 7, "-many-rows")

        # Lanes section header
        _, _, fg, accent = theme_palette(self.app)
        live_cnt = sum(r.live for r in self.rows.values())
        head = Text(no_wrap=True, overflow="ellipsis")
        if n == 0:
            q_cnt = sum(1 for r in self.rows.values() if r.status in (Status.QUEUED, Status.WAITING, Status.NEW))
            needs = sum(1 for r in self.rows.values() if r.status is Status.NEEDS_YOU)
            head.append("ACTIVE SOLVERS  ", style=f"bold {DIM}")
            head.append("○ standby", style=DIM)
            if q_cnt:
                head.append(f"  ·  {q_cnt} waiting/queued", style=DIM)
            if needs:
                head.append(f"  ·  ! {needs} needs you", style=f"bold {WARN}")
        else:
            dot = tui_art.RADAR_FRAMES[int(self.phase * 4.0) % len(tui_art.RADAR_FRAMES)] if self.animated else "●"
            head.append("ACTIVE SOLVERS  ", style=f"bold {DIM}")
            head.append(f"{dot} {live_cnt} live", style=f"bold {accent}")
            if overflow:
                head.append(f"  +{overflow} more", style=WARN)
            head.append("   (click a card for its log)", style=DIM)
        if self.ctl.load:
            head.append(f"   {self.ctl.load}", style=DIM)
        self.paint("#lanes-head", head)
        if self.built and LOOK.frames:
            self.entitle("#lanes", designs.title(LOOK, lanes.size.width + 2, [f"Solvers  {live_cnt} live"]))

    def draw_lanes(self, now: float) -> None:
        width = self.size.width or self.app.size.width or 80
        if width < 110 or not self.lane_widgets or self.rebuilding:
            return
        sel = self.selected()
        bg, surface, fg, accent = theme_palette(self.app)
        total_stages = len(self.app.cfg.stages)
        for cid, card in list(self.lane_widgets.items()):
            r = self.rows.get(cid)
            if not r:
                continue
            exit_info = self.exiting_lanes.get(cid)
            if exit_info and now >= exit_info[2]:
                continue
            cw = max(24, (card.content_size.width or (width // max(1, self.lane_cols) - 4)))
            is_sel = cid == sel
            card.set_class(is_sel, "-selected")
            if self.framed:
                card.set_class(bool(exit_info) and exit_info[0] is Status.SOLVED, "-solved")
                card.set_class(not exit_info and r.status is Status.TRIAGE, "-triage")
                card.set_class(bool(exit_info) and exit_info[0] is not Status.SOLVED, "-leaving")
                drawn = designs.card(self, r, exit_info, cw, card.content_size.height, now)
                if self.lane_painted.get(cid) != drawn:
                    self.lane_painted[cid] = drawn
                    card.border_title = drawn[0]
                    card.update(drawn[1])
                continue

            if exit_info and exit_info[0] is Status.SOLVED:
                _, started, until, pts, model = exit_info
                card.set_class(True, "-solved")
                card.set_class(False, "-triage")
                card.set_class(False, "-leaving")
                t = max(0.0, min(1.0, (now - started) / max(0.1, until - started)))
                spent = Text(f"{r.turns or 0} turns · {human(r.tokens)} tokens", style=DIM, no_wrap=True)
                right1 = f"+{pts} pts" if pts else "SOLVED"
                max_name = max(6, cw - 3 - len(right1))
                disp_name = r.name if len(r.name) <= max_name else r.name[:max_name - 1] + "…"
                l1 = Text(no_wrap=True, overflow="ellipsis")
                l1.append("✓ ", style=f"bold {GOOD}")
                l1.append(disp_name, style=f"bold {fg}")
                l1.append(" " * max(1, cw - l1.cell_len - len(right1)))
                l1.append(right1, style=f"bold {GOOD}")
                l2 = Text(no_wrap=True, overflow="ellipsis")
                l2.append("FLAG ACCEPTED", style=f"bold {GOOD}")
                if model:
                    l2.append(f"  ·  {model}", style=fg)
                trace_w = max(8, cw - 7)
                l4 = tui_art.activity_trace(list(r.trace), trace_w, GOOD, tui_art.blend(bg, GOOD, 0.35), 0.0, self.phase, self.animated)
                l4.append("  done", style=f"bold {GOOD}")
                out = Text.assemble(l1, "\n", l2, "\n", spent, "\n", l4)
                key = (out.plain, out.spans, round(t, 1))
                if self.lane_painted.get(cid) != key:
                    self.lane_painted[cid] = key
                    card.update(out)
                continue

            card.set_class(False, "-solved")
            card.set_class(r.status is Status.TRIAGE, "-triage")
            card.set_class(exit_info is not None, "-leaving")

            # Normal active (or brief exiting) lane
            is_triage = r.status is Status.TRIAGE
            base_col = "#a5b4fc" if is_triage else accent
            if exit_info:
                status_sym, status_lbl, _ = STATUS[exit_info[0]]
                lead_col = DIM
                lead = f"{status_sym} "
            elif r.status is Status.SOLVING:
                spin = tui_art.SOLVE_SPINNER[int(self.phase * 10) % len(tui_art.SOLVE_SPINNER)] if self.animated else "▶"
                lead_col = tui_art.pulse(base_col, "#e0f2fe", self.phase, 3.4) if self.animated else base_col
                lead = f"{spin} "
                status_lbl = ""
            else:
                lead_col = tui_art.pulse(base_col, "#e0e7ff", self.phase, 2.8) if self.animated else base_col
                lead = "◆ "
                status_lbl = ""

            right1 = f"{r.category} · {r.points}"
            max_name = max(8, cw - len(lead) - len(right1) - 2)
            disp_name = r.name if len(r.name) <= max_name else r.name[:max_name - 1] + "…"
            l1 = Text(no_wrap=True, overflow="ellipsis")
            l1.append(lead, style=f"bold {lead_col}")
            l1.append(disp_name, style=f"bold {fg if not exit_info else DIM}")
            l1.append(" " * max(1, cw - l1.cell_len - len(right1)))
            l1.append(r.category, style=category_colour(r.category))
            l1.append(f" · {r.points}", style=DIM)

            model = r.model.removeprefix("claude-")
            pips = tui_art.stage_pips(r.stage, total_stages, exit_info is None, self.phase, self.animated)
            right2 = f"{r.turns or 0}t · {human(r.tokens)}"
            l2 = Text(no_wrap=True, overflow="ellipsis")
            stage_str = f"S{r.stage} {model}" if model and r.stage else ("triage" if is_triage else f"S{r.stage}")
            if len(r.sessions) > 1 and not exit_info:
                stage_str = "racing " + "+".join(f"S{n}" for n in sorted(r.sessions))
            max_st = max(4, cw - len(pips) - len(right2) - 3)
            if len(stage_str) > max_st:
                stage_str = stage_str[:max_st - 1] + "…"
            l2.append(stage_str, style=base_col if not exit_info else DIM)
            l2.append(f" {pips}", style=lead_col if not exit_info else DIM)
            l2.append(" " * max(1, cw - l2.cell_len - len(right2)))
            l2.append(right2, style=DIM)

            l3 = Text(no_wrap=True, overflow="ellipsis")
            cmd_txt = f"→ {status_lbl}" if exit_info else (r.action or "waiting for first action…")
            if len(cmd_txt) > cw:
                cmd_txt = cmd_txt[:cw - 1] + "…"
            l3.append(cmd_txt, style=DIM if (exit_info or not r.action) else fg)

            idle_age = (now - r.last_event_ts) if r.last_event_ts > 0 else 999.0
            age_txt = age_label(idle_age) if r.last_event_ts > 0 else "idle"
            trace_w = max(8, cw - len(age_txt) - 2)
            l4 = tui_art.activity_trace(
                list(r.trace), trace_w, base_col if not exit_info else DIM,
                tui_art.blend(surface, DIM, 0.35), idle_age, self.phase, self.animated and not exit_info,
            )
            l4.append(" " * max(1, cw - l4.cell_len - len(age_txt)))
            l4.append(age_txt, style=base_col if idle_age < 3.0 and not exit_info else DIM)

            out = Text.assemble(l1, "\n", l2, "\n", l3, "\n", l4)
            key = (out.plain, out.spans)
            if self.lane_painted.get(cid) != key:
                self.lane_painted[cid] = key
                card.update(out)

    def select_challenge(self, cid: str) -> None:
        self.chosen = cid
        if self.rebuilding:
            return
        table = self.query_one("#table", DataTable)
        if not table.row_count:
            return
        try:
            table.move_cursor(row=table.get_row_index(cid))
        except Exception:
            return
        table.focus()
        self.draw_side()
        self.draw_lanes(time.time())

    # state -> widgets ---------------------------------------------------------------------

    def selected(self) -> str | None:
        if self.rebuilding:
            return self.chosen
        table = self.query_one("#table", DataTable)
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value if table.row_count else self.chosen

    @staticmethod
    def columns(total: int) -> tuple[int, ...]:
        """Which of COLUMNS have room: all, or in a slim list only status, name and tokens."""
        return tuple(range(8)) if total >= 64 else (0, 2, 6)

    def widths(self, total: int, narrow: bool) -> list[int]:
        if len(self.columns(total)) == 3:
            return [12, 0, max(8, total - 18), 0, 0, 0, 6, 0]
        if narrow:
            # Exact sum at 80 cols (78 inner): 13+8+15+5+14+3+6+14 = 78, generous header gaps
            fixed = [13, 8, 5, 14, 3, 6]
            rest = max(24, total - sum(fixed))
            name = max(12, rest * 52 // 100)
            return [fixed[0], fixed[1], name, *fixed[2:], rest - name]
        fixed = [14, 10, 5, 19, 6, 7]
        rest = max(30, total - sum(fixed))
        name = max(18, rest * 55 // 100)
        return [fixed[0], fixed[1], name, *fixed[2:], rest - name]

    def status_display(self, r: Row, now: float) -> tuple[str, str]:
        """Status cell (text, style) with live spinner/breathing only when animated."""
        symbol, label, colour = STATUS[r.status]
        text = f"{symbol} {label}"
        if r.flash_until > now:
            return text, f"bold #04130a on {GOOD}"          # dark on green in every design
        if not LOOK.classic:
            if self.animated and r.status is Status.SOLVING:
                text = f"{designs._spin(self)} {label}"
            return text, f"bold {colour}" if r.live or r.status is Status.NEEDS_YOU else colour
        if not self.animated:
            return text, colour
        _, _, _, accent = theme_palette(self.app)
        if r.status is Status.SOLVING:
            spin = tui_art.SOLVE_SPINNER[int(self.phase * 10) % len(tui_art.SOLVE_SPINNER)]
            return f"{text} {spin}", f"bold {tui_art.pulse(accent, '#e0f2fe', self.phase, 3.4)}"
        if r.status is Status.TRIAGE:
            return text, tui_art.pulse(colour, "#e0e7ff", self.phase, 2.8)
        if r.status is Status.NEEDS_YOU:
            return text, f"bold {tui_art.pulse(WARN, '#fef9c3', self.phase, 4.2)}"
        return text, colour

    def cells(self, r: Row, now: float, wide: bool) -> list[tuple[str, str]]:
        st_text, st_style = self.status_display(r, now)
        model = r.model.removeprefix("claude-")
        if model and r.stage:
            stage_text = f"S{r.stage} {model}"
            if wide:
                pips = tui_art.stage_pips(
                    r.stage, len(self.app.cfg.stages),
                    r.status in (Status.SOLVING, Status.TRIAGE), self.phase, self.animated,
                )
                if len(stage_text) + 1 + len(pips) <= 18:
                    stage_text = f"{stage_text} {pips}"
            stage_style = "" if r.status in (Status.SOLVING, Status.TRIAGE, Status.WAITING) else DIM
        else:
            stage_text, stage_style = "-", DIM
        act_style = WARN if r.status is Status.NEEDS_YOU else "" if r.status is Status.SOLVING else DIM
        values = [
            (st_text, st_style),
            (r.category, category_colour(r.category)),
            (r.name, "bold"),
            (str(r.points), "" if r.status is not Status.SOLVED else DIM),
            (stage_text, stage_style),
            (str(r.turns or 0), ""),
            (human(r.tokens), ""),
            (r.action, act_style),
        ]
        if r.flash_until > now:
            return [(text, f"bold #04130a on {GOOD}") for text, _ in values]
        return values

    def draw_table(self) -> None:
        table = self.query_one("#table", DataTable)
        width = table.content_size.width
        if width <= 0:
            return
        narrow = width < 88
        now, keep, moved = time.time(), self.selected(), False
        if width != self.table_width or narrow != self.table_narrow:
            self.table_width, self.table_narrow = width, narrow
            table.clear(columns=True)
            labels = self.NARROW_LABELS if narrow else self.COLUMNS
            for i, (key, label, w) in enumerate(zip(self.COLUMNS, labels, self.widths(width, narrow))):
                if i in self.columns(width):
                    table.add_column(label, width=w, key=key)
            for r in self.rows.values():
                r.shown = []
            self.spinner_shown.clear()
            self.dirty = set(self.rows)
        widths = self.widths(width, narrow)
        shown = self.columns(width)
        last_col = shown[-1]
        for cid in self.dirty:
            r = self.rows[cid]
            cells = [*self.cells(r, now, not narrow), r.order()]
            if cells == r.shown:
                continue
            made = []
            for i, ((text, style), w) in enumerate(zip(cells, widths)):
                cell = (StatusCell if i == 0 else Text)(text, style=style, no_wrap=True, end="")
                cell.truncate(max(1, w - 1), overflow="ellipsis")
                if "on " in style:
                    pad_to = w + 1 if i == last_col else w
                    cell.pad_right(max(0, pad_to - cell.cell_len))
                made.append(cell)
            made[0].order = r.order()
            moved = moved or not r.shown or r.shown[-1] != cells[-1]
            if not r.shown:
                table.add_row(*(made[i] for i in shown), key=cid)
            else:
                for i in shown:
                    if i == 0 or cells[i] != r.shown[i]:
                        table.update_cell(cid, self.COLUMNS[i], made[i])
            r.shown = cells
            self.spinner_shown[cid] = cells[0]
        self.dirty.clear()
        if moved:
            table.sort("Status", key=lambda cell: cell.order)
            table.move_cursor(row=table.get_row_index(keep) if keep in self.rows else 0)

    def draw_active_status(self, now: float) -> None:
        """Animate only the Status cell of active rows — never sorts or moves the cursor."""
        table = self.query_one("#table", DataTable)
        if not table.row_count or table.content_size.width <= 0:
            return
        narrow = bool(self.table_narrow)
        w = self.widths(self.table_width or table.content_size.width, narrow)[0]
        for cid, r in self.rows.items():
            if not r.shown or r.flash_until > now:
                continue
            if r.status not in (Status.SOLVING, Status.TRIAGE, Status.NEEDS_YOU):
                continue
            pair = self.status_display(r, now)
            if self.spinner_shown.get(cid) == pair:
                continue
            cell = StatusCell(pair[0], style=pair[1], no_wrap=True, end="")
            cell.truncate(max(1, w - 1), overflow="ellipsis")
            cell.order = r.order()
            table.update_cell(cid, "Status", cell)
            self.spinner_shown[cid] = pair

    def draw_side(self) -> None:
        if self.rebuilding:
            return
        box = self.query_one("#log", RichLog)
        cid, width = self.selected(), box.content_size.width
        side = "#side" if not self.built else "#log-box" if self.query("#log-box") else "#notes-box"
        if self.framed and LOOK.frames and (r := self.rows.get(cid)):
            self.entitle(side, designs.title(LOOK, self.query_one(side).size.width + 2, [f"Selected: {r.name}"],
                                             [f"{r.category}, {r.points} pts"]))
        if not width:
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
        self.paint("#notes", self.notes(cid) if cid else Text("No challenge selected", style=DIM))
        self.draw_log_head()

    def draw_log_head(self) -> None:
        cid = self.selected()
        r = self.rows.get(cid) if cid else None
        _, _, _, accent = theme_palette(self.app)
        out = Text(no_wrap=True, end="")
        out.append("SOLVER LOG", style=f"bold {DIM}")
        if r and r.status is Status.SOLVING:
            dot = tui_art.RADAR_FRAMES[int(self.phase * 4.5) % len(tui_art.RADAR_FRAMES)] if self.animated else "●"
            col = tui_art.pulse(accent, "#e0f2fe", self.phase, 3.8) if self.animated else accent
            out.append(f"  {dot} live", style=col)
        elif r and r.status is Status.NEEDS_YOU:
            out.append("  ! action needed", style=WARN)
        self.paint("#log-head", out)

    def notes(self, cid: str) -> Text:
        r, s = self.rows[cid], self.ctl.db.state(cid)
        symbol, label, colour = STATUS[r.status]
        _, _, _, accent = theme_palette(self.app)
        pips = tui_art.stage_pips(
            r.stage, len(self.app.cfg.stages),
            r.status in (Status.SOLVING, Status.TRIAGE), self.phase, False,
        )
        out = Text.assemble(
            (r.name, "bold"), "\n",
            ("● ", category_colour(r.category)),
            (r.category, category_colour(r.category)),
            (f"  {r.points} pts  ", DIM),
            (f"{symbol} {label}", colour),
        )
        if r.stage:
            out.append(f"  S{r.stage} {pips}", accent)
        if s is None:
            return out
        if s["reason"]:
            out.append(f"\n! {clean(s['reason'], 500)}", WARN)
        if r.status is Status.NEEDS_YOU:
            for sub in self.ctl.db.submissions(cid)[-3:]:
                if sub["status"] != "wrong":
                    out.append(f"\nCandidate: {clean(sub['flag'])} ({clean(sub['status'], 30)})", accent)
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
                box.write(designs.tag(LOOK, line))
            self.fresh_feed.clear()

    def draw_feed_bar(self, now: float) -> None:
        width = self.size.width or self.app.size.width or 80
        narrow = width < 110
        _, surface, fg, accent = theme_palette(self.app)
        if narrow and self.celebration and now < self.celebration[4]:
            name, pts, model, started, until = self.celebration
            bar_w = max(20, self.query_one("#feed-bar", Static).content_size.width or (width - 20))
            txt = tui_art.render_celebration(
                name, pts, model, now - started, until - started,
                bar_w, GOOD, accent, fg, surface, self.animated,
                single_line=True, queued=len(self.celebration_queue),
            )
            self.paint("#feed-bar", txt)
            return
        out = Text(no_wrap=True, end="")
        out.append("ACTIVITY FEED", style=f"bold {DIM}")
        out.append(f"  {len(self.feed)}", style=tui_art.blend(surface, DIM, 0.7))
        if self.ctl.paused():
            out.append("  ‖ paused", style=f"bold {WARN}")
        self.paint("#feed-bar", out)

    def draw_pipeline(self) -> None:
        pipe = self.query_one("#pipeline", Static)
        width = pipe.content_size.width or (self.size.width or self.app.size.width or 160)
        if self.framed:
            return self.section("#pipeline", designs.pipeline(self))
        if width < 110:
            return
        _, surface, fg, accent = theme_palette(self.app)
        stage_counts: dict[int, int] = {}
        stage_active: dict[int, int] = {}
        solved = needs = 0
        for r in self.rows.values():
            if r.status is Status.SOLVED:
                solved += 1
            elif r.status is Status.NEEDS_YOU:
                needs += 1
            if r.status in (Status.SOLVING, Status.TRIAGE, Status.WAITING):
                stage_counts[r.stage] = stage_counts.get(r.stage, 0) + 1
                if r.status in (Status.SOLVING, Status.TRIAGE):
                    stage_active[r.stage] = stage_active.get(r.stage, 0) + 1

        chev = tui_art.CHEVRON_FRAMES[int(self.phase * 5.0) % len(tui_art.CHEVRON_FRAMES)] if self.animated else "▸··"
        out = Text(no_wrap=True, overflow="ellipsis")
        out.append("PIPELINE  ", style=f"bold {DIM}")

        ladder = [(0, "triage")]
        for idx, st in enumerate(self.app.cfg.stages, 1):
            ladder.append((idx, clean(st.model, 16).removeprefix("claude-")))

        for pos, (sidx, label) in enumerate(ladder):
            cnt = stage_counts.get(sidx, 0)
            act = stage_active.get(sidx, 0)
            if pos:
                flow_on = act > 0 or stage_active.get(ladder[pos - 1][0], 0) > 0
                out.append(f" {chev if flow_on else ' · '} ", style=accent if flow_on else tui_art.blend(surface, DIM, 0.45))
            if act > 0:
                dot = tui_art.SOLVE_SPINNER[int(self.phase * 10) % len(tui_art.SOLVE_SPINNER)] if self.animated else "▶"
                col = tui_art.pulse(accent, "#e0f2fe", self.phase, 3.0) if self.animated else accent
                out.append(f"S{sidx} {label}", style=f"bold {fg}")
                out.append(f" {act}{dot}", style=f"bold {col}")
            elif cnt > 0:
                out.append(f"S{sidx} {label} ", style=DIM)
                out.append(str(cnt), style="#c4b5fd")
            else:
                out.append(f"S{sidx} {label} 0", style=tui_art.blend(surface, DIM, 0.55))

        out.append("   │   ", style=tui_art.blend(surface, DIM, 0.4))
        out.append(f"✓ {solved}", style=f"bold {GOOD}" if solved else DIM)
        if needs:
            ncol = tui_art.pulse(WARN, "#fef9c3", self.phase, 4.2) if self.animated else WARN
            out.append(f"   ! {needs} needs you", style=f"bold {ncol}")
        self.paint("#pipeline", out)

    def draw_celebration(self, now: float) -> None:
        if self.celebration and now >= self.celebration[4]:
            self._pop_celebration(now)
        banner = self.query_one("#celebrate", Static)
        width = self.size.width or self.app.size.width or 80
        if width < 110 or not self.celebration:
            if banner.display:
                banner.display = False
            return
        name, pts, model, started, until = self.celebration
        if not banner.display:
            banner.display = True
        bg, _, fg, accent = theme_palette(self.app)
        txt = tui_art.render_celebration(
            name, pts, model, now - started, until - started,
            max(24, width - 2), GOOD, accent, fg, tui_art.blend(bg, GOOD, 0.14),
            self.animated, single_line=False, queued=len(self.celebration_queue),
        )
        self.paint("#celebrate", txt)

    def _append_budget(self, line: Text, narrow: bool, width: int, accent: str, fg: str,
                       track: str, active: bool) -> None:
        usd_lim = self.app.cfg.limits.global_usd
        tok_lim = self.app.cfg.limits.global_tokens
        shimmer = ((self.phase * 0.4) % 1.3 - 0.15) if self.animated and active else None

        if not usd_lim and not tok_lim:
            line.append("  no limit" if narrow else "no limit", style=DIM)
            return

        if usd_lim and tok_lim:
            u_usd = self.cost / usd_lim
            u_tok = self.tokens / tok_lim
            usd_closer = u_usd >= u_tok
            c_usd = BAD if u_usd >= 1 else WARN if u_usd >= 0.8 else accent
            c_tok = BAD if u_tok >= 1 else WARN if u_tok >= 0.8 else accent
            if narrow:
                line.append("  ")
                close_ratio, close_col = (u_usd, c_usd) if usd_closer else (u_tok, c_tok)
                line.append(tui_art.smooth_bar(close_ratio, 8, close_col, track, shimmer))
                line.append(f" {u_usd:.0%}/{dollars(usd_lim)}{'*' if usd_closer else ''}",
                            style=f"bold {c_usd}" if usd_closer else DIM)
                line.append(f" {u_tok:.0%}/{human(tok_lim)}{'*' if not usd_closer else ''}",
                            style=f"bold {c_tok}" if not usd_closer else DIM)
            else:
                bar_w = 18 if width >= 135 else 12
                line.append("USD ", style=f"bold {fg}" if usd_closer else DIM)
                line.append(tui_art.smooth_bar(u_usd, bar_w, c_usd, track, shimmer if usd_closer else None))
                line.append(f" {u_usd:.0%}/${usd_lim:.2f}", style=f"bold {c_usd}" if usd_closer or u_usd >= 0.8 else DIM)
                if usd_closer:
                    line.append(" (closer)", style=c_usd)
                line.append("   TOK ", style=f"bold {fg}" if not usd_closer else DIM)
                line.append(tui_art.smooth_bar(u_tok, bar_w, c_tok, track, shimmer if not usd_closer else None))
                line.append(f" {u_tok:.0%}/{human(tok_lim)}", style=f"bold {c_tok}" if not usd_closer or u_tok >= 0.8 else DIM)
                if not usd_closer:
                    line.append(" (closer)", style=c_tok)
            return

        if usd_lim:
            used = self.cost / usd_lim
            col = BAD if used >= 1 else WARN if used >= 0.8 else accent
            line.append("  " if narrow else "")
            line.append(tui_art.smooth_bar(used, 10 if narrow else (30 if width >= 130 else 20), col, track, shimmer))
            if narrow:
                line.append(f" {used:.0%}/{dollars(usd_lim)}", style=col if used >= 0.8 else DIM)
            else:
                line.append(f"  {used:.0%} of ${usd_lim:.2f}", style=f"bold {col}" if used >= 0.8 else fg)
                if used >= 0.8:
                    line.append("  !", style=f"bold {col}")
            return

        # Only global_tokens is configured
        used = self.tokens / tok_lim
        col = BAD if used >= 1 else WARN if used >= 0.8 else accent
        line.append("  " if narrow else "")
        line.append(tui_art.smooth_bar(used, 10 if narrow else (30 if width >= 130 else 20), col, track, shimmer))
        if narrow:
            line.append(f" {used:.0%}/{human(tok_lim)}", style=col if used >= 0.8 else DIM)
        else:
            line.append(f"  {used:.0%} of {human(tok_lim)} tok", style=f"bold {col}" if used >= 0.8 else fg)
            if used >= 0.8:
                line.append("  !", style=f"bold {col}")

    def draw_countdown(self, now: float) -> None:
        box = self.query_one("#countdown", Static)
        shown = bool(self.framed and self.ctl.opens_at)
        if box.display != shown:
            box.display = shown
        self.set_class(shown, "-counting")
        if shown:
            self.section("#countdown", designs.countdown(self, now, (self.size.width or self.app.size.width) - 4))

    def draw_head(self, now: float) -> None:
        self.draw_countdown(now)
        if self.framed:
            title, line = designs.head(self, now)
            self.section("#head", (title, line if LOOK.frames else Text.assemble(title, "\n", line)))
            if LOOK.frames:
                self.entitle("#table", designs.title(LOOK, 60, ["Challenges"]))
                self.entitle("#rate-box", designs.title(LOOK, 60, ["Tokens per minute"]))
                self.entitle("#feed-wrap", designs.title(LOOK, 60, [f"Activity feed  {len(self.feed)}"]))
            return self.draw_waves(now)
        solved = sum(r.status is Status.SOLVED for r in self.rows.values())
        active = sum(r.live for r in self.rows.values())
        needs = sum(r.status is Status.NEEDS_YOU for r in self.rows.values())
        total = len(self.rows)
        secs = max(0, int(now - self.ctl.started))
        clock = f"{secs // 3600:02}:{secs // 60 % 60:02}:{secs % 60:02}"
        rank = self.score.get("rank")
        raw_score = self.score.get("score", 0)
        score_str = (
            str(int(round(self.shown_score))) if type(raw_score) in (int, float)
            else clean(raw_score, 10)
        )
        rank_str = clean(rank, 8) if rank else "-"
        _, surface, fg, accent = theme_palette(self.app)
        track = tui_art.blend(surface, DIM, 0.4)
        event_label = clean(self.app.event_name, 30) or "ctfsolve"
        radar = tui_art.RADAR_FRAMES[int(self.phase * (4.0 if active else 1.5)) % len(tui_art.RADAR_FRAMES)] if self.animated else "●"
        radar_col = (WARN if self.ctl.paused()
                     else (tui_art.pulse(accent, "#e0f2fe", self.phase, 3.0) if active and self.animated else accent))

        width = self.size.width or self.app.size.width or 80
        narrow = width < 110
        tok_shown = human(self.shown_tokens)
        cost_shown = self.shown_cost

        out = Text(no_wrap=True, overflow="ellipsis")
        if narrow:
            line1 = Text(no_wrap=True, overflow="ellipsis")
            line1.append(f"{radar} ", style=f"bold {radar_col}")
            line1.append(event_label[:22], style=f"bold {fg}")
            if self.ctl.paused():
                line1.append("  ‖ PAUSED", style=f"bold {WARN}")
            elif self.ctl.opens_at:
                line1.append(f"  ◷ {self.countdown(now)}", style=f"bold {accent}")
            elif self.download:
                line1.append(f"  {self.download}", style=DIM)
            right1 = f"  #{rank_str}  {score_str} pts  {clock}"
            line1.append(" " * max(1, (width - 2) - line1.cell_len - len(right1)))
            line1.append(right1, style=fg)

            line2 = Text(no_wrap=True, overflow="ellipsis")
            line2.append(f"solved {solved}/{total}", style=f"bold {GOOD if total and solved == total else fg}")
            if active:
                line2.append(f"  act {active}", style=accent)
            if needs:
                line2.append(f"  !{needs}", style=f"bold {WARN}")
            line2.append(f"  {tok_shown}  ${cost_shown:.2f}", style=DIM)
            self._append_budget(line2, True, width, accent, fg, track, active > 0)
            out.append(line1)
            out.append("\n")
            out.append(line2)
        else:
            line1 = Text(no_wrap=True, overflow="ellipsis")
            line1.append(f"{radar} ", style=f"bold {radar_col}")
            line1.append(event_label, style=f"bold {fg}")
            if self.ctl.paused():
                line1.append("   ‖ PAUSED", style=f"bold {WARN}")
            elif self.ctl.opens_at:
                line1.append(f"   ◷ {self.countdown(now)}", style=f"bold {accent}")
            elif self.download:
                line1.append(f"   ↓ {self.download}", style=accent)
            elif active:
                line1.append(f"   ● LIVE · {active} active", style=GOOD)
            else:
                line1.append("   ○ IDLE", style=DIM)
            right1 = f"ELAPSED  {clock}"
            line1.append(" " * max(2, (width - 4) - line1.cell_len - len(right1)))
            line1.append("ELAPSED  ", style=DIM)
            line1.append(clock, style=f"bold {fg}")

            line2 = Text(no_wrap=True, overflow="ellipsis")
            line2.append("SCORE ", style=DIM)
            line2.append(score_str, style=f"bold {fg}")
            line2.append("   RANK ", style=DIM)
            line2.append(f"#{rank_str}", style=f"bold {fg}")
            line2.append("   ")
            line2.append(f"solved {solved}/{total}", style=f"bold {GOOD if total and solved == total else fg}")
            solve_ratio = (solved / total) if total else 0.0
            line2.append("  ")
            line2.append(tui_art.smooth_bar(solve_ratio, 18, GOOD, track))
            line2.append(f" {solve_ratio:.0%}", style=GOOD if solved else DIM)
            if needs:
                ncol = tui_art.pulse(WARN, "#fef9c3", self.phase, 4.2) if self.animated else WARN
                line2.append(f"   ! NEEDS YOU {needs}", style=f"bold {ncol}")

            line3 = Text(no_wrap=True, overflow="ellipsis")
            line3.append("TOKENS ", style=DIM)
            line3.append(tok_shown, style=f"bold {fg}")
            line3.append("   COST ", style=DIM)
            line3.append(f"${cost_shown:.2f}", style=f"bold {fg}")
            line3.append("   BUDGET ", style=DIM)
            self._append_budget(line3, False, width, accent, fg, track, active > 0)

            out.append(line1)
            out.append("\n")
            out.append(line2)
            out.append("\n")
            out.append(line3)

        self.paint("#head", out)
        self.draw_waves(now)

    def countdown(self, now: float) -> str:
        at = self.ctl.opens_at
        if now >= at:
            return "WAITING FOR THE EVENT TO OPEN"
        left = int(at - now)
        return (f"STARTS IN {left // 3600}:{left // 60 % 60:02}:{left % 60:02} "
                f"({time.strftime('%a %H:%M', time.localtime(at))})")

    def draw_waves(self, now: float) -> None:
        out, waves = Text(no_wrap=True, overflow="ellipsis"), self.ctl.waves
        if waves:
            left, clock = int(waves[0] - now), time.strftime("%a %H:%M", time.localtime(waves[0]))
            out.append(f"next wave in {left // 3600}:{left // 60 % 60:02}:{left % 60:02} ({clock})" if left > 0
                       else f"looking for the {clock} wave", style=f"bold {theme_palette(self.app)[3]}")
            if len(waves) > 1:
                out.append(f"  +{len(waves) - 1} more", style=DIM)
        elif not self.ctl.opens_at:
            out.append(f"also checked every {self.ctl.cfg.limits.poll_seconds:g} s", style=DIM)
        if self.built and self.ctl.load:
            out.append(f"   {self.ctl.load}", style=DIM)
        self.paint("#wave-text", out)

    @on(Button.Pressed, "#check-now")
    def action_check(self) -> None:
        self.call("Checked", self.ctl.check_now())

    @on(Button.Pressed, "#wave-times")
    def action_waves(self) -> None:
        def send(text: str | None) -> None:
            if text is not None:
                self.call("Wave times", self.ctl.set_waves(text))

        now = ", ".join(time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) for t in self.ctl.waves)
        self.app.push_screen(Ask("Wave times", "When do new challenges come out? Your local time; empty removes all.",
                                 "14:00, 18:30, 2026-12-27 10:00", now), send)

    def draw_scope(self, now: float) -> None:
        last = int(now // BUCKET)
        self.buckets = {b: n for b, n in self.buckets.items() if b > last - BUCKETS}
        data = [self.buckets.get(b, 0) for b in range(last - BUCKETS + 1, last + 1)]
        rate_per_min = sum(data[-max(1, 60 // BUCKET):])
        peak_per_min = max(data) * (60 // BUCKET) if data else 0
        _, surface, fg, accent = theme_palette(self.app)
        active = any(r.status in (Status.SOLVING, Status.TRIAGE) for r in self.rows.values())
        dot = tui_art.RADAR_FRAMES[int(self.phase * 3.5) % len(tui_art.RADAR_FRAMES)] if (self.animated and rate_per_min > 0) else "●"
        dot_col = accent if (rate_per_min > 0 or active) else DIM

        width = self.size.width or self.app.size.width or 80
        if width < 110:
            mini_head = Text(no_wrap=True)
            mini_head.append(f"{dot} ", style=dot_col)
            mini_head.append(f"{human(rate_per_min)}/m", style=f"bold {fg}")
            self.paint("#rate-mini-head", mini_head)
            sw = self.query_one("#spark-mini", Static).content_size.width or 14
            self.paint("#spark-mini", tui_art.mini_spark([float(v) for v in data], sw, accent, tui_art.blend(surface, DIM, 0.45)))
            self.paint("#rate-mini-peak", Text(f"pk {human(peak_per_min)}/m", style=DIM, no_wrap=True))
            return

        scope = self.query_one("#scope", Static)
        sw, sh = scope.content_size.width, scope.content_size.height
        if sw <= 0 or sh <= 0:
            return
        head = Text(no_wrap=True, overflow="ellipsis")
        head.append("SIGNAL ", style=f"bold {DIM}")
        head.append(f"{dot} ", style=dot_col)
        head.append(f"{human(rate_per_min)} tok/min", style=f"bold {fg}")
        pk_txt = f"pk {human(peak_per_min)}"
        head.append(" " * max(1, sw - head.cell_len - len(pk_txt)))
        head.append(pk_txt, style=DIM)
        self.paint("#rate-head", head)

        self.paint("#scope", tui_art.render_scope(
            [float(v) for v in data], sw, sh, accent, DIM, surface, self.phase, self.animated,
        ))

    def paint(self, selector: str, text: Text) -> None:
        key = (text.plain, text.spans)
        if self.painted.get(selector) != key:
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

        title, placeholder = (
            ("Hint for the solver", "what should it try?") if name == "hint"
            else ("Submit a flag", "flag{...}")
        )
        self.app.push_screen(Ask(title, self.rows[cid].name, placeholder), send)

    def action_open(self) -> None:
        if not (cid := self.current()):
            return
        chal = self.ctl.db.chal(cid)
        if not chal or not chal.dir or not chal.dir.is_dir():
            return self.tell("No files yet for this challenge", "warning")
        path = str(chal.dir.resolve())
        if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
            subprocess.Popen(
                ["xdg-open", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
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
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        failed = False
        try:
            with self.app.batch_update(), self.app.suspend():
                try:
                    failed = await (await asyncio.create_subprocess_exec(*argv, env=env)).wait() != 0
                except OSError:
                    failed = True
        except SuspendNotSupported:
            failed = True
        if failed:
            self.tell(f"Could not open it here. In another terminal run: {shlex.join(argv)}", "warning")

    def open_log(self, cid: str) -> None:
        r = self.rows[cid]
        writeup = self.ctl.writeup(cid)
        title = Text.assemble((r.name, "bold"), (f"  {r.category}, {r.points} points", DIM))
        if writeup and writeup.exists():
            title.append("   w: writeup", style=GOOD)
        self.app.push_screen(LogScreen(cid, title, writeup))

    def action_detail(self, on_: bool | None = None) -> None:
        """Small screens show either the table or the inspector; large ones have both, so open the full log."""
        if on_ is None and not self.has_class("-narrow"):
            if cid := self.current():
                self.open_log(cid)
            return
        if self.built:
            self.focus_table()                      # from the prompt back to the keys
        show = not self.has_class("-detail") if on_ is None else on_
        self.set_class(show, "-detail")
        if self.has_class("-narrow") and not self.rebuilding:
            target = self.query_one("#side" if show else "#table")
            if self.animated:
                target.styles.opacity = 0.45
                target.styles.offset = (2 if show else -2, 0)
                target.styles.animate("opacity", value=1.0, duration=0.18, easing="out_cubic")
                target.styles.animate("offset", value=HOME, duration=0.18, easing="out_cubic")
            self.call_after_refresh(self.query_one("#log" if show else "#table").focus)
            self.call_after_refresh(self.tick)

    @on(DataTable.RowSelected)
    def row_chosen(self) -> None:
        self.action_detail(True if self.has_class("-narrow") else None)

    @on(DataTable.RowHighlighted)
    def row_changed(self) -> None:
        self.draw_side()
        if not self.has_class("-narrow"):
            self.draw_lanes(time.time())

    def action_settings(self) -> None:
        self.app.push_screen(SettingsScreen())

    def action_chat(self, first: str = "") -> None:
        cid = self.selected()
        self.app.push_screen(ChatScreen(cid, self.rows[cid].name if cid in self.rows else "", first))

    def action_prompt(self) -> None:
        """The prompt of a design that has one on the dashboard, or else the chat."""
        for box in self.query("#quick"):
            if box.region:
                return box.focus()
        self.action_chat()

    @on(Input.Submitted, "#quick")
    def prompted(self, event: Input.Submitted) -> None:
        if text := event.value.strip():
            event.input.clear()
            self.focus_table()
            self.action_chat(text)


# app --------------------------------------------------------------------------------------------

class PlayApp(App):
    TITLE = "ctfsolve play"
    BINDINGS = [Binding("f2", "design", "Design", show=False)]
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: $background; color: $foreground; }
    .note { color: $foreground 62%; }
    .divider { color: $foreground 50%; margin-top: 1; }
    .sec-kicker { color: $accent; text-style: bold; margin: 1 0 0 1; }
    #error { color: $error; text-style: bold; width: 1fr; }
    Input { background: $panel; }
    Input:focus { background: $accent 25%; color: $foreground; }
    Select > SelectCurrent { background: $panel; }
    Select:focus > SelectCurrent { background: $accent 22%; }
    Button.-textual-compact { margin-right: 2; min-width: 8; width: auto; }
    Check:focus { background: $accent 20%; }
    .row { height: 1; }
    .row Label { width: 13; color: $foreground 82%; }
    .row Input, .row Select { width: 1fr; max-width: 60; }
    .row Label.note { width: auto; margin-left: 2; }
    .bar { height: auto; max-height: 3; padding: 0 1; align-vertical: middle; }

    /* Connect opening scene */
    ConnectScreen { align: center middle; background: $background; }
    #hero { width: 100%; height: 11; margin-bottom: 1; }
    ConnectScreen.-narrow #hero { height: 2; margin-bottom: 0; }
    #connect-shell { width: 76; max-width: 100%; height: auto; max-height: 100%; }
    #connect {
        background: $surface;
        border-left: thick $accent;
        padding: 1 2;
        height: auto;
        max-height: 19;
        scrollbar-size-vertical: 1;
    }
    ConnectScreen.-wide.-short #connect { max-height: 16; }
    ConnectScreen.-narrow #connect { padding: 0 2; max-height: 18; }
    #connect > .row, #connect > Check { margin-bottom: 0; }
    #rules { margin-top: 1; }
    #connect Collapsible { background: $surface; border: none; padding: 0; margin-top: 1; }
    #connect CollapsibleTitle { color: $accent; padding: 0; }
    ConnectScreen .bar { background: $panel; padding: 0 2; height: auto; min-height: 1; max-height: 3; }
    ConnectScreen .bar #error { margin-left: 1; }
    #saved { color: $success; text-style: bold; }
    #connect-hint { padding: 0 2; height: 1; text-align: right; color: $foreground 45%; }
    #connect-horizon { width: 100%; height: 1; margin-top: 2; }
    ConnectScreen.-narrow #connect-horizon { display: none; }
    #connecting { width: 100%; height: 100%; content-align: center middle; color: $accent; text-style: bold; }

    /* Dashboard mission deck */
    Dashboard { layers: base overlay; }
    #head {
        height: 4;
        padding: 0 2;
        background: $surface;
        border-bottom: solid $accent 60%;
    }
    .-narrow #head { height: 3; padding: 0 1; }
    #pipeline {
        height: 2;
        padding: 0 2;
        background: $background;
        border-bottom: solid $foreground 14%;
    }
    .-narrow #pipeline { display: none; }
    #waves { height: 1; padding: 0 2; background: $background; }
    .-narrow #waves { padding: 0 1; }
    #wave-text { width: 1fr; height: 1; }
    #celebrate {
        layer: overlay;
        position: absolute;
        offset: 0 4;
        width: 100%;
        height: 3;
        display: none;
        padding: 0 1;
        background: $background 94%;
        border-bottom: solid $success;
    }

    /* Hero active solver lanes (wide only) */
    #lanes { background: $background; }
    Splitter { height: 1; color: $foreground 16%; hatch: "─" $foreground 16%; }
    Splitter.-column { width: 1; height: 100%; hatch: "│" $foreground 16%; }
    Splitter:hover { hatch: "━" $accent; }
    Splitter.-column:hover { hatch: "┃" $accent; }
    .-narrow Splitter { display: none; }
    .-narrow #lanes { display: none; }
    #lanes.-empty { height: 1; }
    #lanes-scroll { height: 1fr; }
    #lanes.-empty #lanes-scroll { display: none; }
    #lanes.-one-row { height: 5; }
    #lanes.-two-rows { height: 10; }
    #lanes.-many-rows { height: 15; }
    #lanes-head { height: 1; padding: 0 2; }
    #lanes-scroll { scrollbar-size-vertical: 1; scrollbar-size-horizontal: 0; }
    #lanes-grid {
        layout: grid;
        grid-size: 3;
        grid-rows: auto;
        grid-gutter: 1 1;
        height: auto;
        padding: 0 2;
    }
    #lanes-grid.-cols-1 { grid-size: 1; }
    #lanes-grid.-cols-2 { grid-size: 2; }
    #lanes-grid.-cols-3 { grid-size: 3; }
    #lanes-grid.-cols-4 { grid-size: 4; }
    .lane {
        height: 4;
        padding: 0 1;
        background: $surface;
        border-left: thick $accent;
    }
    .lane.-triage { border-left: thick #a5b4fc; }
    .lane.-selected { background: $panel; }
    .lane.-leaving { border-left: thick $foreground 30%; }
    .lane.-solved { background: #072517; border-left: thick $success; }

    /* Quiet challenge matrix + inspector */
    #main { height: 1fr; }
    #table:focus, RichLog:focus { background-tint: transparent; }
    #table {
        width: 1fr;
        height: 100%;
        padding: 0;
        background: $background;
        border: none;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 0;
    }
    #table > .datatable--header {
        background: $surface;
        color: $accent;
        text-style: bold;
    }
    #table > .datatable--cursor {
        background: $accent 28%;
        color: $foreground;
        text-style: bold;
    }
    #table:focus > .datatable--cursor {
        background: $accent;
        color: $background;
        text-style: bold;
    }
    #table > .datatable--even-row { background: $background; }
    #table > .datatable--odd-row { background: $surface 45%; }

    #side {
        width: 38%;
        height: 100%;
        background: $surface;
        padding: 0;
    }
    #rate-box {
        height: 6;
        padding: 0 1;
        background: $surface;
        border-bottom: solid $foreground 14%;
    }
    #rate-head { height: 1; }
    #scope { height: 4; }
    #notes-box {
        height: auto;
        max-height: 40%;
        padding: 0 1;
        background: $surface;
        border-bottom: solid $foreground 14%;
        scrollbar-size-vertical: 1;
    }
    #notes { height: auto; }
    #log-head { height: 1; padding: 0 1; background: $panel 55%; }
    RichLog { background: $background; scrollbar-size-vertical: 1; }
    #only-head { height: 1; padding: 0 1; background: $panel; }
    #pages { height: 1fr; }
    #facts { display: none; height: auto; max-height: 40%; padding: 0 1; scrollbar-size-vertical: 1; }
    #facts-text { height: auto; }
    #stage-box, #rest { height: auto; }
    #rest Check { max-width: 100%; height: auto; }
    #only-writeup { height: 1fr; display: none; background: $surface; padding: 0 1; }
    #talk { height: 1fr; }
    #talk #only-log { width: 1fr; height: 100%; }
    #context { display: none; width: 42; height: 100%; padding: 0 1; scrollbar-size-vertical: 1; }
    #context-text { height: auto; }
    #answer-row { display: none; height: 1; padding: 0 1; }
    #say-row { height: auto; }
    #say { margin: 0 1; width: 1fr; }
    #countdown { display: none; height: 8; padding: 0 1; }
    #unused { display: none; }
    #quick { height: 3; }
    #only-log { height: 1fr; background: $surface; padding: 0 1; }
    #log { height: 1fr; background: $surface; padding: 0 1; }

    #bottom { height: 5; background: $surface; }
    #feed-wrap { width: 1fr; height: 100%; }
    #feed-bar { height: 1; padding: 0 2; background: $panel 55%; }
    #feed { height: 1fr; background: $surface; padding: 0 2; }
    #rate-mini {
        width: 18;
        height: 100%;
        padding: 0 1;
        background: $panel 60%;
        border-left: solid $foreground 14%;
    }
    #rate-mini-head, #spark-mini, #rate-mini-peak { height: 1; }
    .-wide #rate-mini { display: none; }
    .-narrow #bottom { height: 4; border-top: solid $foreground 16%; }
    .-narrow #feed-bar, .-narrow #feed { padding: 0 1; }
    .-narrow #rate-box { display: none; }
    .-narrow #side { display: none; }
    .-narrow.-detail #side { display: block; width: 100%; }
    .-narrow.-detail #table { display: none; }

    /* Views 2 to 4. View 1 shows everything. */
    .-wide.-view-2 #main, .-wide.-view-2 #split-lanes { display: none; }
    .-wide.-view-2 #lanes { height: 1fr; }
    .-wide.-view-3 #lanes, .-wide.-view-3 #split-lanes, .-wide.-view-3 #side, .-wide.-view-3 #split-side { display: none; }
    .-wide.-view-4 #lanes, .-wide.-view-4 #split-lanes, .-wide.-view-4 #bottom, .-wide.-view-4 #split-bottom,
    .-wide.-view-4 #rate-box { display: none; }
    .-wide.-view-4 #side { width: 60%; }

    /* Modal Ask */
    Ask { align: center middle; background: $background 70%; }
    #ask {
        width: 68;
        max-width: 94%;
        height: auto;
        padding: 1 2;
        background: $surface;
        border-left: thick $accent;
    }
    #ask.flag-ask { border-left: thick $success; }
    #ask-title { color: $accent; text-style: bold; }
    #ask.flag-ask #ask-title { color: $success; }
    #ask-name { color: $foreground; text-style: bold; margin-top: 1; }
    #ask Input { margin: 1 0; }

    /* Settings deck — matching solid edges avoid any stray top-left corner */
    .section {
        background: $surface;
        border-left: solid $accent 55%;
        border-top: solid $accent 55%;
        border-title-color: $accent;
        border-title-style: bold;
        border-title-align: left;
        padding: 0 2 1 2;
        margin: 0 1 1 1;
        height: auto;
    }
    .section:focus-within { border-left: solid $accent; border-top: solid $accent; }
    #settings-body { height: 1fr; scrollbar-size-vertical: 1; }
    #stages, #machines { height: auto; }
    #add { margin: 0 0 1 2; }
    #add-machine { margin: 1 0 0 0; }
    .machine-item { margin-top: 1; height: auto; }
    .machine-fields { height: 1; }
    .machine-fields Label { width: 5; color: $foreground 75%; }
    .machine-name { width: 1fr; margin-right: 1; }
    .machine-concurrency { width: 6; margin-right: 1; }
    .remove-machine { margin-right: 0; }
    .machine-url { width: 1fr; }
    #accent-swatch { width: 6; margin-left: 1; }
    .fields { height: 1; }
    .fields Label { margin: 0 1 0 0; color: $foreground 75%; }
    .fields Input { width: 8; margin-right: 1; }
    .fields .model { width: 1fr; }
    .fields .backend { width: 14; margin-right: 1; }
    .fields .effort { width: 14; }
    .fields .retries { width: 5; }
    SettingsScreen .bar { background: $panel; padding: 0 2; height: auto; min-height: 1; max-height: 3; }
    """ + designs.css()

    def __init__(self, make_controller: Callable[[ConnectInfo, PlayConfig], Controller], cfg: PlayConfig,
                 config_path: Path | None = None, prefill: ConnectInfo | None = None) -> None:
        super().__init__()
        self.make_controller, self.cfg, self.config_path, self.prefill = make_controller, cfg, config_path, prefill
        self.controller: Controller | None = None
        self.event_name = ""
        self.chat = Chat()
        self.accent = DARK.accent
        self.quitting = False
        # chatty kinds have their own queue, so a flood of log lines cannot push out a status change
        self.queues: tuple[deque[Event], deque[Event]] = (deque(maxlen=QUEUE), deque(maxlen=QUEUE))
        self.register_theme(DARK)

    def compose(self) -> ComposeResult:
        yield Static("◈ CTFSOLVE // PLAY\nEstablishing link…", id="connecting", markup=False)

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
        self.chat.control(self.controller, self.apply_config, self.set_design)
        self.chat.on_question = self.chat_asks
        return None

    def chat_asks(self, question: str) -> None:
        if not isinstance(self.screen, ChatScreen):
            self.notify(f"The chat asks: {clean(question)} (press a)", severity="warning", timeout=15, markup=False)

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
        return [n for n, t in self.available_themes.items() if t.dark and not t.ansi and "|" not in n
                and not n.startswith("design-")]

    @property
    def design(self) -> designs.Design:
        return LOOK

    def set_design(self, name: str) -> str:
        """Change the design now and for this event. Nothing else is touched."""
        name = name.strip().lower()
        if name not in designs.DESIGNS:
            return "Designs: " + ", ".join(designs.DESIGNS)
        self.cfg.look.design = name
        if self.controller:
            self.controller.cfg.look.design = name
        self.apply_look()
        if self.config_path:
            try:
                config.save(self.cfg, self.config_path)
            except (OSError, ConfigError) as e:
                log.error("the design was not saved: %s", type(e).__name__)
        return f"Design: {name}, {designs.DESIGNS[name].about}"

    def action_design(self) -> None:
        order = list(designs.DESIGNS)
        self.notify(self.set_design(order[(order.index(LOOK.name) + 1) % len(order)]), timeout=2)

    def apply_look(self) -> None:
        design = designs.DESIGNS.get(self.cfg.look.design) or designs.DESIGNS[designs.DEFAULT]
        recolour = use_design(design, self.accent)
        for name in designs.DESIGNS:
            self.set_class(name == design.name, f"-design-{name}")
        self.apply_theme(design)
        for screen in self.screen_stack:
            if isinstance(screen, Dashboard):
                screen.recolour(recolour)
            if screen.is_mounted and hasattr(screen, "restyle"):
                screen.restyle()

    def apply_theme(self, design: designs.Design) -> None:
        if not design.classic:
            self.accent = design.theme.accent
            self.register_theme(design.theme)
            self.theme = design.theme.name
            return
        look = self.cfg.look
        self.accent = look.accent if HEX_RE.fullmatch(look.accent) else DARK.accent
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
        await self.chat.close()
        if self.controller and not self.quitting:
            self.quitting = True
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.stop_controller(), 15)
