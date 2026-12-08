"""Platform-assigned challenge ids (e.g. CTFd numeric ids). Runtime state, not challenge definitions.

challenge.json stays deterministic. Ids the platform assigns when a challenge is created are kept in a
git-ignored JSON map: {challenge id: platform id}. The map is rewritten whenever the lab is re-seeded.
"""

from __future__ import annotations

import json
from pathlib import Path


def read_map(path: Path | None) -> dict[str, str]:
    if path is None or not Path(path).exists():
        return {}
    return {str(k): str(v) for k, v in json.loads(Path(path).read_text()).items()}


def write_map(path: Path, mapping: dict[str, str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(sorted(mapping.items())), indent=2) + "\n")
    tmp.replace(path)
