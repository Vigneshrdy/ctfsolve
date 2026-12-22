"""Pure drawing and animation helpers for the `ctfsolve play` terminal UI.

All functions are bounded, allocation-light, and stdlib + rich.text only.
When `animated=False`, every helper renders a crisp static frame.
"""

from __future__ import annotations

import math

from rich.text import Text

# Unicode Braille 2x4 dot bitmasks: _BRAILLE_BITS[row][col]
_BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)

_PARTIAL_BLOCKS = (" ", "▏", "▎", "▍", "▌", "▋", "▊", "▉", "█")
_MINI_BARS = "▁▂▃▄▅▆▇█"
_SPARK_GLYPHS = ("·", "✧", "✦", "*", "◇")

# 5-row geometric block wordmark ("CTFSOLVE"), exact 55 columns per row
_WORDMARK = (
    "▄█████ ██████ ██████ ▄█████  ▄████▄  ██     ██  ██ ██████",
    "██       ██   ██     ██      ██  ██  ██     ██  ██ ██    ",
    "██       ██   █████   ▀███▄  ██  ██  ██     ██  ██ █████ ",
    "██       ██   ██         ██  ██  ██  ██      ████  ██    ",
    "▀█████   ██   ██     █████▀  ▀████▀  ██████   ██   ██████",
)
_WORDMARK_W = len(_WORDMARK[0])

SOLVE_SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
RADAR_FRAMES = ("○", "◎", "●", "◎")
CHEVRON_FRAMES = ("▸··", "·▸·", "··▸")


def parse_hex(colour: str, fallback: tuple[int, int, int] = (125, 211, 252)) -> tuple[int, int, int]:
    """Parse #rrggbb into (r, g, b), returning fallback for anything else."""
    if isinstance(colour, str) and len(colour) == 7 and colour[0] == "#":
        try:
            return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)
        except ValueError:
            pass
    return fallback


def blend(c1: str, c2: str, t: float) -> str:
    """Linear RGB blend between two #rrggbb colours, clamped to [0, 1]."""
    t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
    r1, g1, b1 = parse_hex(c1)
    r2, g2, b2 = parse_hex(c2)
    return f"#{int(r1 + (r2 - r1) * t):02x}{int(g1 + (g2 - g1) * t):02x}{int(b1 + (b2 - b1) * t):02x}"


def pulse(c1: str, c2: str, phase: float, speed: float = 1.0) -> str:
    """Smooth sinusoidal colour oscillation between c1 and c2."""
    return blend(c1, c2, 0.5 + 0.5 * math.sin(phase * speed))


def approach(current: float, target: float, factor: float = 0.3) -> float:
    """Ease `current` toward `target`, snapping once close enough to read stably."""
    diff = target - current
    if abs(diff) <= max(0.5, abs(target) * 0.004):
        return target
    return current + diff * factor


