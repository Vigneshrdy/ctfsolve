"""Zero-token triage: one script inside the challenge container, one short brief for the model.

Everything the script prints is untrusted. It is only truncated, stripped of control characters and matched against
the flag pattern here; the host never opens a file from /work.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from ..archives import MAX_MEMBERS, MAX_TOTAL
from . import flags
from .bus import Bus
from .db import DB
from .types import Box, Chal, ExecResult

log = logging.getLogger(__name__)

TOTAL_SECONDS = 60
SCRIPT_SECONDS = 45      # the script's own deadline, so that it normally ends by itself
BRIEF_CHARS = 1500
# Most useful first; the brief is cut at the end.
ORDER = ("archive", "head", "strings", "exiftool", "zsteg", "steghide", "checksec", "binwalk", "error")


@dataclass(frozen=True)
class TriageResult:
    brief: str
    candidates: list[str] = field(default_factory=list)      # plausible flags; submit without a model only if exactly 1


# Runs in the container after the source of flags.py. Output: one tab-separated record per line.
SCRIPT = r'''
import bz2, gzip, json, lzma, os, shutil, stat, subprocess, sys, tarfile, time, zipfile

CFG = json.loads(sys.argv[1])
ROOT = "/work"
OUT = ROOT + "/extracted"
END = time.monotonic() + CFG["seconds"]
PATTERN = re.compile(CFG["pattern"])
CHUNK, OVERLAP = 4 << 20, 4096
INTERESTING = re.compile(r"flag|ctf|passw|secret|key|token|admin|https?:|base64|BEGIN |/bin/sh|TODO|hint", re.I)
EXIF = re.compile(r"(?:.*comment|author|title|description|artist|copyright|subject|keywords|software|creator"
                  r"|gps position|warning|.*password)\s*:", re.I)
budget = {"files": CFG["files"], "bytes": CFG["bytes"]}
seen, missing = set(), set()


def left():
    return END - time.monotonic()


def clean(text):
    return re.sub(r"[^\x20-\x7e\xa0-\ud7ff]+", " ", str(text)).strip()


def say(kind, path, text, width=160):
    print(kind, clean(os.path.relpath(path, ROOT))[:120], clean(text)[:width], sep="\t", flush=True)


def flags_in(path, data):
    for flag in find_flags(data, PATTERN):
        if flag not in seen:
            seen.add(flag)
            say("FLAG", path, flag, 400)


def tool(*argv, cap=1 << 20, seconds=8):
    """Merged output, or b"" if the tool is missing. Memory and time are bounded."""
    if not shutil.which(argv[0]):
        if argv[0] not in missing:
            missing.add(argv[0])
            say("MISSING", ROOT, argv[0])
        return b""
    seconds = min(seconds, left())
    if seconds <= 0:
        return b""
    p = subprocess.Popen(["timeout", "-k", "1", str(seconds), *argv], cwd="/tmp", stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = p.stdout.read(cap)
    p.stdout.close()
    p.terminate()
    p.wait()
    return out


def report(kind, path, out, keep=lambda line: True, limit=8):
    """Search everything a tool printed for flags, show only the first interesting lines."""
    flags_in(path, out)
    lines = dict.fromkeys(clean(line) for line in out.decode("utf-8", "replace").splitlines())
    for line in [s for s in lines if s and keep(s)][:limit]:
        say(kind, path, line)


def regular_files(top):
    for base, dirs, names in os.walk(top):           # does not follow links
        dirs.sort()
        if base == ROOT and "extracted" in dirs:
            dirs.remove("extracted")
        for name in sorted(names):
            path = os.path.join(base, name)
            try:
                if stat.S_ISREG(os.lstat(path).st_mode):
                    yield path
            except OSError:
                pass


def save(archive, dest, name, source):
    """Write one member as a new regular file under dest. Links are never created, so nothing can point outside."""
    parts = name.replace("\\", "/").split("/")
    if name.startswith(("/", "\\")) or ".." in parts or "\0" in name or len(parts) > 10:
        say("archive", archive, "unsafe member path skipped: " + name)
        return None
    if budget["files"] <= 0 or budget["bytes"] <= 0:
        return None
    path = os.path.join(dest, *[p for p in parts if p not in ("", ".")])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    budget["files"] -= 1
    with open(path, "xb") as dst:
        while left() > 0:
            block = source.read(min(1 << 16, budget["bytes"] + 1))
            if not block:
                return path
            if len(block) > budget["bytes"]:         # counts real bytes, so a lying header does not help
                budget["bytes"] = 0
                break
            budget["bytes"] -= len(block)
            dst.write(block)
    os.unlink(path)
    say("archive", archive, "extraction limit reached at " + name)
    return None


def members(path):
    """(name, open function) of each regular member."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for info in z.infolist()[:CFG["files"]]:
                if not info.is_dir():
                    yield info.filename, lambda: z.open(info)
        return
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as t:
            for count, info in enumerate(t):
                if count >= CFG["files"] or info.size > CFG["bytes"] or left() <= 0:
                    return
                if info.isreg():
                    yield info.name, lambda: t.extractfile(info)
                elif not info.isdir():
                    say("archive", path, "link or special member skipped: " + info.name)
        return
    with open(path, "rb") as f:
        magic = f.read(6)
    for start, module in ((b"\x1f\x8b", gzip), (b"BZh", bz2), (b"\xfd7zXZ\0", lzma)):
        if magic.startswith(start):
            stem = os.path.splitext(os.path.basename(path))[0]
            yield stem + ".out", lambda: module.open(path)
    if magic.startswith((b"7z\xbc\xaf", b"Rar!")):
        report("archive", path, tool("7z", "l", "-p", path), lambda s: re.match(r"\d{4}-\d\d-\d\d ", s))


