"""The designs of the interface. Every design shows the same data with the same keys, so it can be changed at any moment.

`classic` is drawn by tui.py itself. The others share the drawing functions here. `focus`, `btop` and `phosphor` also arrange the
sections in their own way (LAYOUTS for the dashboard, CSS for the other screens); `control` has the arrangement of its reference
picture. All of that needs a window of 110 columns; below that, every design has the compact layout and only brings its colours.
"""

from __future__ import annotations

import math
import time
from collections import Counter
from dataclasses import dataclass

from rich.text import Text
from textual.theme import Theme

from . import tui_art
from .types import Status

LINE = {"solid": "─", "round": "─", "double": "═", "heavy": "━"}
TAGS = {"✓": "[SOLVED]", "!": "[WARN]", "×": "[WRONG]", "i": "[INFO]"}
DIGITS = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111", "4": "101101111001001",
    "5": "111100111001111", "6": "111100111101111", "7": "111001001001001", "8": "111101111101111", "9": "111101111001111",
    ":": "000010000010000",
}


@dataclass(frozen=True)
class Design:
    name: str
    about: str
    theme: Theme
    dim: str
    border: str = ""
    solving: str = ""
    triage: str = ""
    waiting: str = ""
    quiet: str = ""             # queued and new
    parked: str = ""
    live: str = ""
    logo: tuple[str, str] = ("", "")
    category: float = 0.0       # how much of a category's own colour is left
    frames: bool = True
    edge: str = "solid"
    head_edge: str = "solid"
    wrap: tuple[str, str] = ("[ ", " ]")
    upper: bool = True
    bar: tuple[str, str, str, str] = ("█", "░", "[", "]")
    gradient: bool = False
    arrow: str = " ─▶ "
    tags: bool = True
    cards: str = "box"          # a solver is a box, a row like a process, or a tile with its live output
    stats: str = "line"         # the numbers of the head on one line, or below each other in a box
    ladder: str = "line"        # the pipeline as well
    strip: bool = False         # what the chat shows about the run is a strip, not a column
    css: str = ""

    @property
    def classic(self) -> bool:
        return self.name == "classic"

    @property
    def palette(self) -> dict:
        t = self.theme
        return {"GOOD": t.success, "WARN": t.warning, "BAD": t.error, "DIM": self.dim}

    def status_colours(self) -> dict[Status, str]:
        t = self.theme
        return {Status.SOLVING: self.solving, Status.TRIAGE: self.triage, Status.NEEDS_YOU: t.warning, Status.WAITING: self.waiting,
                Status.QUEUED: self.quiet, Status.NEW: self.quiet, Status.PARKED: self.parked, Status.REFUSED: t.error,
                Status.SKIPPED: self.dim, Status.SOLVED: t.success}


def _theme(name: str, bg: str, surface: str, panel: str, fg: str, accent: str, good: str, warn: str, bad: str) -> Theme:
    return Theme(name=f"design-{name}", primary=accent, accent=accent, secondary=accent, success=good, warning=warn, error=bad,
                 foreground=fg, background=bg, surface=surface, panel=panel, dark=True)


