"""Flag format derivation, placeholder filter, multi-encoding search and masking.

Input is hostile and can be many megabytes: every regex here has bounded or possessive repeats, so it runs in linear
time. triage.py also ships this file's source into the sandbox, so it must stay importable with the stdlib alone.
"""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .types import Chal

MAX_FOUND = 50
_BODY = r"\{[^{}\x00-\x1f\x7f\ufffd]{1,200}\}"
GENERIC = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_]{1,23}\{[^\s{}\x00-\x1f\x7f\ufffd]{3,200}\}")

# prefix{...} as written in rules and descriptions; the lookbehind skips CSS selectors and LaTeX macros
_EXAMPLE = re.compile(r"(?<![\w.#\\$-])([A-Za-z0-9][\w-]{0,30}[A-Za-z0-9])\\?\{([^};\n]{0,80})\}")
_CONTEXT = re.compile(r"flag|format|wrap", re.I)

_JUNK_BODY = re.compile(r"[\W_xX]*+|(.)\1*+|\[[^\]]*\].*|<[^>]*>|%[a-z]|(?:your|the|insert)?[\W_]*flag", re.I | re.S)
_STRONG = "fake|placeholder|example|redacted|dummy|sample|your|here|insert|testing|test|goes|not"
_VOCAB = re.compile(rf"(?:{_STRONG}|flag|this|the|is|and|an|a|real|text|some|local|for|to|submit|\d|[\W_])*+", re.I)
_LEET = str.maketrans("013457", "oieast")

_B64 = re.compile(rb"[A-Za-z0-9+/_-]{12,}+")
_HEX = re.compile(rb"(?:(?:\\x|0x)?[0-9a-fA-F]{2}[\s:,]{0,2}){6,}+[0-9a-fA-F]?")
_NOT_HEX = re.compile(rb"\\x|0x|[^0-9a-fA-F]")
_ROT13 = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
                       "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm")

CODE = re.compile(r'["`()\\;]')         # in a string found in a file: more likely source code than a flag


def body_of(flag: str) -> str:
    """Text inside the braces; the whole flag if it has none."""
    _, brace, rest = flag.partition("{")
    return rest.removesuffix("}") if brace else flag


def is_placeholder(flag: str) -> bool:
    body = body_of(flag)
    if "{" in flag and _JUNK_BODY.fullmatch(body):
        return True
    if re.match(r"(flag_?)?(prefix|format)\{", flag, re.I):      # "prefix{...}" describes a format, it is not one
        return True
    if len(body) > 100:
        return False
    return any(re.search(_STRONG, b, re.I) and _VOCAB.fullmatch(b) for b in (body, body.translate(_LEET)))


def derive_pattern(event_text: str, chal: Chal | None = None) -> re.Pattern:
    """The challenge's own text wins over the event's; without an example, any prefix{...} is accepted."""
    own = "\n".join([chal.description, *(str(h.get("content") or "") for h in chal.hints)]) if chal else ""
    for text in (own, event_text or ""):
        prefixes: dict[str, None] = {}
        for m in _EXAMPLE.finditer(text):
            near = text[max(0, m.start() - 80):m.end() + 40]
            if _CONTEXT.search(near) or is_placeholder(f"x{{{m[2]}}}"):
                prefixes[m[1]] = None
        if prefixes:
            return re.compile(f"(?:{'|'.join(map(re.escape, list(prefixes)[:10]))}){_BODY}")
    return GENERIC


def looks_like_flag_prefix(flag: str) -> bool:
    return re.search(r"flag|ctf", flag.partition("{")[0], re.I) is not None


def find_flags(data: bytes, pattern: re.Pattern) -> list[str]:
    """Unique matches in raw, UTF-16, base64, hex and rot13 forms, placeholders included."""
    found: dict[str, None] = {}

    def search(text: str, keep=lambda flag: True) -> None:
        for m in pattern.finditer(text):
            if len(found) >= MAX_FOUND:
                return
            if keep(m[0]):
                found[m[0]] = None

    text = data.decode("utf-8", "replace")
    search(text)
    if b"\0" in data:
        for shift in (0, 1):      # offset 1 also covers big-endian ASCII
            search((data[shift:] + b"\0").decode("utf-16-le", "replace"))
    # Every word{...} is a rot13 "match" for the generic pattern, so require a telling prefix there.
    search(text.translate(_ROT13), looks_like_flag_prefix if pattern.pattern == GENERIC.pattern else lambda flag: True)

    joined = re.sub(rb"[\r\n]", b"", data)       # wrapped base64
    for view in (data,) if joined == data else (data, joined):
        for shift in range(4):                   # the run may start with unrelated characters
            search(b"\n".join(_b64(m[0][shift:]) for m in _B64.finditer(view)).decode("utf-8", "replace"))
    for shift in (0, 1):
        search(b"\n".join(_hex(m[0], shift) for m in _HEX.finditer(data)).decode("utf-8", "replace"))
    return list(found)


def _b64(run: bytes) -> bytes:
    run = run[:len(run) // 4 * 4] if len(run) % 4 == 1 else run + b"=" * (-len(run) % 4)
    return base64.b64decode(run.replace(b"-", b"+").replace(b"_", b"/"))


def _hex(run: bytes, shift: int) -> bytes:
    digits = _NOT_HEX.sub(b"", run)[shift:]
    return bytes.fromhex(digits[:len(digits) // 2 * 2].decode())


def mask(flag: str) -> str:
    """For display: the prefix and length only."""
    prefix, brace, _ = flag.partition("{")
    shown = prefix if brace and re.fullmatch(r"\w{1,24}", prefix) else ""
    return f"{shown}{{***}} ({len(body_of(flag))} chars)"