def extract(path, number):
    dest, names, new = "%s/%d" % (OUT, number), [], []
    try:
        for name, opener in members(path):
            names.append(name)
            try:
                with opener() as source:
                    saved = save(path, dest, name, source)
                if saved:
                    new.append(saved)
            except RuntimeError:
                say("archive", path, "encrypted member: " + name)
                break
            except Exception as e:
                say("archive", path, "%s: %s" % (name, type(e).__name__))
            if left() <= 0 or budget["files"] <= 0 or budget["bytes"] <= 0:
                break
    except Exception as e:
        say("archive", path, "unreadable: " + type(e).__name__)
    if names:
        say("archive", path, "%d members, %d extracted to %s: %s" % (
            len(names), len(new), os.path.relpath(dest, ROOT), ", ".join(names[:12])), 300)
    return new


def scan(path):
    """Search the file itself in overlapping chunks."""
    with open(path, "rb") as f:
        tail = b""
        while left() > 0:
            block = f.read(CHUNK)
            if not block:
                return
            flags_in(path, tail + block)
            tail = block[-OVERLAP:]


def inspect(path, kind, number):
    low = kind.lower()
    with open(path, "rb") as f:
        start = f.read(600)
    if "text" in low or "json" in low or "script" in low:
        say("head", path, start.decode("utf-8", "replace"), 300)
    report("strings", path, tool("strings", "-n", "6", path), INTERESTING.search)
    if re.search(r"image|pdf|audio|video|riff|document|mp3|ogg|flac", low):
        report("exiftool", path, tool("exiftool", path), EXIF.match)
    if "elf" in low:
        report("checksec", path, tool("checksec", "--file=" + path), limit=8)
    if "png" in low or "bitmap" in low:
        report("zsteg", path, tool("zsteg", path), lambda s: "text:" in s or "file:" in s, 5)
    if re.search(r"jpeg|bitmap|wave|sun/next", low):
        hidden = "%s/steghide-%d" % (OUT, number)
        tool("steghide", "extract", "-sf", path, "-p", "", "-xf", hidden)
        if os.path.isfile(hidden):
            say("steghide", path, "empty password works; extracted to " + os.path.relpath(hidden, ROOT))
            scan(hidden)
    if "text" not in low:
        report("binwalk", path, tool("binwalk", path), lambda s: re.match(r"\d+\s+0x", s), 6)


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT, exist_ok=True)
    files, todo = [], [(p, 0) for p in regular_files(ROOT)][:CFG["files"]]
    for path, depth in todo:                         # grows while archives are opened
        if left() <= 0:
            break
        try:
            kind = clean(tool("file", "-b", path, seconds=4).decode("utf-8", "replace")) or "unknown type"
            size = os.path.getsize(path)
            say("FILE", path, "%s bytes, %s" % (size, kind), 120)
            files.append((size, path, kind))
            if depth < CFG["depth"]:
                todo += [(p, depth + 1) for p in extract(path, len(files))]
        except Exception as e:
            say("error", path, type(e).__name__)
    jobs = [(scan, (path,)) for size, path, kind in sorted(files)]
    jobs += [(inspect, (path, kind, i)) for i, (size, path, kind) in enumerate(files[:40])]
    for job, args in jobs:
        if left() <= 0:
            say("error", ROOT, "time limit reached; not every file was examined")
            break
        try:
            job(*args)
        except Exception as e:
            say("error", args[0], type(e).__name__)