# Geometry of the framed designs. EDGE, HEAD and LINE are filled in for each of them.
FRAMES = """
Dashboard.-wide #head { height: 3; padding: 0 1; background: $background; border: HEAD LINE; }
Dashboard.-wide #pipeline {
    height: 2; padding: 0 1; border: none; border-top: EDGE LINE; border-left: EDGE LINE; border-right: EDGE LINE;
}
Dashboard.-wide #waves {
    height: 2; padding: 0 1; border-bottom: EDGE LINE; border-left: EDGE LINE; border-right: EDGE LINE;
}
Dashboard.-wide #celebrate { offset: 0 3; height: 4; }
Dashboard.-wide #countdown { border: EDGE LINE; }
Dashboard.-wide #lanes-head { display: none; }
Dashboard.-wide #lanes.-empty #lanes-head { display: block; }
Dashboard.-wide #lanes-grid { padding: 0; grid-gutter: 0 0; }
Dashboard.-wide .lane { height: 5; background: $background; border: EDGE LINE; }
Dashboard.-wide .lane.-triage { border: EDGE LINE; }
Dashboard.-wide .lane.-selected { border: EDGE $accent; background: $surface; }
Dashboard.-wide .lane.-leaving { border: EDGE LINE; }
Dashboard.-wide .lane.-solved { border: EDGE $success; background: $background; }
Dashboard.-wide Splitter { hatch: "─" $background; }
Dashboard.-wide Splitter.-column { hatch: "│" $background; }
Dashboard.-wide Splitter:hover { hatch: "━" $accent; }
Dashboard.-wide Splitter.-column:hover { hatch: "┃" $accent; }
Dashboard.-wide #table { border: EDGE LINE; }
Dashboard.-wide #side { border: EDGE LINE; background: $background; }
Dashboard.-wide #side > *, Dashboard.-wide #log-box > * { background: $background; }
Dashboard.-wide #log-box, Dashboard.-wide #rate-box { border: EDGE LINE; background: $background; }
Dashboard.-wide #side #rate-box { border: none; border-bottom: solid $foreground 14%; }
Dashboard.-wide #bottom { height: 6; background: $background; }
Dashboard.-wide #feed-wrap { border: EDGE LINE; }
Dashboard.-wide #feed-bar { display: none; }
Dashboard.-wide #feed { background: $background; padding: 0 1; }
ConnectScreen.-wide #connect { background: $background; border: EDGE LINE; max-height: 21; }
ConnectScreen.-wide .bar { background: $background; }
LogScreen #only-log, LogScreen #only-writeup, LogScreen #facts, ChatScreen #only-log, ChatScreen #context, ChatScreen #say-row {
    background: $background; border: EDGE LINE;
}
#ask, #ask.flag-ask { background: $background; border: EDGE $accent; }
.section { background: $background; border: EDGE LINE; padding: 0 2; margin: 0 1; }
.section:focus-within { border: EDGE $accent; }
"""
SHARED = """
#waves Button { background: transparent; color: $accent; border: none; }
#waves Button:hover { background: $accent; color: $background; }
#table > .datatable--header { background: $background; color: $foreground; }
#table > .datatable--odd-row { background: $background; }
#log-head { background: $background; }
ChatScreen.-wide #context { display: block; }
.sec-kicker { color: $foreground; }
"""

