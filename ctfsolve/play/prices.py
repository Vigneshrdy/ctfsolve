"""List prices, USD per million tokens, read 2026-12-22 from platform.claude.com/docs/en/about-claude/pricing and
developers.openai.com/api/docs/pricing (standard tier).

On a subscription these are equivalents for comparing runs, not charges. Claude Code writes the 1-hour cache.
"""

from __future__ import annotations

import re

# model: (input, cache write, cache read, output)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.20, 0.01, 0.50),
    "claude-sonnet-5-6": (2.0, 4.0, 0.10, 10.0),
    "claude-sonnet-5-5": (2.0, 4.0, 0.10, 10.0),
    "claude-opus-5-6": (4.0, 8.0, 0.20, 20.0),
    "claude-opus-5-5": (4.0, 8.0, 0.20, 20.0),
    # Not configured by default, but the CLI sometimes answers with one of these instead of the model it was given.
    "claude-sonnet-5": (2.0, 4.0, 0.20, 10.0),
    "claude-opus-5": (5.0, 10.0, 0.50, 25.0),
    "claude-opus-4-8": (5.0, 10.0, 0.50, 25.0),
    "claude-opus-4-7": (5.0, 10.0, 0.50, 25.0),
    "claude-opus-4-6": (5.0, 10.0, 0.50, 25.0),
    "claude-sonnet-4-6": (3.0, 6.0, 0.30, 15.0),
    "claude-fable-5": (10.0, 20.0, 1.0, 50.0),
    # OpenAI charges cache writes by lifetime; this is the shorter one. Prompts above 272k tokens cost more, which is
    # not modelled: Codex reports one total for many requests, and the default context caps stay far below that.
    "gpt-6.3-astra": (8.0, 10.0, 0.40, 40.0),
    "gpt-6.2-astra": (8.0, 10.0, 0.40, 40.0),
    "gpt-6.2-sol": (2.0, 2.5, 0.10, 10.0),
    "gpt-6.1-sol": (2.0, 2.5, 0.10, 10.0),
    "gpt-6.1-terra": (1.0, 1.25, 0.05, 5.0),
    "gpt-6-luna": (0.10, 0.125, 0.01, 0.50),
    "gpt-6-astra": (10.0, 12.5, 1.0, 50.0),
    "gpt-6-sol": (2.0, 2.5, 0.20, 10.0),
}
HAIKU_LONG = 100_000            # above this prompt size every Haiku price is five times higher


def price(model: str, extra: dict | None = None) -> tuple | None:
    """`extra` is the [prices] table of config.toml. OpenCode names are provider/model."""
    name = model.rpartition("/")[2]
    if extra and (model in extra or name in extra):
        return tuple(extra.get(model) or extra[name])
    return PRICES.get(re.sub(r"-(\d{8}|\d{4}-\d\d-\d\d)$", "", name))         # a dated snapshot costs the same


def cost_usd(model: str, u, extra: dict | None = None, configured: str = "") -> float:
    """`u` has input, cache_write, cache_read, output. A CLI may report another model than the configured one; if that
    has no price, the configured one's is used. The config check refuses stages without a price."""
    billed = model if price(model, extra) else configured
    i, w, r, o = price(billed, extra)
    usd = (u.input * i + u.cache_write * w + u.cache_read * r + u.output * o) / 1e6
    if "haiku" in billed and u.input + u.cache_write + u.cache_read > HAIKU_LONG:
        usd *= 5
    return usd