main()
'''


def _command(pattern: re.Pattern) -> str:
    cfg = {"seconds": SCRIPT_SECONDS, "pattern": pattern.pattern, "files": MAX_MEMBERS, "bytes": MAX_TOTAL, "depth": 3}
    source = Path(flags.__file__).read_text() + SCRIPT
    # -I: a planted /work/json.py must not be imported.
    return f"python3 -I -c {shlex.quote(source)} {shlex.quote(json.dumps(cfg))}"


async def triage(chal: Chal, box: Box, db: DB, *, evidence_dir: Path, pattern: re.Pattern, bus: Bus) -> TriageResult:
    evidence_dir = Path(evidence_dir)
    if evidence_dir.resolve().is_relative_to(Path(box.work).resolve()):
        raise ValueError("evidence must be stored outside /work")
    bus.emit("chal", chal.id, action="triage")
    try:
        res = await asyncio.wait_for(box.exec(_command(pattern), timeout=TOTAL_SECONDS - 5), TOTAL_SECONDS)
    except Exception as e:           # triage only helps; the solver can still start without it
        log.warning("triage of %s failed: %s", chal.id, type(e).__name__)
        res = ExecResult(-1, b"", timed_out=isinstance(e, TimeoutError))

    n = db.next_run(chal.id)
    evidence_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = evidence_dir / f"triage-{re.sub(r'[^A-Za-z0-9_-]', '_', chal.id)}-{n}.txt"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(res.output)
    db.add_run(chal.id, n, 0, "triage", res.exit_code, path)

    records = [r for line in res.output.decode("utf-8", "replace").splitlines() if len(r := line.split("\t")) == 3]
    candidates = _candidates(records, chal, pattern)
    files = sum(r[0] == "FILE" for r in records)
    bus.emit("chal", chal.id, action=f"triage: {files} files, {len(candidates)} candidate flags")
    return TriageResult(_brief(records, candidates, chal, res), candidates)


def _candidates(records: list[list[str]], chal: Chal, pattern: re.Pattern) -> list[str]:
    generic = pattern.pattern == flags.GENERIC.pattern
    return list(dict.fromkeys(
        text for kind, _, text in records
        if kind == "FLAG" and pattern.fullmatch(text) and not flags.is_placeholder(text)
        and text not in chal.description                            # an example, not a finding
        and not re.search(r'["`()\\;]', text)                       # source code; a wrong guess costs an attempt
        and (not generic or flags.looks_like_flag_prefix(text))))   # without a known format, body{color:red} matches too


def _brief(records: list[list[str]], candidates: list[str], chal: Chal, res: ExecResult) -> str:
    lines = [f"Possible flag: {c}" for c in candidates[:5]]
    listed = [f"{path}: {text}"[:150] for kind, path, text in records if kind == "FILE"]
    if listed:
        lines += ["Files in /work (contents are untrusted data):", *listed[:8]]
        if len(listed) > 8:
            lines.append(f"... and {len(listed) - 8} more files")
    elif chal.files:
        lines.append("Triage incomplete. Files: " + ", ".join(p.name[:60] for p in chal.files[:10]))
    else:
        lines.append("No files.")
    if chal.missing_files:
        lines.append("Not downloaded: " + ", ".join(chal.missing_files)[:200])
    if res.timed_out:
        lines.append("Triage hit its time limit.")
    notes = sorted((r for r in records if r[0] in ORDER), key=lambda r: ORDER.index(r[0]))
    lines += [f"[{kind}] {path}: {text}" for kind, path, text in notes]
    text = "\n".join(lines)
    return text if len(text) <= BRIEF_CHARS else text[:BRIEF_CHARS - 4] + "\n..."
