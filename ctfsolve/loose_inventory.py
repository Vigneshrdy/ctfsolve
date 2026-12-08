"""Read-only inventory of the collection folders that the import skipped.

Reads only. Never writes under the collection root, never executes anything,
never follows symlinks, and never writes text or flag values anywhere: the
flag and description checks leave only booleans and counts behind.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

READ_CAP = 1 << 20  # bytes of each text file that are scanned
SNIFF = 8192  # NUL in this prefix marks a file as binary
CHUNK = 1 << 16
TITLE_BASIS = "inferred from directory name"
CATEGORY_BASIS = "inferred"

# Flag-shaped: prefix{body}. Matched text is never stored.
FLAG_RE = re.compile(r"\b[A-Za-z0-9_]{2,16}\{[^\s{}]{3,200}\}")
# Description-like: a capitalised sentence of six or more words ending in punctuation.
SENTENCE_RE = re.compile(r"\b[A-Z][a-z']+(?:\s+[A-Za-z0-9'\-,]+){5,}[.!?](?=\s|$)")
DOCKERFILE_RE = re.compile(r"^dockerfile(\.|$)", re.IGNORECASE)

# Category keywords, matched against tokens of folder and file names.
# Long keywords also match as substrings (e.g. "cryptography" in "crypto_tools").
CATEGORY_HINTS = {
    "web": ("web", "xss", "sqli", "jwt", "cookie", "php", "flask", "django"),
    "crypto": ("crypto", "rsa", "aes", "cipher", "ecc", "prng", "bigram"),
    "pwn": ("pwn", "overflow", "rop", "shellcode", "heap", "gadget", "libc"),
    "rev": ("rev", "reverse", "crackme", "wasm", "emu", "emulator"),
    "forensics": ("forensic", "forensics", "pcap", "pcapng", "memdump", "carve", "dump"),
    "stego": ("stego", "steg", "png", "jpg", "jpeg", "wav", "gif"),
    "osint": ("osint", "photo", "geo"),
    "ai-ml": ("llm", "prompt", "neural", "model"),
    "mobile": ("apk", "android"),
    "blockchain": ("solidity", "contract", "chain"),
    "misc": ("misc", "game"),
}


def _tokens(names: list[str]) -> set[str]:
    out: set[str] = set()
    for name in names:
        out.update(t for t in re.split(r"[^a-z0-9]+", name.lower()) if t)
    return out


def infer_category(names: list[str]) -> str | None:
    """Most-hit category from name tokens; None when no keyword matches."""
    tokens = _tokens(names)
    joined = " ".join(names).lower()
    best, best_hits = None, 0
    for category, keywords in CATEGORY_HINTS.items():
        hits = sum(1 for k in keywords if k in tokens or (len(k) >= 5 and k in joined))
        if hits > best_hits:
            best, best_hits = category, hits
    return best


def _title(rel: str) -> str:
    base = re.sub(r"[-_.]+", " ", Path(rel).name).strip()
    return base.title() or rel


def _scan_file(path: str) -> tuple[int, str, bytes]:
    """Hash the whole regular file; keep at most READ_CAP bytes for text checks."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        digest = hashlib.sha256()
        size = 0
        head = bytearray()
        with os.fdopen(fd, "rb", closefd=False) as f:
            while chunk := f.read(CHUNK):
                digest.update(chunk)
                size += len(chunk)
                if len(head) < READ_CAP:
                    head += chunk[: READ_CAP - len(head)]
        return size, digest.hexdigest(), bytes(head)
    finally:
        os.close(fd)


def _inside(path: str, base: str) -> bool:
    return path == base or path.startswith(base + os.sep)


def inventory_folder(root: Path, rel: str, reason: str) -> dict:
    """Describe one skipped folder. Records booleans and counts, never text or flags."""
    rec: dict = {"path": rel, "skip_reason": reason, "title": None, "category": None,
                 "text_files": 0, "binary_files": 0, "description_like": False,
                 "flag_shaped": False, "dockerfile": False, "files": [], "symlinks": [],
                 "recoverable": "none"}
    folder = root / rel
    real_root = os.path.realpath(root)
    real_folder = os.path.realpath(folder)
    if os.path.islink(folder) or not _inside(real_folder, real_root) or not folder.is_dir():
        rec["recoverable"] = "none"
        rec["reason"] = "folder missing, not a directory, or a symlink; not read"
        return rec

    names: list[str] = [Path(rel).name]
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            relp = os.path.relpath(path, folder)
            names.append(name)
            if DOCKERFILE_RE.match(name):
                rec["dockerfile"] = True
            if os.path.islink(path):
                target = os.path.realpath(path)
                rec["symlinks"].append({"name": relp, "escapes": not _inside(target, real_folder)})
                continue
            if name in dirnames:
                continue  # os.walk descends into it on its own turn
            if not stat.S_ISREG(os.lstat(path).st_mode):
                rec["files"].append({"name": relp, "kind": "special"})
                continue
            size, sha, head = _scan_file(path)
            rec["files"].append({"name": relp, "size": size, "sha256": sha})
            if b"\x00" in head[:SNIFF]:
                rec["binary_files"] += 1
                continue
            rec["text_files"] += 1
            text = head.decode("utf-8", errors="replace")
            rec["flag_shaped"] = rec["flag_shaped"] or FLAG_RE.search(text) is not None
            rec["description_like"] = rec["description_like"] or SENTENCE_RE.search(text) is not None

    category = infer_category(names)
    rec["title"] = {"value": _title(rel), "basis": TITLE_BASIS}
    if category:
        rec["category"] = {"value": category, "basis": CATEGORY_BASIS}

    has_cat, has_desc, has_flag = category is not None, rec["description_like"], rec["flag_shaped"]
    if has_cat and has_desc and has_flag:
        rec["recoverable"] = "full"
    elif has_cat or has_desc or has_flag:
        rec["recoverable"] = "partial"
    else:
        rec["recoverable"] = "none"
    parts = [
        f"category inferred ({category})" if has_cat else "no category in names",
        "description-like text present" if has_desc else "no description-like text",
        "flag-shaped string present" if has_flag else "no flag-shaped string",
    ]
    rec["reason"] = "; ".join(parts)
    return rec


def build(root: Path, skipped: list[dict]) -> dict:
    folders = [inventory_folder(root, e["path"], e.get("reason", "")) for e in skipped]
    counts = {v: sum(1 for f in folders if f["recoverable"] == v) for v in ("full", "partial", "none")}
    return {"schema": 1, "read_only": True, "root": str(root), "counts": counts, "folders": folders}


def write(out_dir: Path, data: dict) -> Path:
    """Write the JSON with mode 0600 (it holds hashes of private files)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "loose_inventory.json"
    tmp = out_dir / ".loose_inventory.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return target


def summary_table(data: dict) -> str:
    rows = data["folders"]
    width = max((len(r["path"]) for r in rows), default=4)
    lines = [f"{'path':<{width}}  verdict  reason"]
    lines += [f"{r['path']:<{width}}  {r['recoverable']:<7}  {r['reason']}" for r in rows]
    c = data["counts"]
    lines.append(f"counts: full={c['full']} partial={c['partial']} none={c['none']}")
    lines.append(f"flag-shaped strings detected in {sum(r['flag_shaped'] for r in rows)} folder(s) (text not shown)")
    return "\n".join(lines)


def run(root: Path, out_dir: Path) -> int:
    manifest = json.loads((out_dir / "manifest.json").read_text())
    data = build(root, manifest["skipped"])
    target = write(out_dir, data)
    print(summary_table(data))
    print(f"wrote {target} (mode 0600)")
    return 0
