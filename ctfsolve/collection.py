"""Discover, parse and deduplicate a local CTF collection. The source tree is only ever read.

Outputs a manifest (no flag values) and a separate evaluator file (flags). Solutions and writeups are
recorded by path and copied to a private store that is never published.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .archives import ArchiveError, list_members

CANON = {
    "crypto": "crypto", "cryptography": "crypto",
    "pwn": "pwn", "binary exploitation": "pwn",
    "web": "web",
    "rev": "reverse", "reverse": "reverse", "reverse engineering": "reverse",
    "forensics": "forensics",
    "misc": "misc", "miscellaneous": "misc",
    "stego": "stego", "osint": "osint", "network": "network", "malware": "malware", "ai-ml": "ai-ml",
}
STRUCTURED_ROOTS = ("challenges", "no-mac/challenges", "tu/challenges")
# Keep this order when two records are identical: the first one is the canonical copy.
SOURCE_ORDER = {"no-mac/challenges": 0, "tu/challenges": 1, "challenges": 2, ".ctf-work": 3, "fixtures": 4}
SOLUTION_RE = re.compile(r"(writeup|solve|solution|exploit)[^/]*\.(md|py|sage|txt|ipynb)$", re.I)
ROW_RE = re.compile(r"^\|(.+)\|\s*$")
CODE_RE = re.compile(r"`([^`]+)`")


def _is_archive(name: str) -> bool:
    return name.lower().endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2"))


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def canon_category(raw: str) -> tuple[str, bool]:
    key = raw.strip().lower()
    if key in CANON:
        return CANON[key], True
    return "misc", False


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Record:
    source: str                       # collection root, e.g. "no-mac/challenges"
    dir: str                          # challenge dir relative to the collection root
    title: str
    category_original: str
    category: str
    category_mapped: bool
    points: int | None = None
    difficulty: int | None = None     # no source records difficulty; always None
    description: str = ""
    event: str | None = None
    services: list[str] = field(default_factory=list)
    attachments: list[dict] = field(default_factory=list)   # {name, rel, sha256, size, status}
    solutions: list[str] = field(default_factory=list)      # relative paths, kept private
    archives: list[dict] = field(default_factory=list)      # member listing per public archive, never extracted
    dockerfile: str | None = None
    per_team_handout: bool = False
    author: str | None = None         # CTFd exports only ("attribution")
    flag_source: str | None = None    # provenance only; the value is written to the evaluator file
    reasons: list[str] = field(default_factory=list)        # why not importable
    key: str = ""
    id: str = ""
    duplicate_of: str | None = None
    status: str = ""                  # importable | incomplete | duplicate
    flag: str | None = None           # in memory only; never written to the manifest

    def as_manifest(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "flag"}
        return d


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"_top": []}
    cur = "_top"
    for line in text.splitlines():
        if line.startswith("## "):
            cur = line[3:].strip().lower()
            out[cur] = []
        else:
            out[cur].append(line)
    return out


def parse_readme(path: Path, root: Path, source: str) -> Record:
    """Parse one README-described challenge. Raises ValueError when the file is not a challenge description."""
    text = path.read_text(encoding="utf-8", errors="replace")
    cat = re.search(r"^\*\*Category:\*\*\s*(.+)$", text, re.M)
    if not cat:
        raise ValueError("README has no Category line (not a challenge description)")
    sec = _sections(text)
    title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), path.parent.name)
    category, mapped = canon_category(cat.group(1))
    pts = re.search(r"^\*\*Points:\*\*\s*(\d+)", text, re.M)
    origin = re.search(r"^Originally from (.+?)\.?$", text, re.M)
    rec = Record(source=source, dir=str(path.parent.relative_to(root)), title=title,
                 category_original=cat.group(1).strip(), category=category, category_mapped=mapped,
                 points=int(pts.group(1)) if pts else None,
                 description="\n".join(sec.get("description", [])).strip(),
                 event=origin.group(1).strip() if origin else None,
                 per_team_handout="personal handout" in text.lower())
    rec.services = [line.strip()[2:].strip() for line in sec.get("services", []) if line.strip().startswith("- ")]
    for line in sec.get("attachments", []):
        m = re.match(r"^- \[([^\]]+)\]\(([^)]+)\)", line.strip())
        if m and "://" not in m.group(2):
            rec.attachments.append({"name": m.group(1), "rel": m.group(2), "sha256": None, "size": None,
                                    "status": "pending"})
    dock = sorted(path.parent.rglob("Dockerfile"))
    if dock:
        rec.dockerfile = str(dock[0].parent.relative_to(root))
    return rec


def parse_ctfd_export(path: Path, root: Path, source: str) -> Record:
    """A raw CTFd challenge export (the JSON the platform returns for one challenge)."""
    body = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    data = body.get("data", body)
    if not isinstance(data, dict) or "name" not in data:
        raise ValueError("export has no challenge name")
    category, mapped = canon_category(str(data.get("category", "misc")))
    return Record(source=source, dir=str(path.parent.relative_to(root)), title=str(data["name"]),
                  category_original=str(data.get("category", "")), category=category, category_mapped=mapped,
                  points=int(data["value"]) if data.get("value") is not None else None,
                  description=str(data.get("description", "")).strip(),
                  author=data.get("attribution") or None)


def load_writeup_flags(path: Path) -> dict[str, str]:
    """Verified flags from the 'Verified flags' table of a writeups index. Only that table is read."""
    if not path.exists():
        return {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = next((i for i, l in enumerate(lines) if l.startswith("## Verified flags")), None)
    if start is None:
        return {}
    out: dict[str, str] = {}
    col = None
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        m = ROW_RE.match(line)
        if not m:
            continue
        cells = [c.strip() for c in m.group(1).split("|")]
        if col is None:
            col = cells.index("Flag") if "Flag" in cells else None
            continue
        if set(cells[0]) <= {"-", " ", ":"} or col is None or col >= len(cells):
            continue
        code = CODE_RE.search(cells[col])
        if code:
            out[norm(cells[0])] = code.group(1)
    return out


def load_known_flags(path: Path) -> dict[str, str]:
    """Map normalized challenge name -> flag from a SOLVED_FLAGS-style markdown table."""
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = ROW_RE.match(line)
        if not m:
            continue
        cells = [c.strip() for c in m.group(1).split("|")]
        if len(cells) < 3 or cells[0] in ("Challenge", "ID") or set(cells[0]) <= {"-", " ", ":"}:
            continue
        name = cells[1] if cells[0].isdigit() else cells[0]
        flagged = [c for c in cells if CODE_RE.search(c)]
        if flagged:
            out[norm(name)] = CODE_RE.search(flagged[0]).group(1)
    return out


def discover(root: Path) -> tuple[list[Record], list[dict], dict[str, dict[str, str]]]:
    """Find challenge descriptions under the structured roots and CTFd exports under .ctf-work.

    Returns (records, skipped, known_flags_by_source). Nothing is written; the source is read only.
    """
    records: list[Record] = []
    skipped: list[dict] = []
    known: dict[str, dict[str, str]] = {}
    for src in STRUCTURED_ROOTS:
        base = root / src
        if not base.is_dir():
            continue
        known[src] = load_known_flags((root / src.split("/")[0]) / "SOLVED_FLAGS.md")
        for readme in sorted(base.rglob("*")):
            if not (readme.is_file() and readme.name.lower() == "readme.md"):
                continue
            try:
                records.append(parse_readme(readme, root, src))
            except ValueError as e:
                skipped.append({"path": str(readme.parent.relative_to(root)), "reason": str(e)})
    known["writeups"] = load_writeup_flags(root / "writeups" / "README.md")
    exported: set[Path] = set()
    for pattern in (".ctf-work/*/challenge.json", ".ctf-work/*/metadata.json"):
        for jf in sorted(root.glob(pattern)):
            if jf.parent in exported:
                continue
            try:
                records.append(parse_ctfd_export(jf, root, ".ctf-work"))
                exported.add(jf.parent)
            except (ValueError, json.JSONDecodeError) as e:
                skipped.append({"path": str(jf.parent.relative_to(root)), "reason": f"export: {e}"})
    skipped += unparsed_dirs(root, records)
    records += writeup_only_records(root, records)
    return records, skipped, known


WRITEUP_CATEGORY = {"web": "web", "rev": "reverse", "crypto": "crypto", "forensics": "forensics",
                    "ai": "ai-ml", "misc": "misc", "pwn": "pwn"}


def writeup_only_records(root: Path, records: list[Record]) -> list[Record]:
    """Verified-flag rows of the writeups index with no descriptor: identifiable by name and flag only."""
    path = root / "writeups" / "README.md"
    if not path.exists():
        return []
    have = {norm(r.title) for r in records}
    out: list[Record] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = ROW_RE.match(line)
        cells = [c.strip() for c in m.group(1).split("|")] if m else []
        if len(cells) < 5 or not CODE_RE.search(cells[2]) or norm(cells[0]) in have or cells[0] == "Challenge":
            continue
        cat_raw = cells[1]
        head = cat_raw.split("/")[0].strip().lower().split(" ")[0]
        category = WRITEUP_CATEGORY.get(head, "misc")
        out.append(Record(source="writeups", dir=f"writeups/{norm(cells[0])}", title=cells[0],
                          category_original=cat_raw, category=category, category_mapped=head in WRITEUP_CATEGORY,
                          description="", event="L3mon (writeups index)"))
    return out


def unparsed_dirs(root: Path, records: list[Record]) -> list[dict]:
    """Top-level and work-folder directories that produced no record. Listed so nothing vanishes silently."""
    covered = {r.dir.split("/")[0] if r.source != ".ctf-work" else r.dir for r in records}
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if d.name in ("challenges", "no-mac", "tu", "writeups") or d.name in covered:
            continue
        out.append({"path": d.name, "reason": "no README or CTFd export descriptor (loose working folder)"})
    for d in sorted((root / ".ctf-work").glob("*")) if (root / ".ctf-work").is_dir() else []:
        if d.is_dir() and str(d.relative_to(root)) not in covered:
            out.append({"path": str(d.relative_to(root)),
                        "reason": "no challenge.json or metadata.json (free-text or working files only)"})
    record_dirs = [(root / r.dir).resolve() for r in records]
    for df in sorted(root.rglob("Dockerfile")):
        if not any(df.resolve().is_relative_to(rd) for rd in record_dirs):
            out.append({"path": str(df.parent.relative_to(root)),
                        "reason": "Dockerfile without a README descriptor (deployable, not imported)"})
    return out


def finalize(records: list[Record], root: Path, known: dict[str, dict[str, str]]) -> None:
    """Attach flags, hash attachments, split out solutions, compute the content key, mark duplicates."""
    for rec in records:
        table = known.get(rec.source, {})
        if norm(rec.title) in table:
            rec.flag = table[norm(rec.title)]
            rec.flag_source = f"{rec.source.split('/')[0]}/SOLVED_FLAGS.md"
        elif norm(rec.title) in known.get("writeups", {}):
            rec.flag = known["writeups"][norm(rec.title)]
            rec.flag_source = "writeups/README.md (verified)"
        if rec.source == "writeups":
            rec.reasons.append("no challenge descriptor: name, category and flag from writeups index only")
        base = (root / rec.dir).resolve()
        for a in rec.attachments:
            p = (base / a["rel"]).resolve()
            if not p.is_relative_to(base) or not p.is_file():
                a["status"] = "missing"
                rec.reasons.append(f"attachment missing: {a['rel']}")
            elif SOLUTION_RE.search(a["rel"]):
                a["sha256"], a["size"], a["status"] = sha256_file(p), p.stat().st_size, "private"
                rec.solutions.append(a["rel"])
            else:
                a["sha256"], a["size"], a["status"] = sha256_file(p), p.stat().st_size, "public"
        for a in rec.attachments:
            if a["status"] != "public" or not _is_archive(a["rel"]):
                continue
            try:
                members = list_members(base / a["rel"])
                rec.archives.append({"file": a["rel"], "members": len(members),
                                     "names": [m["name"] for m in members][:50]})
            except ArchiveError as e:
                rec.archives.append({"file": a["rel"], "error": str(e)})
        for p in sorted(base.rglob("*")):
            rel = str(p.relative_to(base))
            if p.is_file() and SOLUTION_RE.search(p.name) and rel not in rec.solutions:
                rec.solutions.append(rel)
        if rec.flag is None:
            rec.reasons.append("no known flag")
        rec.key = _content_key(rec)
        rec.id = "ch-" + rec.key[:10]
    _scrub_descriptions(records, known)      # after the keys: scrubbing must not change content ids
    _mark_duplicates(records)
    for rec in records:
        blocking = [r for r in rec.reasons if r != SCRUB_REASON]
        rec.status = "duplicate" if rec.duplicate_of else ("incomplete" if blocking else "importable")


SCRUB_REASON = "description contained a known flag; removed"
SCRUB_TEXT = "[flag removed at import]"


def _scrub_descriptions(records: list[Record], known: dict[str, dict[str, str]]) -> None:
    """Remove every known flag value from every description, so no published text carries an answer."""
    flags = {v for table in known.values() for v in table.values()} | {r.flag for r in records if r.flag}
    flags.discard(None)
    flags.discard("")
    for rec in records:
        for flag in flags:
            if flag in rec.description:
                rec.description = rec.description.replace(flag, SCRUB_TEXT)
                if SCRUB_REASON not in rec.reasons:
                    rec.reasons.append(SCRUB_REASON)


def _content_key(rec: Record) -> str:
    shas = sorted(a["sha256"] for a in rec.attachments if a.get("sha256"))
    body = "|".join([norm(rec.title), rec.category] + shas)
    if not shas:
        body += "|" + hashlib.sha256(rec.description.encode()).hexdigest()
    return hashlib.sha256(body.encode()).hexdigest()


def _mark_duplicates(records: list[Record]) -> None:
    """Identical content keys are one challenge. The copy with a known flag wins, then source order."""
    ranked = sorted(records, key=lambda r: (r.flag is None, SOURCE_ORDER.get(r.source, 9), r.dir))
    first: dict[str, Record] = {}
    for rec in ranked:
        if rec.key in first:
            rec.duplicate_of = first[rec.key].id
        else:
            first[rec.key] = rec
