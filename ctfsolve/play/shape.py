"""Turn raw command output into the short text a model sees."""

from __future__ import annotations

import re

# CSI, OSC and two-character escapes, then the remaining control characters except tab and newline.
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text: str) -> str:
    return _CTRL.sub("", _ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n")))


def is_binary(data: bytes) -> bool:
    """NUL bytes or a lot of undecodable text. Colour codes and non-English UTF-8 are text."""
    sample = data[:4096]
    text = _ANSI.sub("", sample.decode("utf-8", errors="replace"))
    bad = text.count("\ufffd") + len(_CTRL.findall(text.replace("\r", "")))
    return b"\0" in sample or bad > max(3, len(text) * 0.05)


def collapse(text: str) -> str:
    out: list[str] = []
    prev, count = None, 0

    def flush() -> None:
        if count > 3:
            out.append(f"{prev}\n[previous line repeated {count - 1} more times]")
        else:
            out.extend([prev] * count)

    for line in text.split("\n"):
        if line == prev:
            count += 1
            continue
        if prev is not None:
            flush()
        prev, count = line, 1
    flush()
    return "\n".join(out)


def shape(data: bytes, limit: int, saved_as: str) -> str:
    """At most about `limit` characters: head plus tail. The full output is at `saved_as` in the container."""
    if not data:
        return "(no output)"
    if is_binary(data):
        return f"[binary, {len(data)} bytes, saved to {saved_as}] first bytes: {data[:48].hex()}"
    text = collapse(clean(data.decode("utf-8", errors="replace"))).strip("\n")
    if len(text) <= limit:
        return text or "(only whitespace)"
    head, tail = limit * 2 // 3, limit // 3
    return (f"{text[:head]}\n[... {len(text) - head - tail} characters cut; full output: {saved_as} "
            f"(use grep/sed on it) ...]\n{text[-tail:]}")