DESIGNS: dict[str, Design] = {d.name: d for d in (
    Design("control", "white frames, colour only for states",
           _theme("control", "#0f1110", "#171a19", "#232827", "#eceeed", "#58a6f0", "#3fd46b", "#f0b429", "#f25757"),
           dim="#8b918f", border="#a9afad", solving="#46dd74", triage="#67b0f5", waiting="#f0bd4b", quiet="#c9cecc", parked="#9aa19e",
           live="#f25758", logo=("#3fd46b", "#38c6e8"), css=FRAMES + """
Dashboard.-wide.-short #lanes.-two-rows, Dashboard.-wide.-short #lanes.-many-rows { height: 5; }
Dashboard.-wide.-short #bottom { height: 5; }
Dashboard.-wide.-short #rate-box { display: none; }
LogScreen.-wide #facts { display: block; }
ConnectScreen.-wide.-short #connect { max-height: 16; }
#table > .datatable--cursor, #table:focus > .datatable--cursor { background: $foreground 88%; color: $background; }
"""),
    Design("focus", "calm, almost no borders, one warm accent",
           _theme("focus", "#141413", "#1c1b19", "#2a2825", "#e8e6e0", "#d97757", "#78a882", "#e0a352", "#cf6661"),
           dim="#8a867e", border="#32302c", solving="#dc7c5c", triage="#b9a58c", waiting="#a99f91", quiet="#a8a49b", parked="#7d7971",
           live="#79a983", logo=("#d97757", "#e0a352"), category=0.35, frames=False, wrap=("", ""), upper=False, bar=("━", "─", "", ""),
           arrow="  →  ", tags=False, css="""
Dashboard.-wide #head { border: none; padding: 0 2; background: $background; }
Dashboard.-wide #pipeline { border: none; }
Dashboard.-wide #celebrate { offset: 0 0; }
Dashboard.-wide Splitter.-column { hatch: "│" $panel; }
Dashboard.-wide #feed-bar { display: none; }
Dashboard.-wide #feed-wrap { border-top: solid $panel; }
Dashboard.-wide #quick { border: round $foreground 35%; }
Dashboard.-wide #quick:focus { border: round $accent; }
Dashboard.-wide #log-box > * { background: $background; }
Dashboard.-wide #log { padding: 0 2; }
Dashboard.-wide #notes-box { padding: 0 2; max-height: 9; }
Dashboard.-wide #log-head { padding: 0 2; }
Dashboard.-wide .lane { background: $background; border-left: thick $panel; }
Dashboard.-wide .lane.-selected { background: $surface; border-left: thick $accent; }
Dashboard.-wide .lane.-solved { background: $background; border-left: thick $success; }
Dashboard.-wide #rate-box, Dashboard.-wide #notes-box { border-bottom: none; }
#feed-bar, #bottom, #feed { background: $background; }
#table > .datatable--header { color: $foreground 55%; }
#table > .datatable--cursor, #table:focus > .datatable--cursor { background: $panel; color: $accent; }
ChatScreen #only-log, ChatScreen #only-head, LogScreen #only-log, LogScreen #only-head { background: $background; }
ConnectScreen.-wide #hero { height: 2; margin: 0; }
ConnectScreen.-wide.-short #connect { max-height: 21; }
ConnectScreen.-wide #connect { background: $background; border: none; }
ConnectScreen.-wide .bar { background: $background; }
ChatScreen.-wide #context { display: none; }
ChatScreen.-wide #talk, ChatScreen.-wide #say-row, ChatScreen.-wide #answer-row, LogScreen.-wide #pages { align-horizontal: center; }
ChatScreen.-wide #talk #only-log { width: 100; }
ChatScreen.-wide #say-row { height: 3; }
ChatScreen.-wide #say { width: 100; height: 3; margin: 0; padding: 0 1; border: round $foreground 35%; background: $background; }
ChatScreen.-wide #say:focus { border: round $accent; }
LogScreen.-wide #only-log, LogScreen.-wide #only-writeup { width: 100; background: $background; }
SettingsScreen.-wide #settings-body { align-horizontal: center; }
SettingsScreen.-wide #stage-box, SettingsScreen.-wide #rest { width: 100; }
.section { border: none; border-left: thick $panel; border-top: solid $panel; }
.section:focus-within { border-left: thick $accent; border-top: solid $panel; }
"""),
    Design("btop", "dense rounded panels, gradients and graphs",
           _theme("btop", "#0d1117", "#131922", "#1f2b3b", "#e2e8f0", "#38bdf8", "#4ade80", "#fbbf24", "#fb7185"),
           dim="#6e7f96", border="#60a5fa", solving="#4bdf81", triage="#60a5fb", waiting="#a78bfa", quiet="#94a3b8", parked="#fb923c",
           live="#4bdf82", logo=("#38bdf8", "#a78bfa"), category=1.0, edge="round", head_edge="round", wrap=("┤ ", " ├"), upper=False,
           gradient=True, bar=("■", "·", "", ""), cards="row", stats="box", ladder="box", css=FRAMES + """
ConnectScreen.-wide { layout: horizontal; }
ConnectScreen.-wide #hero { width: 50%; height: 100%; margin: 0; content-align: center middle; }
ConnectScreen.-wide #connect-place { width: 50%; height: 100%; align: center middle; }
ConnectScreen.-wide #connect-shell { width: 100%; height: 100%; }
ConnectScreen.-wide #connect { height: 1fr; max-height: 100%; }
ConnectScreen.-wide #connect-horizon { display: none; }
ChatScreen.-wide #context { dock: left; width: 46; border: round $accent; }
LogScreen.-wide #pages { layout: horizontal; }
LogScreen.-wide #facts { display: block; width: 42; height: 100%; max-height: 100%; border: round $accent; }
LogScreen.-wide #only-log, LogScreen.-wide #only-writeup { width: 1fr; height: 100%; }
SettingsScreen.-wide #settings-body { layout: horizontal; }
SettingsScreen.-wide #stage-box { width: 58%; }
SettingsScreen.-wide #rest { width: 42%; }
Dashboard.-wide #head { border: round $accent; }
Dashboard.-wide #rate-box { border: round $accent; }
Dashboard.-wide #scope { height: 1fr; }
Dashboard.-wide.-short.-counting #top, Dashboard.-wide.-short.-counting #split-top { display: none; }
Dashboard.-wide #celebrate { offset: 0 0; }
Dashboard.-wide #pipeline { border: round #60a5fa; }
Dashboard.-wide #waves { border: none; }
Dashboard.-wide #log-box { border: round $success; }
Dashboard.-wide #notes-box { max-height: 50%; }
Dashboard.-wide #lanes { border: round $success; }
Dashboard.-wide #table { border: round #a78bfa; }
Dashboard.-wide #side { border: round $success; }
Dashboard.-wide #feed-wrap { border: round $warning 70%; }
Dashboard.-wide .lane, Dashboard.-wide .lane.-triage, Dashboard.-wide .lane.-leaving, Dashboard.-wide .lane.-solved {
    border: none; height: 2;
}
Dashboard.-wide .lane.-selected { border: none; height: 2; background: #1a3044; }
#table > .datatable--header { color: $accent; }
#table > .datatable--cursor, #table:focus > .datatable--cursor { background: #1a3044; color: $accent; }
"""),
    Design("phosphor", "green CRT",
           _theme("phosphor", "#050d07", "#08140b", "#0f2a17", "#a8f0b8", "#5cf282", "#7ef59a", "#f0b43c", "#ef6860"),
           dim="#4f9460", border="#2f7541", solving="#5df383", triage="#8fdc9f", waiting="#c9a24a", quiet="#6fb47f", parked="#4f9461",
           live="#7ff69b", logo=("#c8ffd4", "#2fae50"), head_edge="double", bar=("▓", "░", "[", "]"), arrow=" -> ", cards="tile", ladder="box", strip=True, css=FRAMES + """
ConnectScreen.-wide { align: left top; }
ConnectScreen.-wide #hero { dock: bottom; margin: 0; }
ConnectScreen.-wide #connect-place { align: left top; }
ConnectScreen.-wide #connect-shell { width: 100%; }
ConnectScreen.-wide.-short #connect { max-height: 19; }
ConnectScreen.-wide #connect-horizon { display: none; }
ChatScreen.-wide #talk { layout: vertical; }
ChatScreen.-wide #talk #only-log { height: 1fr; }
ChatScreen.-wide #context { width: 100%; height: 10; }
LogScreen.-wide #facts { display: block; dock: bottom; height: 10; max-height: 10; }
SettingsScreen.-wide #rest { layout: grid; grid-size: 2; grid-rows: auto; }
Dashboard.-wide #celebrate { offset: 0 0; height: 3; }
Dashboard.-wide #pipeline { border: solid #2f7541; }
Dashboard.-wide #waves { border: none; }
Dashboard.-wide #scope { height: 1fr; }
Dashboard.-wide #lanes-grid { height: 100%; grid-rows: 1fr; }
Dashboard.-wide .lane { height: 100%; }
#table > .datatable--cursor, #table:focus > .datatable--cursor { background: $accent; color: $background; }
"""),
    Design("classic", "the first design", _theme("classic", "#070a0f", "#0e131b", "#171f2b", "#e6edf5", "#7dd3fc", "#4ade80", "#fbbf24", "#f87171"),
           dim="#8b98ad", solving="#67e8f9", triage="#a5b4fc", waiting="#c4b5fd", quiet="#cbd5e1", parked="#fb923c", tags=False),
)}
DEFAULT = "control"