def smooth_bar(ratio: float, width: int, fill_colour: str, track_colour: str,
               shimmer: float | None = None, glint_colour: str = "#f8fafc") -> Text:
    """Sub-cell horizontal progress bar (8 steps per character) with optional highlight sweep."""
    if width <= 0:
        return Text("")
    clamped = 0.0 if ratio < 0.0 else 1.0 if ratio > 1.0 else ratio
    eighths = clamped * width * 8
    full_cells = int(eighths // 8)
    rem = int(eighths % 8)
    out = Text(no_wrap=True, end="")
    for i in range(width):
        if i < full_cells:
            style = fill_colour
            if shimmer is not None and width > 2:
                dist = abs((i / max(1, width - 1)) - shimmer)
                if dist < 0.16:
                    style = blend(fill_colour, glint_colour, (1.0 - dist / 0.16) * 0.6)
            out.append("█", style=style)
        elif i == full_cells and rem > 0:
            out.append(_PARTIAL_BLOCKS[rem], style=f"{fill_colour} on {track_colour}")
        else:
            out.append("─", style=track_colour)
    return out


def mini_spark(values: list[float], width: int, accent: str, dim: str) -> Text:
    """Single-line block sparkline for compact narrow displays."""
    if width <= 0:
        return Text("")
    samples = values[-width:]
    if len(samples) < width:
        samples = [0.0] * (width - len(samples)) + samples
    peak = max(samples) if samples else 0.0
    out = Text(no_wrap=True, end="")
    if peak <= 0:
        out.append("▁" * width, style=dim)
        return out
    for v in samples:
        level = max(0.0, min(1.0, v / peak))
        idx = int(round(level * (len(_MINI_BARS) - 1)))
        out.append(_MINI_BARS[idx], style=blend(dim, accent, 0.25 + 0.75 * level))
    return out


def activity_trace(samples: list[float], width: int, accent: str, dim: str,
                   idle_age: float, phase: float, animated: bool) -> Text:
    """Per-solver live trace; stays flat when quiet and brightens right after real events."""
    if width <= 0:
        return Text("")
    tail = samples[-width:]
    if len(tail) < width:
        tail = [0.0] * (width - len(tail)) + tail
    peak = max(tail) if tail else 0.0
    out = Text(no_wrap=True, end="")
    if peak <= 0:
        out.append("▁" * width, style=dim)
        return out
    fresh = max(0.0, 1.0 - idle_age / 6.0)
    last_idx = width - 1
    for i, v in enumerate(tail):
        if v <= 0:
            out.append("▁", style=dim)
            continue
        level = max(0.08, min(1.0, v / peak))
        idx = int(round(level * (len(_MINI_BARS) - 1)))
        col = blend(dim, accent, 0.30 + 0.70 * level)
        if animated and i == last_idx and fresh > 0.15:
            col = pulse(col, "#f8fafc", phase, 5.2)
        out.append(_MINI_BARS[idx], style=col)
    return out


def stage_pips(stage: int, total: int, active: bool, phase: float, animated: bool) -> str:
    """Compact inline stage progress dots (plain text, zero markup)."""
    count = max(1, min(total, 5))
    cur = max(0, min(stage, count))
    out = []
    for i in range(1, count + 1):
        if i < cur:
            out.append("●")
        elif i == cur:
            out.append("◉" if active and animated and math.sin(phase * 4.0) > 0.0 else ("◐" if active else "●"))
        else:
            out.append("○")
    return "".join(out)


def _resample(values: list[float], count: int) -> list[float]:
    """Smoothly resample `values` to `count` points using linear interpolation."""
    if count <= 0:
        return []
    if not values:
        return [0.0] * count
    if len(values) == 1:
        return [float(values[0])] * count
    last = len(values) - 1
    out = []
    for i in range(count):
        pos = (i / max(1, count - 1)) * last
        lo = int(pos)
        hi = min(last, lo + 1)
        frac = pos - lo
        out.append(float(values[lo]) * (1.0 - frac) + float(values[hi]) * frac)
    return out


def render_scope(values: list[float], width: int, height: int, accent: str, dim: str, bg: str,
                 phase: float, animated: bool) -> Text:
    """Multi-row filled Braille area oscilloscope scrolling over recent token burn."""
    if width <= 0 or height <= 0:
        return Text("")
    px_w = width * 2
    px_h = height * 4
    pts = _resample(values, px_w)
    peak = max(pts) if pts else 0.0
    scale = max(peak, 1.0)
    has_signal = peak > 0
    heights: list[int] = []
    for x, v in enumerate(pts):
        if not has_signal:
            heights.append(1)
        else:
            val = v / scale
            if animated and x >= px_w - 4 and v > 0:
                val = min(1.0, val * (0.94 + 0.06 * math.sin(phase * 5.0)))
            heights.append(max(1 if v > 0 else 0, min(px_h, int(round(val * px_h)))))

    row_colours = [
        blend(blend(bg, accent, 0.32), accent, 1.0 - (row / max(1, height - 1)) * 0.72)
        for row in range(height)
    ]
    tip_colour = blend(accent, "#ffffff", 0.55)
    idle_col = blend(bg, dim, 0.45)

    out = Text(no_wrap=True)
    for row in range(height):
        if row:
            out.append("\n")
        row_bottom = (height - 1 - row) * 4
        base_col = row_colours[row]
        for col in range(width):
            x0 = col * 2
            h0, h1 = heights[x0], heights[x0 + 1]
            mask = 0
            for dr in range(4):
                y = row_bottom + (3 - dr)
                if y < h0:
                    mask |= _BRAILLE_BITS[dr][0]
                if y < h1:
                    mask |= _BRAILLE_BITS[dr][1]
            if mask == 0:
                out.append(" ")
            elif not has_signal:
                if animated and col == width - 1 and row == height - 1:
                    out.append(chr(0x2800 | mask), style=pulse(idle_col, accent, phase, 2.2))
                else:
                    out.append(chr(0x2800 | mask), style=idle_col)
            else:
                style = pulse(base_col, tip_colour, phase, 4.5) if (col == width - 1 and animated) else base_col
                out.append(chr(0x2800 | mask), style=style)
    return out


def _wave_line(width: int, phase: float, speed: float, freq: float, y_shift: float, amp: float,
               accent: str, dim: str, bg: str, connecting: bool, animated: bool) -> Text:
    line = Text(no_wrap=True)
    sweep = ((phase * (1.7 if connecting else 0.35)) % 1.4) - 0.2
    glint = "#f8fafc" if connecting else blend(accent, "#f8fafc", 0.5)
    base_dim = blend(bg, dim, 0.65)
    for col in range(width):
        mask = 0
        for dc in range(2):
            x = (col * 2 + dc) * freq
            s = math.sin(x - (phase * speed if animated else 0.0) + y_shift)
            s2 = math.sin(x * 0.42 + (phase * speed * 0.52 if animated else 0.0))
            val = 0.5 + 0.5 * (s * amp + s2 * (1.0 - amp))
            r = max(0, min(3, int(round(val * 3))))
            mask |= _BRAILLE_BITS[r][dc]
        pos = col / max(1, width - 1)
        dist = abs(pos - sweep) if animated else 1.0
        glow = max(0.0, 1.0 - dist / (0.16 if connecting else 0.2))
        col_hex = blend(blend(base_dim, accent, 0.32 + 0.38 * (0.5 + 0.5 * math.sin(col * 0.11 + y_shift))),
                        glint, glow * (0.85 if connecting else 0.5))
        line.append(chr(0x2800 | mask), style=col_hex)
    return line


def render_connect_hero(width: int, phase: float, accent: str, fg: str, dim: str, bg: str,
                        connecting: bool, animated: bool, compact: bool) -> Text:
    """Full-canvas opening scene for wide terminals; compact 2-row beacon for 80x24."""
    width = max(24, width)
    speed = 5.4 if connecting else 1.65
    radar = RADAR_FRAMES[int(phase * (6.0 if connecting else 2.2)) % len(RADAR_FRAMES)] if animated else "●"
    radar_col = pulse(accent, "#f8fafc", phase, 6.0 if connecting else 2.4) if animated else accent
    out = Text(no_wrap=True)

    if compact:
        title = "CTFSOLVE // PLAY"
        tag = "  connecting…" if connecting else "  parallel AI solver deck"
        out.append(f"{radar} ", style=f"bold {radar_col}")
        out.append(title, style=f"bold {fg}")
        if len(title) + len(tag) + 3 <= width:
            out.append(tag, style=accent if connecting else dim)
        out.append("\n")
        out.append(_wave_line(width, phase, speed, 0.19, 0.0, 0.65, accent, dim, bg, connecting, animated))
        return out

    # Wide 160x50 opening scene: 12 lines total inside #hero
    out.append(_wave_line(width, phase, speed * 0.7, 0.12, 0.4, 0.55, accent, dim, bg, connecting, animated))
    out.append("\n")
    # Subtle coordinate ruler line flanking the center
    ruler_step = 16
    ruler = Text(no_wrap=True)
    for col in range(width):
        if col % ruler_step == 0 and col + 3 < width:
            ruler.append("┼", style=blend(bg, dim, 0.55))
        elif col % 4 == 0:
            ruler.append("·", style=blend(bg, dim, 0.35))
        else:
            ruler.append(" ")
    out.append(ruler)
    out.append("\n")

    # 5-row geometric block wordmark with animated diagonal shimmer sweep
    pad_l = max(0, (width - _WORDMARK_W) // 2)
    sweep = ((phase * (1.2 if connecting else 0.38)) % 1.6) - 0.3
    bright = blend(accent, "#f8fafc", 0.72)
    deep = blend(bg, accent, 0.58)
    for r_idx, row_str in enumerate(_WORDMARK):
        out.append(" " * pad_l)
        for c_idx, ch in enumerate(row_str):
            if ch == " ":
                out.append(" ")
                continue
            if animated:
                diag = (c_idx / _WORDMARK_W) * 0.8 + (r_idx / 5.0) * 0.2
                dist = abs(diag - sweep)
                glow = max(0.0, 1.0 - dist / 0.18)
                col_hex = blend(blend(deep, accent, 1.0 - r_idx * 0.13), bright, glow * 0.85)
            else:
                col_hex = blend(deep, accent, 1.0 - r_idx * 0.13)
            out.append(ch, style=f"bold {col_hex}")
        out.append("\n")

    # Centered subtitle & live link status
    sub_plain = f"{radar}  PLAY  ·  AUTONOMOUS PARALLEL CTF SOLVER DECK"
    sub_pad = max(0, (width - len(sub_plain)) // 2)
    out.append(" " * sub_pad)
    out.append(f"{radar}  ", style=f"bold {radar_col}")
    out.append("PLAY", style=f"bold {accent}")
    out.append("  ·  AUTONOMOUS PARALLEL CTF SOLVER DECK", style=dim)
    out.append("\n")

    status_txt = "LINKING · establishing connection to event…" if connecting else "STANDBY · awaiting event credentials"
    st_pad = max(0, (width - len(status_txt)) // 2)
    out.append(" " * st_pad)
    out.append(status_txt, style=f"bold {accent}" if connecting else blend(bg, dim, 0.8))
    out.append("\n")

    # Full-width dual-layer signal horizon beneath the wordmark
    out.append(_wave_line(width, phase, speed, 0.11, 0.0, 0.70, accent, dim, bg, connecting, animated))
    out.append("\n")
    out.append(_wave_line(width, phase, speed * 0.65, 0.16, 2.2, 0.50, accent, dim, bg, connecting, animated))
    return out


def render_horizon(width: int, phase: float, accent: str, dim: str, bg: str, animated: bool) -> Text:
    """Quiet ambient signal echo anchoring the bottom of the wide ConnectScreen."""
    width = max(24, width)
    out = Text(no_wrap=True)
    out.append(_wave_line(width, phase, 0.9, 0.10, 1.3, 0.45, accent, dim, bg, False, animated))
    return out


def render_celebration(name: str, points: int, model: str, elapsed: float, duration: float,
                       width: int, good: str, accent: str, fg: str, bg: str,
                       animated: bool, single_line: bool = False, queued: int = 0) -> Text:
    """Deterministic flag-captured ribbon with ease-out sparks and optional queue count."""
    if width <= 8:
        return Text("")
    t = 0.0 if duration <= 0 else max(0.0, min(1.0, elapsed / duration))
    fade = (1.0 - t) ** 1.3 if animated else 0.78
    edge_col = blend(bg, good, 0.35 + 0.65 * fade)
    spark_col = blend(good, "#fef9c3", 0.4 + 0.4 * fade)
    badge = "✓ FLAG CAPTURED"
    detail = f" · {name}"
    if points:
        detail += f" · +{points} pts"
    if model:
        detail += f" · {model}"
    if queued > 0:
        detail += f"  (+{queued} more)"
    core = badge + detail
    max_core = max(len(badge), width - 6)
    if len(core) > max_core:
        core = core[:max_core - 1] + "…"
    head_txt = core[:len(badge)]
    rest_txt = core[len(badge):]

    def spark_field(n: int, seed: int) -> Text:
        seg = Text(no_wrap=True, end="")
        for i in range(max(0, n)):
            wave = math.sin((i * 1.7 + seed) - t * 14.0)
            if animated and wave > 0.62 and fade > 0.12:
                g = _SPARK_GLYPHS[(i + seed) % len(_SPARK_GLYPHS)]
                c = blend(bg, spark_col if (i + int(t * 16)) % 2 == 0 else accent, fade)
                seg.append(g, style=f"bold {c}")
            elif not animated and i % 5 == 2:
                seg.append("·", style=edge_col)
            else:
                seg.append(" ")
        return seg

    pad_total = max(0, width - len(core) - 4)
    left_pad = pad_total // 2
    right_pad = pad_total - left_pad

    out = Text(no_wrap=True)
    if single_line:
        out.append(spark_field(left_pad, 1))
        out.append("  ")
        out.append(head_txt, style=f"bold {good}")
        if rest_txt:
            out.append(rest_txt, style=f"bold {fg}")
        out.append("  ")
        out.append(spark_field(right_pad, 7))
        return out

    # 2 full content lines (widget height MUST be 3 when border-bottom is 1!)
    half = max(0, (width - 2) // 2)
    out.append(spark_field(half, 3))
    out.append("✦", style=f"bold {blend(bg, '#fef9c3', fade)}")
    out.append("✦", style=f"bold {blend(bg, good, fade)}")
    out.append(spark_field(max(0, width - 2 - half), 11))
    out.append("\n")
    out.append(spark_field(left_pad, 5))
    out.append("  ")
    out.append(head_txt, style=f"bold {good}")
    if rest_txt:
        out.append(rest_txt, style=f"bold {fg}")
    out.append("  ")
    out.append(spark_field(right_pad, 13))
    return out
