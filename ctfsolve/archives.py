"""Archive inspection and guarded extraction for challenge attachments.

Participant attachments are never modified: archives are listed (names and sizes) for the manifest, and extraction
goes only to a private scratch directory. Traversal, absolute paths, links and oversize members are refused.
"""

from __future__ import annotations

import tarfile
import zipfile
from pathlib import Path

MAX_MEMBERS = 500
MAX_TOTAL = 64 * 1024 * 1024  # 64 MiB uncompressed, per archive


class ArchiveError(ValueError):
    pass


def _safe_name(name: str) -> str:
    p = Path(name)
    if p.is_absolute() or ".." in p.parts or not name or "\x00" in name:
        raise ArchiveError(f"unsafe member path: {name!r}")
    return str(p)


def list_members(path: Path) -> list[dict]:
    """Member names and sizes. Never extracts. Unsafe names raise ArchiveError."""
    out: list[dict] = []
    suffixes = "".join(path.suffixes).lower()
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                _safe_name(info.filename)
                out.append({"name": info.filename, "size": info.file_size, "dir": info.is_dir()})
    elif suffixes.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        with tarfile.open(path) as t:
            for m in t.getmembers():
                _safe_name(m.name)
                if m.issym() or m.islnk():
                    raise ArchiveError(f"link member refused: {m.name!r}")
                out.append({"name": m.name, "size": m.size, "dir": m.isdir()})
    else:
        raise ArchiveError(f"not an archive type this module handles: {path.name}")
    if len(out) > MAX_MEMBERS:
        raise ArchiveError(f"{len(out)} members exceeds {MAX_MEMBERS}")
    if sum(m["size"] for m in out) > MAX_TOTAL:
        raise ArchiveError("uncompressed size exceeds the per-archive cap")
    return out


def extract(path: Path, dest: Path) -> list[str]:
    """Extract into an empty dest after validating every member. Returns the extracted file names."""
    members = list_members(path)  # validates first: nothing is written if any member is unsafe
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise ArchiveError("destination must be empty")
    written: list[str] = []
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            for m in members:
                if m["dir"]:
                    continue
                target = (dest / _safe_name(m["name"])).resolve()
                if not target.is_relative_to(dest.resolve()):
                    raise ArchiveError(f"escapes destination: {m['name']!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(m["name"]) as src, open(target, "wb") as dst:
                    dst.write(src.read())
                written.append(m["name"])
    else:
        with tarfile.open(path) as t:
            for info in t.getmembers():
                if not info.isfile():
                    continue
                target = (dest / _safe_name(info.name)).resolve()
                if not target.is_relative_to(dest.resolve()):
                    raise ArchiveError(f"escapes destination: {info.name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                src = t.extractfile(info)
                with open(target, "wb") as dst:
                    dst.write(src.read())
                written.append(info.name)
    return written
