"""Deterministic triage: identify file types by magic bytes, route unknown categories, find skills."""

from __future__ import annotations

import re
from pathlib import Path

from .output import looks_binary

MAGIC = [
    (b"\x7fELF", "elf"), (b"MZ", "pe"), (b"%PDF", "pdf"), (b"\x89PNG", "png"),
    (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif"), (b"PK\x03\x04", "zip"),
    (b"\x1f\x8b", "gzip"), (b"BZh", "bzip2"), (b"Rar!", "rar"), (b"7z\xbc\xaf", "7z"),
    (b"\xd4\xc3\xb2\xa1", "pcap"), (b"\xa1\xb2\xc3\xd4", "pcap"), (b"\xca\xfe\xba\xbe", "java-class"),
]
ROUTE = {
    "elf": "reverse", "pe": "reverse", "java-class": "reverse",
    "pcap": "network", "png": "stego", "jpeg": "stego", "gif": "stego",
    "pdf": "forensics", "zip": "misc", "gzip": "misc", "bzip2": "misc", "rar": "misc", "7z": "misc",
}
SKILL_DIRS = {
    "crypto": "ctf-crypto", "pwn": "ctf-pwn", "reverse": "ctf-reverse", "web": "ctf-web",
    "forensics": "ctf-forensics", "stego": "ctf-stego", "network": "ctf-network",
    "osint": "ctf-osint", "misc": "ctf-misc", "ai-ml": "ctf-ai-ml", "malware": "ctf-malware",
}


def identify(data: bytes) -> str:
    for magic, kind in MAGIC:
        if data.startswith(magic):
            return kind
    return "binary" if looks_binary(data) else "text"


def route(kinds: list[str]) -> str:
    """Category from file kinds. A hypothesis only; the solver can override it."""
    for k in kinds:
        if k in ROUTE:
            return ROUTE[k]
    return "misc"


def skill_path(skills_root: Path | None, category: str) -> Path | None:
    if skills_root is None or category not in SKILL_DIRS:
        return None
    p = skills_root / SKILL_DIRS[category] / "SKILL.md"
    return p if p.is_file() else None


def skill_description(path: Path | None) -> str:
    """Only the one-line description goes into the prompt. The full file is read on request."""
    if path is None:
        return ""
    m = re.search(r"^description:\s*(.+)$", path.read_text(), re.MULTILINE)
    return m.group(1).strip()[:300] if m else ""
