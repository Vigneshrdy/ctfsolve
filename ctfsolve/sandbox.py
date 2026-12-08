"""Docker sandbox for model-issued commands. Only the challenge workspace is mounted.

Hardening: no capabilities, no-new-privileges, read-only root filesystem, non-root uid,
memory/CPU/pid limits, network 'none' unless an explicit lab network is named.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .audit import AuditLog, now, reason_for

WORKDIR = "/challenge"
FORBIDDEN_NETWORKS = {"host", "bridge", "default", "container"}


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: bytes
    timed_out: bool
    truncated: bool


class DockerSandbox:
    def __init__(self, workspace: Path, *, image: str, network: str = "none",
                 memory: str = "1g", cpus: str = "1", pids: int = 256,
                 max_output: int = 2_000_000, audit: AuditLog | None = None):
        if network in FORBIDDEN_NETWORKS:
            raise ValueError(f"network {network!r} not allowed; use 'none' or a named lab network")
        self.workspace = Path(workspace).resolve()
        self.image = image
        self.network = network
        self.memory = memory
        self.cpus = cpus
        self.pids = pids
        self.max_output = max_output
        self.audit = audit
        self.name = f"ctfs-{uuid.uuid4().hex[:12]}"

    def __enter__(self) -> "DockerSandbox":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def start(self) -> None:
        cmd = [
            "docker", "run", "-d", "--rm", "--name", self.name,
            "--network", self.network,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,size=256m,mode=1777",
            "--memory", self.memory, "--memory-swap", self.memory,
            "--cpus", self.cpus, "--pids-limit", str(self.pids),
            "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{self.workspace}:{WORKDIR}:rw", "-w", WORKDIR,
            self.image, "sleep", "infinity",
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60)

    def exec(self, cmd: str, timeout_s: int = 60) -> ExecResult:
        # Output is capped inside the container so a runaway command cannot exhaust host memory.
        inner = (f"timeout -s KILL {int(timeout_s)} bash -c {shlex.quote(cmd)} 2>&1 "
                 f"| head -c {self.max_output}")
        argv = ["docker", "exec", "-w", WORKDIR, self.name, "bash", "-o", "pipefail", "-c", inner]
        started, t0 = now(), time.monotonic()
        try:
            p = subprocess.run(argv, capture_output=True, timeout=timeout_s + 20)
            res = ExecResult(p.returncode, p.stdout, p.returncode in (124, 137), len(p.stdout) >= self.max_output)
        except subprocess.TimeoutExpired:
            res = ExecResult(124, b"", True, False)
        if self.audit:
            self.audit.exec_record(cmd, started=started, duration_s=time.monotonic() - t0,
                                   exit_code=res.exit_code, timed_out=res.timed_out, truncated=res.truncated,
                                   reason=reason_for(res.exit_code, res.timed_out, res.truncated))
        return res
