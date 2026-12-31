"""config.toml: stage ladder, limits, filters, look, machines. Secrets are never accepted here."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import asdict, dataclass, field, fields, replace
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from .prices import price

BACKENDS = ("claude", "codex", "opencode")
EFFORTS = ("", "low", "medium", "high", "xhigh", "max")
TABLES = ("limits", "filters", "options", "look")


class ConfigError(ValueError):
    pass


@dataclass
class Stage:
    backend: str = "claude"
    model: str = "claude-haiku-5-5"
    effort: str = ""               # empty = the model's default
    max_turns: int = 15
    budget_usd: float = 0.0        # list-price equivalent; 0 = no limit
    max_context: int = 80_000      # end the stage when one prompt reaches this many tokens
    retries: int = 0               # extra attempts of this stage before escalating


@dataclass
class Limits:
    concurrency: int = 6
    auto: bool = True              # adjust it to the load of this computer, between 1 and auto_max
    auto_max: int = 12
    global_usd: float = 0.0       # list-price equivalent; 0 = no limit
    global_tokens: int = 0         # 0 = no limit
    output_chars: int = 3000
    run_timeout: int = 60
    max_run_timeout: int = 300
    poll_seconds: int = 20


@dataclass
class Filters:
    categories: list[str] = field(default_factory=list)
    min_points: int = 0
    max_points: int = 0            # 0 = no maximum
    only: list[str] = field(default_factory=list)      # platform ids; empty = all
    unsolved: bool = False         # do not download challenges that are already solved


@dataclass
class Options:
    writeup: bool = True           # of every challenge that was worked on, solved or not
    writeup_ai: bool = True        # a model explains it; without, only the record
    writeup_skip: list[str] = field(default_factory=list)   # categories without a writeup
    memory: bool = True            # learn from finished challenges and show the lessons to solvers of similar ones
    race: bool = False             # allow the manual race action
    local_lab: bool = False        # permit private addresses as challenge services
    submit: str = "orchestrator"   # the only supported place: one gate, one record of what was sent


@dataclass
class Look:
    design: str = "control"        # one of designs.py; theme and accent belong to "classic"
    theme: str = "ctf-dark"
    accent: str = "#7dd3fc"


TAILNET = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))


def tailnet_address(netloc: str) -> tuple[str, int]:
    """`ip:port` as (ip, port); only loopback and tailnet addresses."""
    host, _, port = netloc.rpartition(":")
    try:
        ip, number = ip_address(host.strip("[]")), int(port)
    except ValueError:
        raise ValueError("a worker address must be <ip>:<port>") from None
    if not (ip.is_loopback or any(ip in net for net in TAILNET)):
        raise ValueError(f"{ip} is not a loopback or tailnet address")
    return str(ip), number


@dataclass
class Machine:
    name: str = ""
    url: str = ""                  # http://<tailnet-ip>:<port>
    concurrency: int = 1

    def address(self) -> tuple[str, int]:
        parts = urlsplit(self.url)
        if parts.scheme != "http" or parts.username is not None or parts.path not in ("", "/") or parts.query:
            raise ValueError("a worker URL must be http://<tailnet-ip>:<port>")
        return tailnet_address(parts.netloc)


def _stages() -> list[Stage]:
    return [Stage("claude", "claude-haiku-5-5", "", 15),
            Stage("claude", "claude-sonnet-5-6", "medium", 25, max_context=150_000),
            Stage("claude", "claude-opus-5-6", "high", 40, max_context=150_000)]


@dataclass
class PlayConfig:
    stages: list[Stage] = field(default_factory=_stages)
    limits: Limits = field(default_factory=Limits)
    filters: Filters = field(default_factory=Filters)
    options: Options = field(default_factory=Options)
    look: Look = field(default_factory=Look)
    machines: list[Machine] = field(default_factory=list)
    # model -> USD per million tokens [input, cache write, cache read, output], for models prices.py does not know
    prices: dict[str, list[float]] = field(default_factory=dict)

    def validate(self) -> "PlayConfig":
        if not self.stages:
            raise ConfigError("at least one stage is required")
        for i, s in enumerate(self.stages, 1):
            if s.backend not in BACKENDS:
                raise ConfigError(f"stage {i}: backend must be one of {BACKENDS}")
            if s.effort not in EFFORTS:
                raise ConfigError(f"stage {i}: effort must be one of {EFFORTS}")
            if s.max_turns < 1 or s.budget_usd < 0 or s.max_context < 5_000 or s.retries < 0:
                raise ConfigError(f"stage {i}: caps must be positive")
            if price(s.model, self.prices) is None:
                raise ConfigError(f"stage {i}: no price known for {s.model!r}, so its budget could not be enforced; "
                                  "add it to [prices] in config.toml")
            if "haiku" in s.model and s.max_context >= 100_000:
                raise ConfigError(f"stage {i}: keep Haiku prompts under 100000 tokens")
        if not 1 <= self.limits.auto_max <= 64:
            raise ConfigError("the automatic maximum must be 1..64")
        names = [m.name for m in self.machines]
        if "" in names or len(set(names)) != len(names):
            raise ConfigError("every machine needs its own name")
        if any(not 1 <= m.concurrency <= 64 for m in self.machines):
            raise ConfigError("a machine's concurrency must be 1..64")
        for m in self.machines:
            try:
                m.address()
            except ValueError as e:
                raise ConfigError(f"machine {m.name}: {e}") from None
        if not (0 if self.machines else 1) <= self.limits.concurrency <= 64:      # 0: only the machines work
            raise ConfigError("concurrency must be 1..64")
        if self.options.submit != "orchestrator":
            raise ConfigError('options.submit = "worker" is not supported: only the orchestrator submits flags')
        if self.limits.poll_seconds < 5:
            raise ConfigError("poll_seconds must be at least 5")
        return self


def _build(cls, raw: dict, where: str):
    known = {f.name for f in fields(cls)}
    if set(raw) - known:
        raise ConfigError(f"{where}: unknown keys {sorted(set(raw) - known)}")
    out = cls()
    for k, v in raw.items():
        cur = getattr(out, k)
        if isinstance(cur, float) and type(v) is int:
            v = float(v)
        if type(v) is not type(cur):
            raise ConfigError(f"{where}.{k}: expected {type(cur).__name__}")
        setattr(out, k, v)
    return out


def load(path: Path | None) -> PlayConfig:
    cfg = PlayConfig()
    if path is None or not Path(path).exists():
        return cfg.validate()
    try:
        raw = tomllib.loads(Path(path).read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    for key, val in raw.items():
        if key == "stages":
            cfg.stages = [_build(Stage, s, f"stages[{i}]") for i, s in enumerate(val)]
        elif key == "machines":
            cfg.machines = [_build(Machine, m, f"machines[{i}]") for i, m in enumerate(val)]
        elif key == "prices":
            for model, p in val.items():
                if not (isinstance(p, list) and len(p) == 4 and all(type(x) in (int, float) and x >= 0 for x in p)):
                    raise ConfigError(f"prices.{model}: expected [input, cache write, cache read, output]")
            cfg.prices = val
        elif key in TABLES:
            setattr(cfg, key, _build(type(getattr(cfg, key)), val, key))
        else:
            raise ConfigError(f"unknown section {key!r}")
    return cfg.validate()


def dumps(cfg: PlayConfig) -> str:
    """JSON scalars and string lists are valid TOML values for every type used here."""
    def table(header: str, obj) -> str:
        return "\n".join([header, *(f"{k} = {json.dumps(v)}" for k, v in asdict(obj).items()), ""])

    parts = [table(f"[{key}]", getattr(cfg, key)) for key in TABLES]
    parts += [table(f"[[{key}]]", item) for key in ("stages", "machines") for item in getattr(cfg, key)]
    if cfg.prices:
        parts.append("\n".join(["[prices]", *(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in cfg.prices.items()), ""]))
    return "\n".join(parts)


def defaults_path() -> Path:
    """Settings for new event folders."""
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ctfsolve" / "config.toml"


def save_defaults(cfg: PlayConfig) -> None:
    defaults_path().parent.mkdir(parents=True, exist_ok=True)
    save(replace(cfg, filters=Filters()), defaults_path())      # categories and points belong to one event


def save(cfg: PlayConfig, path: Path) -> None:
    cfg.validate()
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(dumps(cfg))
    os.replace(tmp, path)
