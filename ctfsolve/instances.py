"""Local challenge instances: one Docker container per challenge, on its own bridge network.

Isolation: per-challenge bridge with NAT disabled (no route out), no inter-container traffic, published only on
127.0.0.1, dropped capabilities, no-new-privileges, read-only root, memory/CPU/pid limits, tmpfs /tmp.
State lives in Docker labels, so there is no separate state file to leak or go stale.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

LABEL = "ctfsolve.instance"
STARTED = "ctfsolve.started"
PORT_LABEL = "ctfsolve.port"


class InstanceError(RuntimeError):
    pass


def _docker(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess:
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise InstanceError(f"docker {args[0]} failed: {p.stderr.strip()[:400]}")
    return p


def names(cid: str) -> dict[str, str]:
    if not cid.replace("-", "").isalnum():
        raise InstanceError(f"bad challenge id {cid!r}")
    return {"image": f"ctfsolve-instance/{cid}:local", "net": f"ctfi-{cid}-net", "ctr": f"ctfi-{cid}"}


def build(cid: str, deploy_dir: Path, flag: str | None) -> str:
    """Build the image from a temporary copy of the deploy context.

    If the Dockerfile copies flag.txt and the collection does not contain one, the known flag is written into the
    temporary copy only. The deploy directory and the participant files are never modified.
    """
    n = names(cid)
    dockerfile = deploy_dir / "Dockerfile"
    if not dockerfile.exists():
        raise InstanceError("no Dockerfile in deploy context")
    with tempfile.TemporaryDirectory(prefix="ctfi-build-") as tmp:
        ctx = Path(tmp) / "ctx"
        shutil.copytree(deploy_dir, ctx)
        if "flag.txt" in dockerfile.read_text() and not (ctx / "flag.txt").exists():
            if not flag:
                raise InstanceError("Dockerfile needs flag.txt and no known flag is recorded")
            (ctx / "flag.txt").write_text(flag + "\n")
        _docker("build", "-q", "-t", n["image"], str(ctx), timeout=900)
    return n["image"]


def _check_owned(cid: str, kind: str, name: str) -> None:
    """Refuse to remove a container or network this module did not label. Absent objects are fine."""
    fmt = "{{index .Config.Labels \"" + LABEL + "\"}}" if kind == "container" else "{{index .Labels \"" + LABEL + "\"}}"
    p = _docker("inspect", "--type", kind, name, "--format", fmt, check=False)
    if p.returncode == 0 and p.stdout.strip() != cid:
        raise InstanceError(f"refusing to remove {kind} {name}: it lacks the {LABEL}={cid} label")


def _check_network(cid: str, net: dict, name: str) -> None:
    opts = net.get("Options") or {}
    labelled = (net.get("Labels") or {}).get(LABEL) == cid
    isolated = (opts.get("com.docker.network.bridge.enable_ip_masquerade") == "false"
                and opts.get("com.docker.network.bridge.enable_icc") == "false")
    if not (labelled and isolated):
        raise InstanceError(f"refusing to reuse network {name}: it is not the isolated network labelled for {cid}")


def start(cid: str, container_port: int | None) -> dict:
    n = names(cid)
    if _docker("inspect", n["ctr"], check=False).returncode == 0:
        raise InstanceError("already exists; use restart or reset")
    if _docker("image", "inspect", n["image"], check=False).returncode != 0:
        raise InstanceError("not built; run build first")
    p = _docker("network", "inspect", n["net"], "--format", "{{json .}}", check=False)
    if p.returncode == 0:
        _check_network(cid, json.loads(p.stdout), n["net"])
    else:
        _docker("network", "create", "--driver", "bridge",
                "-o", "com.docker.network.bridge.enable_ip_masquerade=false",
                "-o", "com.docker.network.bridge.enable_icc=false",
                "--label", f"{LABEL}={cid}", n["net"])
    argv = ["run", "-d", "--name", n["ctr"], "--network", n["net"],
            "--label", f"{LABEL}={cid}", "--label", f"{STARTED}={int(time.time())}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,size=64m,mode=1777",
            "--memory", "256m", "--memory-swap", "256m", "--cpus", "0.5", "--pids-limit", "128",
            "--restart", "no"]
    if container_port:
        argv += ["-p", f"127.0.0.1::{int(container_port)}", "--label", f"{PORT_LABEL}={int(container_port)}"]
    argv.append(n["image"])
    _docker(*argv)
    return status(cid)


def stop(cid: str) -> None:
    n = names(cid)
    _check_owned(cid, "container", n["ctr"])
    _docker("rm", "-f", n["ctr"], check=False)


def restart(cid: str) -> dict:
    labels = _labels(cid)
    if not labels:
        raise InstanceError("not running; start it")
    stop(cid)
    return start(cid, int(labels[PORT_LABEL]) if PORT_LABEL in labels else None)


def reset(cid: str) -> dict:
    """Disposable: remove the container and its network, then start fresh from the built image."""
    labels = _labels(cid)
    port = int(labels[PORT_LABEL]) if labels and PORT_LABEL in labels else None
    teardown(cid)
    return start(cid, port)


def teardown(cid: str) -> None:
    n = names(cid)
    _check_owned(cid, "container", n["ctr"])
    _check_owned(cid, "network", n["net"])
    _docker("rm", "-f", n["ctr"], check=False)
    _docker("network", "rm", n["net"], check=False)


def _labels(cid: str) -> dict:
    p = _docker("inspect", names(cid)["ctr"], "--format", "{{json .Config.Labels}}", check=False)
    return json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else {}


def host_port(cid: str) -> int | None:
    p = _docker("port", names(cid)["ctr"], check=False)
    for line in p.stdout.splitlines():
        if "127.0.0.1:" in line:
            return int(line.rsplit(":", 1)[1])
    return None


def status(cid: str) -> dict:
    p = _docker("inspect", names(cid)["ctr"], check=False)
    if p.returncode != 0:
        return {"id": cid, "state": "absent"}
    st = json.loads(p.stdout)[0]["State"]
    return {"id": cid, "state": st.get("Status"), "exit_code": st.get("ExitCode"),
            "host_port": host_port(cid)}


def health(cid: str, timeout_s: float = 3.0) -> dict:
    st = status(cid)
    if st["state"] != "running":
        return {"id": cid, "healthy": False, "reason": f"state {st['state']}"}
    port = st.get("host_port")
    if port is None:
        return {"id": cid, "healthy": None, "reason": "no published port; container running only"}
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s):
            return {"id": cid, "healthy": True, "port": port}
    except OSError as e:
        return {"id": cid, "healthy": False, "reason": f"tcp connect failed: {e.strerror or e}"}


def cleanup(max_age_s: int = 3600) -> list[str]:
    """Remove labelled instances older than max_age_s, and their networks. Returns the ids removed."""
    out = _docker("ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.Names}}", check=False).stdout.split()
    removed = []
    now = time.time()
    for ctr in out:
        p = _docker("inspect", ctr, "--format", "{{index .Config.Labels \"" + LABEL + "\"}} {{index .Config.Labels \""
                    + STARTED + "\"}}", check=False)
        if p.returncode != 0:
            continue
        cid, started = p.stdout.split()
        if now - int(started) >= max_age_s:
            teardown(cid)
            removed.append(cid)
    return removed
