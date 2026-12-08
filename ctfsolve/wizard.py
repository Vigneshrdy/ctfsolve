"""Config wizard: writes a run config for one CTFd target. Stores the env var NAME for the token, never the token.

Refuses: non-http(s) URLs, non-loopback hosts unless --allow-remote, sandbox networks other than `none`,
token-looking values (the token env name must be an identifier), and overwriting without --force.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

PROVIDERS = ("claude-cli", "codex-cli", "anthropic")
SESSIONS = ("stateless", "resume")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")


class WizardError(ValueError):
    pass


def validate(*, ctfd_url: str, token_env: str, provider: str, session: str, max_tokens: int,
             max_turns: int, max_wall_s: float, allow_remote: bool) -> dict:
    parts = urlsplit(ctfd_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WizardError(f"CTFd URL must be http(s) with a host: {ctfd_url!r}")
    host = parts.hostname
    if host not in LOOPBACK and not allow_remote:
        raise WizardError(f"{host} is not local. Pass --allow-remote only if you are authorized to test it.")
    if not ENV_NAME.fullmatch(token_env):
        raise WizardError("token env must be a variable NAME like CTFD_TOKEN, not a token value")
    if provider not in PROVIDERS:
        raise WizardError(f"provider must be one of {PROVIDERS}")
    if session not in SESSIONS:
        raise WizardError(f"session must be one of {SESSIONS}")
    if not (1 <= max_tokens <= 5_000_000 and 1 <= max_turns <= 200 and 10 <= max_wall_s <= 7200):
        raise WizardError("limits out of range: tokens 1..5e6, turns 1..200, wall 10..7200 s")
    return {
        "work_root": "work", "blob_root": "blobs", "db_path": "state.sqlite",
        "ctfd": {"url": f"{parts.scheme}://{parts.netloc}", "token_env": token_env},
        "lab_allowed_hosts": [host],
        "sandbox": {"image": "ctfsolve-sandbox:kali-2026.1", "network": "none", "memory": "1g", "cpus": "1", "pids": 256},
        "rungs": [{"name": "r0", "provider": provider, "model": "", "session": session}],
        "limits": {"max_tokens": max_tokens, "max_turns": max_turns, "max_wall_s": max_wall_s},
        "prices": {},
        "stall_turns": 6, "compact_after": 0,
        "prompt_cache": True, "shape_outputs": True, "dedupe_repeats": True,
    }


def write(config: dict, out: Path, force: bool = False) -> Path:
    if out.exists() and not force:
        raise WizardError(f"{out} exists; pass --force to overwrite")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(config, indent=2) + "\n")
    return out
