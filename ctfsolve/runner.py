"""Per-challenge pipeline: stage files -> triage -> sandboxed solve -> platform verification -> record."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Callable

from .adapter import PlatformAdapter
from .blobs import Blobs
from .cli_backends import ClaudeCLIProvider, CodexCLIProvider
from .budget import Meter
from .config import Config
from .ladder import Ladder, Rung
from .meta import ChallengeMeta
from .models import AnthropicProvider, Provider, ProviderError
from .audit import AuditLog, redact
from .sandbox import DockerSandbox
from .solver import solve
from .store import Store
from .tools import ToolBox
from .triage import identify, route, skill_description, skill_path
from .verify import Verifier


def make_provider(rung: Rung, cfg: Config) -> Provider:
    if rung.provider == "anthropic":
        if not rung.model:
            raise ProviderError(f"rung {rung.name!r} has no model set in config")
        return AnthropicProvider(rung.model, prompt_cache=cfg.prompt_cache)
    if rung.provider == "claude-cli":
        return ClaudeCLIProvider(rung.model, session=rung.session)
    if rung.provider == "codex-cli":
        return CodexCLIProvider(rung.model, session=rung.session)
    raise ProviderError(f"unknown provider {rung.provider!r} for rung {rung.name!r}")


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def stage_files(meta: ChallengeMeta, ws: Path, blobs: Blobs, store: Store) -> list[tuple[str, str]]:
    """Copy challenge files into the workspace. Unchanged files are skipped by content hash."""
    staged = []
    for rel in meta.files:
        src = (meta.dir / rel).resolve()
        if meta.dir not in src.parents:
            raise ValueError(f"file escapes challenge directory: {rel}")
        data = src.read_bytes()
        sha = blobs.put(data)
        store.add_artifact(sha, len(data), f"{meta.id}:{rel}")
        dst = ws / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or hashlib.sha256(dst.read_bytes()).hexdigest() != sha:
            if dst.exists():
                dst.chmod(0o644)
                dst.unlink()
            dst.write_bytes(data)
            dst.chmod(0o444)
        staged.append((rel, sha))
    return staged


def run_challenge(meta: ChallengeMeta, cfg: Config, adapter: PlatformAdapter | None, *,
                  provider_for: Callable[[Rung], Provider] | None = None) -> dict:
    work = cfg.work_root / meta.id
    ws = work / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    blobs = Blobs(cfg.blob_root)
    store = Store(cfg.db_path)
    if adapter is None:
        raise ValueError("no platform adapter: pass a CTFdAdapter for the lab or a FakeAdapter for tests")

    staged = stage_files(meta, ws, blobs, store)
    kinds = [blobs.memo("triage", sha, lambda s=sha: identify(blobs.get(s))) for _, sha in staged]
    category = meta.category if meta.category != "unknown" else route(kinds)
    skill = skill_path(cfg.skills_root, category)
    store.upsert_challenge(meta.id, meta.name, category, "running")

    flag_re = re.compile(meta.flag_format or cfg.default_flag_format)
    verifier = Verifier(store, adapter, flag_re, work)
    if provider_for is None:
        # One provider per rung for the whole solve: a resumed CLI session must persist across turns.
        cache: dict[str, Provider] = {}

        def provider_for(rung: Rung) -> Provider:
            if rung.name not in cache:
                cache[rung.name] = make_provider(rung, cfg)
            return cache[rung.name]
    ladder = Ladder(cfg.rungs, cfg.stall_turns)
    meter = Meter(cfg.limits, cfg.prices)

    t0 = time.monotonic()
    audit = AuditLog(work / "audit.jsonl", meta.id)  # raw local log; work/ is git-ignored
    with DockerSandbox(ws, image=cfg.sandbox.image, network=cfg.sandbox.network,
                       memory=cfg.sandbox.memory, cpus=cfg.sandbox.cpus,
                       pids=cfg.sandbox.pids, audit=audit) as sb:
        toolbox = ToolBox(cid=meta.id, sandbox=sb, blobs=blobs, store=store, verifier=verifier,
                          flag_re=flag_re, candidates_path=work / "candidates.jsonl",
                          skill_path=skill, shape_outputs=cfg.shape_outputs,
                          dedupe=cfg.dedupe_repeats, platform_id=meta.platform_id or meta.id)
        outcome = solve(meta=meta, ladder=ladder, toolbox=toolbox, meter=meter, store=store,
                        provider_for=provider_for, flag_format=flag_re.pattern,
                        system_extra=skill_description(skill), compact_after=cfg.compact_after,
                        compact_block=cfg.compact_block)

    store.set_status(meta.id, outcome.status)
    audit.run_end(outcome.status, outcome.detail)
    report = {
        "challenge": meta.id,
        "category": category,
        "status": outcome.status,
        "detail": redact(outcome.detail),   # model text can carry flag-shaped guesses
        "rung": ladder.rung.name,
        "escalations": ladder.index,
        "wall_s": round(time.monotonic() - t0, 2),
        "budget_stop": meter.stop_reason(),
        "unpriced_turns": meter.unpriced_turns,
        "totals": store.totals(meta.id),
        "staged": [{"file": rel, "sha256": sha} for rel, sha in staged],
    }
    (work / "run.json").write_text(json.dumps(report, indent=2))
    return report