# How a design arranges the sections, per view (keys 1 to 4). A box is (row or col, size, id, content), a section (name, size) and
# ("|", id, after) a border to drag that belongs to `id` and comes after or before it. Size None leaves it to the CSS.
_LOG = [("notes", None), ("log-head", 1), ("log", "1fr")]
_TOP = ("row", 8, "top", [("rate", "1fr"), ("head", 50)])
_PROMPT = [("quick", 3), ("pipeline", 1), ("waves", 1)]
LAYOUTS: dict[str, dict[int, list]] = {
    "focus": {
        1: [("head", 2), ("row", "1fr", "middle", [("table", 44), ("|", "table", True), ("col", "1fr", "log-box", _LOG)]),
            ("feed", 4), *_PROMPT],
        2: [("head", 2), ("lanes", "1fr"), *_PROMPT],
        3: [("head", 2), ("table", "1fr"), ("|", "feed", False), ("feed", 6), *_PROMPT],
        4: [("head", 2), ("notes", None), ("log-head", 1), ("log", "1fr"), ("|", "table", False), ("table", 7), *_PROMPT],
    },
    "btop": {
        1: [_TOP, ("|", "top", True),
            ("row", "1fr", "middle", [
                ("col", "43%", "left", [("pipeline", "auto"), ("lanes", "1fr"), ("feed", 5)]), ("|", "left", True),
                ("col", "1fr", "right", [("table", "1fr"), ("|", "log-box", False), ("col", "50%", "log-box", _LOG)])]),
            ("waves", 1)],
        2: [_TOP, ("|", "top", True), ("row", "1fr", "middle", [("lanes", "1fr"), ("|", "left", False),
                                                                ("col", 44, "left", [("pipeline", "auto"), ("feed", "1fr")])]), ("waves", 1)],
        3: [_TOP, ("|", "top", True), ("table", "1fr"), ("waves", 1)],
        4: [("row", "1fr", "middle", [("table", 44), ("|", "table", True), ("col", "1fr", "log-box", _LOG)]), ("waves", 1)],
    },
    "phosphor": {
        1: [("head", 3), ("row", "1fr", "middle", [("lanes", "1fr"), ("|", "right", False),
                                                   ("col", 44, "right", [("table", "1fr"), ("pipeline", "auto")])]),
            ("|", "feed", False), ("feed", 5), ("waves", 1)],
        2: [("lanes", "1fr"), ("waves", 1)],
        3: [("head", 3), ("table", "1fr"), ("row", 9, "low", [("rate", "1fr"), ("feed", "1fr")]), ("waves", 1)],
        4: [("head", 3), ("row", "1fr", "middle", [("col", "1fr", "log-box", _LOG), ("|", "table", False), ("table", 44)]), ("waves", 1)],
    },
}


