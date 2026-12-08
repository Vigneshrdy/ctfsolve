"""Challenge metadata: one challenge.json per challenge directory."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

CATEGORIES = ("crypto", "pwn", "reverse", "web", "forensics", "stego", "osint",
              "network", "misc", "ai-ml", "malware", "unknown")
ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@dataclass(frozen=True)
class ChallengeMeta:
    id: str
    name: str
    category: str
    description: str
    files: tuple[str, ...]        # relative to the challenge directory
    dir: Path
    flag_format: str | None = None
    connection: str | None = None
    points: int = 0
    platform_id: str | None = None  # the platform's own id (e.g. CTFd numeric id); defaults to id

    @classmethod
    def load(cls, path: Path, platform_ids: dict[str, str] | None = None) -> "ChallengeMeta":
        path = Path(path)
        raw = json.loads(path.read_text())
        for key in ("id", "name", "category", "description"):
            if key not in raw:
                raise ValueError(f"{path}: missing {key!r}")
        if not ID_RE.fullmatch(raw["id"]):
            raise ValueError(f"{path}: id must match {ID_RE.pattern}")
        if raw["category"] not in CATEGORIES:
            raise ValueError(f"{path}: category must be one of {CATEGORIES}")
        if "platform_id" in raw:
            # Platform ids are runtime state (see platform_ids.py); a definition must not carry one.
            raise ValueError(f"{path}: remove platform_id; it is kept in the runtime platform map")
        return cls(
            id=raw["id"], name=raw["name"], category=raw["category"],
            description=raw["description"], files=tuple(raw.get("files", [])),
            dir=path.parent.resolve(), flag_format=raw.get("flag_format"),
            connection=raw.get("connection"), points=int(raw.get("points", 0)),
            platform_id=(platform_ids or {}).get(raw["id"]),
        )
