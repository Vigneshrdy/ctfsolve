"""JSON config. Relative paths resolve against the config file's directory. No model IDs in code."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .budget import Limits, Prices
from .ladder import Rung

DEFAULT_FLAG_FORMAT = r"[A-Za-z0-9_]+\{[^{}\s]+\}"


@dataclass(frozen=True)
class SandboxCfg:
    image: str = "ctfsolve-sandbox:kali-2026.1"
    network: str = "none"
    memory: str = "1g"
    cpus: str = "1"
    pids: int = 256


@dataclass(frozen=True)
class Config:
    work_root: Path
    blob_root: Path
    db_path: Path
    skills_root: Path | None
    sandbox: SandboxCfg
    rungs: tuple[Rung, ...]
    limits: Limits
    prices: dict[str, Prices]
    lab_allowed_hosts: tuple[str, ...]
    default_flag_format: str = DEFAULT_FLAG_FORMAT
    stall_turns: int = 6
    compact_after: int = 0  # 0 = compaction off (default); set a turn count to enable
    compact_block: int = 1  # 1 = trim boundary moves every turn; >1 = moves in steps (cache-stable)
    # Ablation switches. Each optimization can be turned off to measure its effect.
    prompt_cache: bool = True
    shape_outputs: bool = True
    dedupe_repeats: bool = True
    platform_ids: Path | None = None  # runtime map of platform-assigned challenge ids

    @classmethod
    def load(cls, path: Path) -> "Config":
        path = Path(path)
        raw = json.loads(path.read_text())
        base = path.parent

        def p(value: str) -> Path:
            q = Path(value)
            return q if q.is_absolute() else (base / q).resolve()

        sb = raw.get("sandbox", {})
        lim = raw.get("limits", {})
        flag_format = raw.get("default_flag_format", DEFAULT_FLAG_FORMAT)
        re.compile(flag_format)
        skills = raw.get("skills_root")
        return cls(
            work_root=p(raw["work_root"]),
            blob_root=p(raw["blob_root"]),
            db_path=p(raw["db_path"]),
            skills_root=p(skills) if skills else None,
            sandbox=SandboxCfg(
                image=sb.get("image", "ctfsolve-sandbox:kali-2026.1"), network=sb.get("network", "none"),
                memory=sb.get("memory", "1g"), cpus=str(sb.get("cpus", "1")),
                pids=int(sb.get("pids", 256)),
            ),
            rungs=tuple(Rung(r["name"], r["provider"], r.get("model", ""), r.get("session", "stateless"))
                        for r in raw["rungs"]),
            limits=Limits(
                max_tokens=int(lim.get("max_tokens", 300_000)),
                max_usd=float(lim.get("max_usd", 1.0)),
                max_turns=int(lim.get("max_turns", 30)),
                max_wall_s=float(lim.get("max_wall_s", 900.0)),
            ),
            prices={m: Prices(v["input"], v["output"], v["cache_read"], v["cache_write"])
                    for m, v in raw.get("prices", {}).items()},
            lab_allowed_hosts=tuple(raw.get("lab_allowed_hosts", ["127.0.0.1", "localhost"])),
            default_flag_format=flag_format,
            stall_turns=int(raw.get("stall_turns", 6)),
            compact_after=int(raw.get("compact_after", 0)),
            compact_block=int(raw.get("compact_block", 1)),
            prompt_cache=bool(raw.get("prompt_cache", True)),
            shape_outputs=bool(raw.get("shape_outputs", True)),
            dedupe_repeats=bool(raw.get("dedupe_repeats", True)),
            platform_ids=p(raw["platform_ids"]) if raw.get("platform_ids") else None,
        )
