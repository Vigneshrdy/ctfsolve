"""Content-addressed blob store with memoized deterministic computations."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable


class Blobs:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, sha: str) -> Path:
        if len(sha) != 64 or not all(c in "0123456789abcdef" for c in sha):
            raise ValueError(f"bad sha256: {sha!r}")
        return self.root / sha[:2] / sha[2:]

    def put(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        p = self._path(sha)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(p)
        return sha

    def get(self, sha: str) -> bytes:
        return self._path(sha).read_bytes()

    def memo(self, name: str, key_sha: str, compute: Callable[[], Any]) -> Any:
        """Run compute() once per (name, key_sha); later calls read the cached JSON."""
        p = self.root / "memo" / name / key_sha[:2] / f"{key_sha}.json"
        if p.exists():
            return json.loads(p.read_text())
        value = compute()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(value))
        tmp.replace(p)
        return value