def parts(nodes: list, across: bool = False):
    """(id, size, whether it is beside its neighbours) of every section and box."""
    for name, size, *inner in nodes:
        if name in ("row", "col"):
            yield inner[0], size, across
            yield from parts(inner[1], name == "row")
        elif name != "|":
            yield name, size, across


def lane_columns(d: Design, n: int, width: int) -> int:
    if d.cards == "row" or n <= 1:
        return 1
    if d.cards == "tile":
        return min(4, max(1, width // 40), math.ceil(math.sqrt(n)))
    return min(n, 3, max(1, width // 40))


def css() -> str:
    """The CSS of all designs, each below its class on the app."""
    out = []
    for d in DESIGNS.values():
        if d.classic:
            continue
        text = (SHARED + d.css).replace("HEAD", d.head_edge).replace("EDGE", d.edge).replace("LINE", d.border)
        for rule in text.split("}")[:-1]:
            selectors, body = rule.split("{")
            out.append(", ".join(f".-design-{d.name} {s.strip()}" for s in selectors.split(",")) + " {" + body + "}")
    return "\n".join(out)


# drawing ------------------------------------------------------------------------------------

def title(d: Design, width: int, left: list, right: list = (), line: str = "─") -> Text:
    """Labels in a border (or, without frames, on a line of their own), the right ones at its end."""
    joint = (line * 2, d.border) if d.frames else ("  ·  ", d.dim)

    def group(parts) -> Text:
        out = Text(no_wrap=True)
        for i, part in enumerate(p for p in parts if p):
            text, style = part if isinstance(part, tuple) else (part, f"bold {d.theme.foreground}")
            out.append(*joint if i else ("",))
            out.append(d.wrap[0], d.border or d.dim)
            out.append(text.upper() if d.upper else text, style)
            out.append(d.wrap[1], d.border or d.dim)
        return out

    a, b = group(left), group(right)
    room = width - (6 if d.frames else 0) - b.cell_len     # corners, one line character and one space at each end
    if b and room > 12:
        a.truncate(room - 2, overflow="ellipsis")
        a.append((line if d.frames else " ") * (room - a.cell_len), d.border or d.dim)
        return a + b
    a.truncate(max(1, width - 6), overflow="ellipsis")
    return a


def bar(d: Design, ratio: float, width: int, colour: str) -> Text:
    full, empty, left, right = d.bar
    ratio = max(0.0, min(1.0, ratio))
    n = max(int(ratio > 0), round(ratio * width))
    out = Text(left, style=d.dim)
    for i in range(n):
        at, t = i / max(1, width - 1), d.theme
        out.append(full, (tui_art.blend(t.success, t.warning, at * 2) if at < 0.5 else
                          tui_art.blend(t.warning, t.error, at * 2 - 1)) if d.gradient and colour != t.success else colour)
    out.append(empty * (width - n), tui_art.blend(d.theme.background, d.dim, 0.6))
    return out.append(right, d.dim)


def _fields(d: Design, pairs: list[tuple[str, object, str]], gap: str = "   ") -> Text:
    out = Text(no_wrap=True, overflow="ellipsis")
    for label, value, style in pairs:
        out.append(gap if out else "")
        if label:
            out.append(f"{label.upper()}: " if d.upper else f"{label} ", d.dim)
        out.append(value if isinstance(value, Text) else Text(str(value), style))
    return out


def _spin(dash) -> str:
    return tui_art.SOLVE_SPINNER[int(dash.phase * 10) % len(tui_art.SOLVE_SPINNER)] if dash.animated else "▶"


def head(dash, now: float) -> tuple[Text, Text]:
    """(title, content) of the first section."""
    app, ctl = dash.app, dash.ctl
    d, t, width = app.design, app.design.theme, dash.width_of("#head")
    rows = dash.rows.values()
    count = Counter(r.status for r in rows)
    solved, needs, total, active = count[Status.SOLVED], count[Status.NEEDS_YOU], len(rows), sum(r.live for r in rows)
    secs = max(0, int(now - ctl.started))
    state = (("‖ paused", f"bold {t.warning}") if ctl.paused() else (f"◷ {dash.countdown(now)}", f"bold {t.accent}") if ctl.opens_at
             else (f"↓ {dash.download}", t.accent) if dash.download else (f"● live, {active} active", f"bold {d.live}") if active
             else ("○ idle", d.dim))
    top = title(d, width - (0 if d.frames else 4), ["ctfsolve", dash.event_label(), state],
                [] if d.stats == "box" else [f"elapsed {secs // 3600:02}:{secs // 60 % 60:02}:{secs % 60:02}"], LINE[d.head_edge])
    raw = dash.score.get("score", 0)
    bold = f"bold {t.foreground}"
    part = solved / total if total else 0.0
    progress = Text(f"{solved}/{total} ", bold) + bar(d, part, 20 if width >= 150 or d.stats == "box" else 10, t.success) + Text(f" {part:.0%}", t.success)
    lim = app.cfg.limits
    used = [f"{dash.cost / lim.global_usd:.0%} of ${lim.global_usd:g}"] if lim.global_usd else []
    used += [f"{dash.tokens / lim.global_tokens:.0%} of {dash.human(lim.global_tokens)} tok"] if lim.global_tokens else []
    share = max(dash.cost / lim.global_usd if lim.global_usd else 0, dash.tokens / lim.global_tokens if lim.global_tokens else 0)
    needs_text = [("", f" ! {needs} NEED{'S' if needs == 1 else ''} YOU ", f"bold {t.background} on {t.warning}")] if needs else []
    score = [("score", int(round(dash.shown_score)) if type(raw) in (int, float) else dash.clean(raw, 10), bold),
             ("rank", f"#{dash.clean(dash.score['rank'], 8)}" if dash.score.get("rank") else "-", bold)]
    spent = [("tokens", dash.human(dash.shown_tokens), bold), ("cost", f"${dash.shown_cost:.2f}", bold)]
    budget = [("budget", ", ".join(used) or "no limit", t.error if share >= 1 else t.warning if share >= 0.8 else d.dim)]
    if d.stats == "box":
        clock = [("elapsed", f"{secs // 3600:02}:{secs // 60 % 60:02}:{secs % 60:02}", bold)]
        return top, Text("\n").join([_fields(d, needs_text) if needs else Text("nothing needs you", d.dim), _fields(d, score),
                                     _fields(d, [("solved", progress, "")]), _fields(d, spent), _fields(d, budget), _fields(d, clock)])
    return top, _fields(d, [*needs_text, *score, ("solved", progress, ""), *spent, *budget])


def pipeline(dash) -> tuple[Text, Text]:
    app = dash.app
    d, t = app.design, app.design.theme
    held, live, count = Counter(), Counter(), Counter(r.status for r in dash.rows.values())
    for r in dash.rows.values():
        if r.status in (Status.SOLVING, Status.TRIAGE, Status.WAITING):
            held[r.stage] += 1
            live[r.stage] += r.status is not Status.WAITING
    out = Text(no_wrap=True, overflow="ellipsis")
    names = ["triage", *(dash.clean(s.model, 24).removeprefix("claude-") for s in app.cfg.stages)]
    if d.ladder == "box":
        width = dash.width_of("#pipeline")
        for i, name in enumerate(names):
            style = f"bold {d.solving}" if live[i] else t.foreground if held[i] else d.dim
            out.append(f"S{i} {name[:16]:<17}", style)
            out.append(bar(d, held[i] / max(1, sum(held.values())), max(4, width - 30), d.solving)).append(f" {held[i]:>2}\n", style)
        for n, symbol, style in ((count[Status.SOLVED], "✓", t.success), (count[Status.NEEDS_YOU], "!", t.warning),
                                 (count[Status.QUEUED] + count[Status.NEW] + count[Status.WAITING], "~", d.quiet),
                                 (count[Status.PARKED], "■", d.parked)):
            out.append(f"{symbol} {n}    ", style if n else d.dim)
        return title(d, width, ["pipeline"]), out
    for i, name in enumerate(names):
        out.append(d.arrow if i else "", d.dim)
        style = f"bold {d.solving}" if live[i] else t.foreground if held[i] else d.dim
        out.append(f"{d.wrap[0].strip() if d.upper else ''}S{i} {name}: {held[i]}{d.wrap[1].strip() if d.upper else ''}", style)
    out.append("   │", d.border or d.dim)
    queued = count[Status.QUEUED] + count[Status.NEW] + count[Status.WAITING]
    for n, text, style in ((count[Status.SOLVED], "✓ {} solved", t.success), (count[Status.NEEDS_YOU], "! {} need you", t.warning),
                           (queued, "· {} waiting", d.quiet), (count[Status.PARKED], "■ {} parked", d.parked)):
        out.append("   " + text.format(n), style if n else d.dim)
    return title(d, dash.size.width, ["pipeline"], [dash.ctl.load] if dash.ctl.load else []), out


def _row(dash, r, colour: str, symbol: str, ratio: float, turns: str, cw: int) -> Text:
    """A solver like a line of a process list, and its command."""
    d, t = dash.app.design, dash.app.design.theme
    right = Text(f"  S{r.stage} {r.model.removeprefix('claude-')[:10]}", d.dim)
    right.append(f"{turns:>7}", t.foreground).append(f"{dash.human(r.tokens):>7}", t.foreground)
    one = Text(f"{symbol} ", f"bold {colour}", no_wrap=True).append(r.name, f"bold {t.foreground}")
    one.truncate(max(8, cw - right.cell_len), overflow="ellipsis", pad=True)
    meter = Text("  ").append(tui_art.mini_spark(list(r.trace) or [0.0], 10, colour, tui_art.blend(t.background, d.dim, 0.5)))
    meter.append(" ").append(bar(d, ratio, 8, colour))
    two = Text(f"  {r.action or 'waiting for the first action'}", d.dim, no_wrap=True)
    two.truncate(max(8, cw - meter.cell_len), overflow="ellipsis", pad=True)
    return Text.assemble(one, right, "\n", two, meter)


def _tile(dash, r, one: Text, cw: int, height: int) -> Text:
    """A solver as a small terminal: its state and the end of its log."""
    lines = [one, *[line.copy() for line in list(dash.logs.get(r.cid, ()))[-max(1, height - 1):]]]
    if len(lines) == 1:
        lines.append(Text(r.action or "waiting for output", dash.app.design.dim))
    for line in lines:
        line.no_wrap = True
        line.truncate(cw, overflow="ellipsis")
    return Text("\n").join(lines)


def card(dash, r, gone, cw: int, height: int, now: float) -> tuple[Text, Text]:
    """(title, content) of one solver. `gone` describes one that just ended."""
    app = dash.app
    d, t = app.design, app.design.theme
    label = dash.status[r.status]
    ended = gone is not None
    solved = ended and gone[0] is Status.SOLVED
    colour = t.success if solved else d.dim if ended else label[2]
    right = f"{r.category} ({r.points} pts)" if d.frames else f"{r.category} · {r.points}"
    top = title(d, cw + 4 if d.frames else cw, [(r.name, f"bold {t.foreground}")], [(right, dash.category_colour(r.category))])
    stage = app.cfg.stages[r.stage - 1] if 0 < r.stage <= len(app.cfg.stages) else None
    symbol = _spin(dash) if r.status is Status.SOLVING and not ended else label[0]
    one = Text(no_wrap=True, overflow="ellipsis")
    word = f"{symbol} {label[1]}"
    one.append(word.upper() if d.upper else word, f"bold {colour}")
    if solved and gone[3]:
        one.append(f"  +{gone[3]} pts", f"bold {colour}")
    model = r.model.removeprefix("claude-")
    who = "racing " + "+".join(f"S{n}" for n in sorted(r.sessions)) if len(r.sessions) > 1 else f"S{r.stage} {model}" if r.stage else ""
    turns = f"{r.turns or 0}/{stage.max_turns}" if stage else str(r.turns or 0)
    slim = cw < 48                              # no room for the words
    rest = _fields(d, [*([("", who, t.foreground)] if who else []), ("" if slim else "turns", turns, t.foreground),
                       ("" if slim else "tok", dash.human(r.tokens), t.foreground)], "  ")
    one.append("  ").append(rest)
    ratio = 1.0 if solved else (r.turns or 0) / stage.max_turns if stage and stage.max_turns else 0.0
    if d.cards == "row":
        return Text(""), _row(dash, r, colour, symbol, ratio, turns, cw)
    if d.cards == "tile":
        one.truncate(cw, overflow="ellipsis")
        return top, _tile(dash, r, one, cw, height)
    two = Text(r.action or "waiting for the first action", t.foreground if r.action and not ended else d.dim, no_wrap=True,
               overflow="ellipsis")
    age = f"  {dash.age_label(now - r.last_event_ts)}" if r.last_event_ts else ""
    wide = max(8, cw // 3)
    three = tui_art.mini_spark(list(r.trace) or [0.0], max(8, cw - wide - 11 - len(age)), colour, tui_art.blend(t.background, d.dim, 0.5))
    three.append("  ").append(bar(d, ratio, wide, colour)).append(f" {min(ratio, 1):>4.0%}", colour).append(age, d.dim)
    lines = [one, two, three]
    for line in lines:
        line.truncate(cw, overflow="ellipsis")
    body = Text("\n").join(lines)
    return top, body if d.frames else Text.assemble(top, "\n", body)


def countdown(dash, now: float, width: int) -> tuple[Text, Text]:
    """Big digits until the event starts."""
    d, t, at = dash.app.design, dash.app.design.theme, dash.ctl.opens_at
    left = max(0, int(at - now))
    clock = f"{left // 3600:02}:{left // 60 % 60:02}:{left % 60:02}"
    lines = [" ".join("".join("██" if DIGITS[c][y * 3 + x] == "1" else "  " for x in range(3)) for c in clock) for y in range(5)]
    note = f"starts {time.strftime('%a %H:%M', time.localtime(at))}" if left else "waiting for the event to open"
    pad = " " * max(0, (width - len(lines[0])) // 2)
    out = Text(no_wrap=True)
    for i, line in enumerate(lines):
        out.append(f"{pad}{line}\n", tui_art.blend(*d.logo, i / 4))
    out.append(note.center(width), d.dim)
    return title(d, width + 4, ["event countdown"]), out


def hero(d: Design, width: int, connecting: bool) -> Text:
    """The logo of the login screen, or in a design without frames only the name."""
    if not d.frames:
        text = "connecting to the event..." if connecting else "connect to a CTF event"
        pad = " " * max(0, (width - 72) // 2)           # above the first column of the form
        return Text.assemble(pad, ("ctfsolve", f"bold {d.theme.accent}"), (f"  ·  {text}", d.dim))
    out, pad = Text("\n\n", no_wrap=True), " " * max(0, (width - tui_art._WORDMARK_W) // 2)
    for line in tui_art._WORDMARK:
        out.append(pad)
        for i, ch in enumerate(line):
            out.append(ch, f"bold {tui_art.blend(*d.logo, i / tui_art._WORDMARK_W)}")
        out.append("\n")
    text = "connecting to the event..." if connecting else "automated ctf control room and ai solver pipeline"
    return out.append("\n" + (text.upper() if d.upper else text).center(width), d.theme.accent if connecting else d.dim)


def context(dash, chat, width: int) -> Text:
    """What the chat shows of the run: a column beside the conversation, or a strip with its parts side by side."""
    d, t = dash.app.design, dash.app.design.theme
    rows = sorted(dash.rows.values(), key=lambda r: r.order())
    count = Counter(r.status for r in rows)
    found: list[Text] = []

    def part(name: str) -> Text:
        found.append(Text().append((name.upper() if d.upper else name) + "\n", f"bold {t.foreground}"))
        return found[-1]

    out = part("Run")
    for label, n, style in (("solved", f"{count[Status.SOLVED]}/{len(rows)}", t.success), ("active", sum(r.live for r in rows), d.solving),
                            ("need you", count[Status.NEEDS_YOU], t.warning), ("parked", count[Status.PARKED], d.parked)):
        out.append(f"  {label:<10}", d.dim).append(f"{n}\n", style)
    for name, status, style in (("Need you", Status.NEEDS_YOU, t.warning), ("Solving", Status.SOLVING, d.solving)):
        if some := [r for r in rows if r.status is status]:
            out, most = part(name), 5 if d.strip else 8
            for r in some[:most]:
                out.append(f"  {r.name[:34]}\n", style)
            if len(some) > most:
                out.append(f"  +{len(some) - most} more\n", d.dim)
    out = part("This chat")
    out.append(f"  {chat.model}\n  {chat.tokens:,} tokens, ${chat.usd:.3f}\n", d.dim)
    out = part("Try")
    for text in ("why is X parked?", "give X the hint ...", "retry all parked crypto", "at most 3 at once", "list the files of X"):
        out.append(f"  {text}\n", d.dim)
    if not d.strip:
        return Text("\n").join(found)
    columns, each = [p.split("\n") for p in found], max(12, width // len(found))
    lines = []
    for y in range(max(map(len, columns))):
        line = Text(no_wrap=True)
        for column in columns:
            cell = column[y].copy() if y < len(column) else Text()
            cell.truncate(each - 1, overflow="ellipsis", pad=True)
            line.append_text(cell).append(" ")
        lines.append(line)
    return Text("\n").join(lines)


def tag(d: Design, line: Text) -> Text:
    """A line of the activity feed with a word instead of a symbol."""
    word = TAGS.get(line.plain[9:10])
    if not d.tags or not word or line.plain[10:11] != " ":
        return line
    style = next((s.style for s in line.spans if s.start <= 9 < s.end), "")
    return line[:9] + Text(f"{word:<8}", style) + line[10:]
