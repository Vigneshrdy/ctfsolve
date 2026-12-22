"""List prices, USD per million tokens. Source: platform.claude.com/docs/en/about-claude/pricing, read 2026-12-22.

On a subscription these are equivalents for comparing runs, not charges. Claude Code writes the 1-hour cache.
"""

from __future__ import annotations

# model prefix: (input, 1h cache write, cache read, output)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.20, 0.01, 0.50),
    "claude-sonnet-5-6": (2.0, 4.0, 0.10, 10.0),
    "claude-sonnet-5-5": (2.0, 4.0, 0.10, 10.0),
    "claude-opus-5-6": (4.0, 8.0, 0.20, 20.0),
    "claude-opus-5-5": (4.0, 8.0, 0.20, 20.0),
}
HAIKU_LONG = 100_000            # above this prompt size every Haiku price is five times higher


def known(model: str) -> bool:
    return any(model.startswith(p) for p in PRICES)


def cost_usd(model: str, u) -> float:
    """`u` has input, cache_write, cache_read, output. Unknown models cost 0; callers report them as unpriced."""
    price = next((v for p, v in PRICES.items() if model.startswith(p)), None)
    if price is None:
        return 0.0
    i, w, r, o = price
    usd = (u.input * i + u.cache_write * w + u.cache_read * r + u.output * o) / 1e6
    if "haiku" in model and u.input + u.cache_write + u.cache_read > HAIKU_LONG:
        usd *= 5
    return usd
