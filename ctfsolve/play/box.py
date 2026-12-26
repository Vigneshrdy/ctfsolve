"""Challenge scope (which services a solver may reach) and the container it runs in.

Isolation: the solver sits only on a per-challenge `--internal` macvlan network without a parent interface. Unlike an
internal bridge, that gives the Docker host no address on the segment, so there is no gateway to attack and no route
to anywhere. One forwarder container per service host joins that network under the service's name, and passes raw TCP
to the address that was checked when the scope was parsed.
"""

from __future__ import annotations

import asyncio
import errno
import html
import os
import random
import re
import shutil
import socket
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from .types import Chal, ExecResult, Service

IMAGE = "ctfsolve-play:1"
RUN_LABEL = "ctfsolve.play"
CHAL_LABEL = "ctfsolve.chal"
LOCAL_DOCKER = "/var/run/docker.sock"
MAX_SERVICES = 16                                  # challenge text is untrusted; keep the forwarder count bounded
MIN_FREE = 5 * 1024 ** 3                           # bytes the host's disk keeps, whatever solvers write to /work
FILE_LIMIT = 4 * 1024 ** 3                         # largest file a solver can create
SUBNETS = int(IPv4Address("198.18.0.0")), 4096     # /27s of the benchmarking range: never a real service or LAN

SCHEME_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443, "ftp": 21, "ssh": 22}
URL = re.compile(r"""\b([a-z][a-z0-9+.-]{0,20})://(?:[^\s/?\#<>"'`]*@)?(\[[^\]\s]*\]|[^\s/?\#:<>"'`\\\[\](),;*]+)(?::(\d{1,5})(?!\d))?""",
                 re.I)
URL_REST = re.compile(r"""\b[a-z][a-z0-9+.-]{0,20}://[^\s<>"'`]*""", re.I)
NC = re.compile(r"\b(?:nc|ncat|netcat|telnet)((?:\s+--?[a-z][\w-]*)*)\s+([^\s-]\S*)\s+(\d{1,5})(?!\w)", re.I)
# A bare host:port needs a dot, an integer/hex address, brackets or "localhost"; otherwise "Note:5" would match.
HOST_PORT = re.compile(r"(?<![\w./-])(\[[0-9a-f:.]+\]|localhost|0x[0-9a-f]+|\d{8,}|[\w-]+(?:\.[\w-]+)+\.?):(\d{1,5})(?!\w)", re.I)
HOSTNAME = re.compile(r"(?=.{1,253}$)[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_][a-z0-9_-]{0,62})*", re.I | re.A)
PTRACE = re.compile(r"\b(pwn|rev\b|revers|binary)", re.I)

METADATA = {ip_address("169.254.169.254"), ip_address("168.63.129.16"), ip_address("100.100.100.200"),
            ip_address("fd00:ec2::254")}
V4_IN_V6 = (IPv6Network("64:ff9b::/96"), IPv6Network("::/96"))


_disk = Lock()


def write_reserved(out, data: bytes) -> None:
    """Write to an open file unless that would use the disk reserve. One writer at a time, in every thread, so that
    two of them cannot count on the same free space."""
    # ponytail: not shared between processes; each other run can overshoot the 5 GiB reserve by one chunk of 1 MiB.
    with _disk:
        if shutil.disk_usage(out.fileno()).free - len(data) < MIN_FREE:
            raise OSError(errno.ENOSPC, "the disk is almost full")
        out.write(data)
        out.flush()


class BoxError(RuntimeError):
    pass


@dataclass(frozen=True)
class PinnedService(Service):
    ip: str = ""                   # the checked address; the forwarder never resolves the name again


# --- scope -----------------------------------------------------------------------------------------------------

def _effective(ip: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
    """The IPv4 address behind an IPv6 spelling of it, otherwise the address itself."""
    if ip.version == 4:
        return ip
    if ip.ipv4_mapped or ip.sixtofour:
        return ip.ipv4_mapped or ip.sixtofour
    if ip.teredo:
        return ip.teredo[1]
    if int(ip) > 1 and any(ip in net for net in V4_IN_V6):
        return IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def _literal(host: str) -> IPv4Address | IPv6Address | None:
    try:
        return _effective(ip_address(host))
    except ValueError:
        pass
    try:
        return IPv4Address(socket.inet_aton(host))        # decimal, hex, octal and short forms
    except OSError:
        return None


def _addresses(host: str) -> set[IPv4Address | IPv6Address]:
    if ip := _literal(host):
        return {ip}
    return {_effective(ip_address(i[4][0])) for i in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}


def _is_this_machine(ip: IPv4Address | IPv6Address) -> bool:
    if ip.is_loopback or ip.is_unspecified:
        return True
    try:
        with socket.socket(socket.AF_INET if ip.version == 4 else socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind((str(ip), 0))                          # only succeeds for an address of this machine
        return True
    except OSError:
        return False


def _refusal(ip: IPv4Address | IPv6Address, local_lab: bool) -> str:
    if ip in METADATA or ip.is_link_local:
        return "link-local or metadata address"
    if ip.is_multicast or ip.is_unspecified or (ip.version == 4 and ip.is_reserved):
        return "not a host address"
    if not ip.is_global and not local_lab:                # also false for 100.64.0.0/10
        return "loopback, private or tailnet address"
    if not local_lab and _is_this_machine(ip):
        return "address of this machine"
    return ""


def public_address(host: str, local_lab: bool = False) -> str:
    """One checked address for a request made by the host itself. Raises ValueError or OSError. Blocks on DNS."""
    ips = _addresses(host)
    for ip in ips:
        if why := _refusal(ip, local_lab):
            raise ValueError(why)
    return str(min(ips, key=lambda ip: (ip.version, int(ip))))


def _norm(host: str) -> str:
    return host.strip("[]").rstrip(".").lower()


def _candidates(text: str) -> list[tuple[str, int | None]]:
    text = html.unescape(text)
    found = [(m[2], int(m[3]) if m[3] else SCHEME_PORTS.get(m[1].lower())) for m in URL.finditer(text)]
    text = re.sub(r"<[^<>]*>", " ", URL_REST.sub(" ", text))
    for m in NC.finditer(text):
        if not re.search(r"\s-(?!-)\w*u", m[1]):          # UDP is not forwarded
            found.append((m[2].strip("`'\"*"), int(m[3])))
    return found + [(m[1], int(m[2])) for m in HOST_PORT.finditer(text)]


def parse_services(chal: Chal, *, platform_url: str, also: str = "",
                   local_lab: bool = False) -> tuple[list[Service], list[str]]:
    """Services named by the platform's own text, as (allowed, "host:port: reason" rejections). Blocks on DNS.

    `also` is a second URL of the platform, for one that redirects to another host."""
    platforms = {_norm(urlsplit(u).hostname or "") for u in (platform_url, also or platform_url)}
    if "" in platforms:
        raise ValueError(f"platform URL has no host: {platform_url!r}")
    platform_ips = None
    allowed: list[Service] = []
    rejected: list[str] = []
    checked: dict[str, tuple[str, str]] = {}              # host -> (pinned ip, refusal)

    def check(host: str) -> tuple[str, str]:
        nonlocal platform_ips
        if host in platforms:
            return "", "is the CTF platform"
        if not HOSTNAME.fullmatch(host) and ":" not in host:
            return "", "unsupported host name"
        try:
            if platform_ips is None:
                platform_ips = set().union(*map(_addresses, platforms))
        except (OSError, UnicodeError):
            return "", "platform address unknown, cannot rule it out"
        try:
            ips = _addresses(host)
        except (OSError, ValueError):
            return "", "does not resolve"
        if ips & platform_ips or (any(map(_is_this_machine, platform_ips)) and any(map(_is_this_machine, ips))):
            return "", "is the CTF platform"
        for ip in ips:
            if why := _refusal(ip, local_lab):
                return "", why
        v4 = sorted(ip for ip in ips if ip.version == 4)
        return (str(v4[0]), "") if v4 else ("", "no IPv4 address")

    for raw, port in dict.fromkeys(_candidates(chal.connection_info) + _candidates(chal.description)):
        host = _norm(raw)
        if port is None or not 1 <= port <= 65535:
            rejected.append(f"{host}: no usable port")
            continue
        if any((_norm(s.host), s.port) == (host, port) for s in allowed):
            continue
        if len(allowed) >= MAX_SERVICES:
            rejected.append(f"{host}:{port}: more than {MAX_SERVICES} services")
            continue
        if host not in checked:
            checked[host] = check(host)
        ip, why = checked[host]
        if why:
            rejected.append(f"{host}:{port}: {why}")
            continue
        # An address cannot be a DNS name, and /etc/hosts would win over an alias called localhost.
        literal = host == "localhost" or _literal(host) is not None
        alias = "svc-" + re.sub(r"[^a-z0-9]+", "-", host).strip("-") if literal else host
        if any(s.alias == alias and s.ip != ip for s in allowed):       # one forwarder serves all ports of a name
            rejected.append(f"{host}:{port}: its name is taken by another address")
            continue
        allowed.append(PinnedService(raw.strip("[]"), port, alias, ip))
    return allowed, list(dict.fromkeys(rejected))


# --- container -------------------------------------------------------------------------------------------------

# Runs in the forwarder: argv = pinned ip, ports. Bytes pass through untouched, so TLS and SNI are end to end.
FORWARDER = """
import asyncio, sys
ip = sys.argv[1]
async def pump(r, w):
    while data := await r.read(65536):
        w.write(data)
        await w.drain()
    w.write_eof()
async def serve(r, w, port):
    up = None
    try:
        ur, up = await asyncio.wait_for(asyncio.open_connection(ip, port), 15)
        await asyncio.gather(pump(r, up), pump(ur, w))
    except OSError:
        pass
    finally:
        for x in (w, up):
            if x:
                x.close()
async def main():
    servers = [await asyncio.start_server(lambda r, w, p=p: serve(r, w, p), "0.0.0.0", p) for p in map(int, sys.argv[2:])]
    open("/tmp/ready", "w").close()
    await asyncio.Event().wait()
asyncio.run(main())
"""

# Runs in the solver container for each command: argv = timeout, output cap, command. The limits hold even if the
# host side dies. Status goes to stderr, output to stdout. Background children do not delay the return.
RUNNER = """
import os, select, signal, subprocess, sys, time
limit, cap = float(sys.argv[1]), int(sys.argv[2])
end = time.monotonic() + limit
p = subprocess.Popen(["bash", "-c", sys.argv[3]], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT, start_new_session=True)
fd, out, size, late, cut = p.stdout.fileno(), sys.stdout.buffer, 0, False, False
while not cut:
    left = end - time.monotonic()
    if left <= 0:
        break
    done = p.poll() is not None
    if select.select([fd], [], [], 0 if done else min(left, 0.05))[0]:
        data = os.read(fd, 65536)
        if not data:
            break
        cut = size + len(data) > cap
        out.write(data[:cap - size])
        size += len(data)
    elif done:
        break
p.stdout.close()
try:
    p.wait(max(0, end - time.monotonic()))
except subprocess.TimeoutExpired:
    late = True
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
out.flush()
code = 124 if late else p.returncode if p.returncode >= 0 else 128 - p.returncode
print("CTFSOLVE", code, int(late), int(cut), file=sys.stderr)
"""


def _env() -> dict[str, str]:
    """The caller's environment, falling back to the system daemon when DOCKER_HOST is unset or a dead socket."""
    host = os.environ.get("DOCKER_HOST", "")
    if host and not host.startswith("unix://"):
        return dict(os.environ)
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(host.removeprefix("unix://"))
        return dict(os.environ)
    except OSError:
        return {**os.environ, "DOCKER_HOST": f"unix://{LOCAL_DOCKER}"}


async def _docker(*args: str, check: bool = True, timeout: float = 120) -> str:
    proc = await asyncio.create_subprocess_exec("docker", *args, stdin=asyncio.subprocess.DEVNULL, env=_env(),
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        raise BoxError(f"docker {args[0]} timed out") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if check and proc.returncode:
        raise BoxError(f"docker {args[0]} failed: {err.decode(errors='replace').strip()[:400]}")
    return out.decode(errors="replace")


async def _read(stream: asyncio.StreamReader, cap: int) -> bytes:
    """Keep at most cap bytes and discard the rest: the runner's own cap could be bypassed through /proc."""
    buf = bytearray()
    while data := await stream.read(65536):
        buf += data[:cap - len(buf)]
    return bytes(buf)


async def _remove(*labels: str) -> None:
    flt = [x for label in labels for x in ("--filter", f"label={label}")]
    for _ in range(5):
        ctrs = (await _docker("ps", "-aq", *flt)).split()
        if ctrs:
            await _docker("rm", "-f", "-v", *ctrs, check=False)
        nets = (await _docker("network", "ls", "-q", *flt)).split()
        if nets:
            await _docker("network", "rm", *nets, check=False)
        if not ctrs and not nets:
            return
        await asyncio.sleep(0.1)                          # look again: another removal may be in progress
    raise BoxError(f"could not remove containers or networks labelled {labels}")


def _run_label(run_id: str) -> str:
    if not re.fullmatch(r"[\w.-]+", run_id):              # an empty id would widen the removal filter
        raise ValueError(f"bad run id {run_id!r}")
    return f"{RUN_LABEL}={run_id}"


async def cleanup(run_id: str) -> None:
    """Remove every container and network of one run, and nothing else."""
    await _remove(_run_label(run_id))


class DockerBox:
    """types.Box. One box per challenge and run: start() first removes what a crashed predecessor left behind."""

    def __init__(self, chal_id: str, work: Path, services: list[Service], category: str = "misc", *, run_id: str,
                 image: str = IMAGE, memory: str = "2g", cpus: str = "2", pids: int = 512,
                 max_output: int = 2_000_000, min_free: int = MIN_FREE):
        if any(not getattr(s, "ip", "") for s in services):
            raise ValueError("services must come from parse_services: the checked address is missing")
        self.work = Path(work).resolve()
        self.services = list(services)
        self.image, self.memory, self.cpus, self.pids, self.max_output = image, memory, cpus, pids, max_output
        self.ptrace = bool(PTRACE.search(category))
        self.min_free = min_free
        self._guard: asyncio.Task | None = None
        self._disk_stops = 0
        self._up = asyncio.Event()                        # cleared while the disk guard restarts the container
        self._up.set()
        self.labels = [_run_label(run_id), f"{CHAL_LABEL}={chal_id}"]
        self.name = f"ctfplay-{os.urandom(6).hex()}"

    async def start(self) -> None:
        await self.stop()
        task = asyncio.ensure_future(self._start())
        try:
            await asyncio.shield(task)
        except BaseException:
            await asyncio.wait([task])                    # on cancellation: let docker finish, then remove it all
            await self.stop()
            raise
        self._guard = asyncio.create_task(self._watch_disk())

    async def _watch_disk(self) -> None:
        """/work is a host directory. When the disk runs low and still fills up, end every process in the container.

        ponytail: free space of the whole disk, so another writer can stop this box; per-box quotas need XFS or root."""
        low = None
        while True:
            free = shutil.disk_usage(self.work).free
            if free >= self.min_free:
                low = None
            elif low is None:
                low = free
            elif free < low - 10_000_000:             # shrinking use stays possible: the solver can delete files
                self._disk_stops += 1
                self._up.clear()
                await _docker("kill", self.name, check=False)
                await _docker("start", self.name, check=False)
                self._up.set()
                low = shutil.disk_usage(self.work).free
            await asyncio.sleep(0.5)

    async def _start(self) -> None:
        if os.getuid() == 0:
            raise BoxError("refusing to run solver containers as root; start ctfsolve as a normal user")
        self.work.mkdir(parents=True, exist_ok=True)
        network = "none"
        if self.services:
            network = f"{self.name}-in"
            await self._network(network, "--driver", "macvlan", "--internal")
            gateway = await self._network(f"{self.name}-out", "--driver", "bridge",
                                          "-o", "com.docker.network.bridge.enable_icc=false")
            hosts: dict[str, list[PinnedService]] = {}
            for s in self.services:
                hosts.setdefault(s.alias, []).append(s)
            for i, (alias, group) in enumerate(hosts.items()):
                await self._forwarder(f"{self.name}-fwd{i}", alias, group, gateway)
        mount = f"src={self.work}".replace('"', '""')     # the option is CSV and challenge names may hold commas
        await _docker("run", "-d", "--name", self.name, "--network", network, *self._hardening(),
                      # Never forward unknown names to the host's resolvers, on any Docker version.
                      "--dns", "127.0.0.1", "--dns-search", ".",
                      *(["--cap-add", "SYS_PTRACE"] if self.ptrace else []),
                      "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777",
                      "--memory", self.memory, "--memory-swap", self.memory,
                      "--cpus", self.cpus, "--pids-limit", str(self.pids), "--ulimit", f"fsize={FILE_LIMIT}",
                      "--user", f"{os.getuid()}:{os.getgid()}",
                      "--mount", f'type=bind,"{mount}",dst=/work', "-w", "/work",
                      # bash as PID 1 reaps orphans and, unlike a child of an init, survives a stray `kill -9 -1`.
                      self.image, "bash", "-c", "while :; do sleep 86400; done")

    def _hardening(self) -> list[str]:
        return [*(x for label in self.labels for x in ("--label", label)),
                "--pull", "never", "--log-driver", "none", "--read-only",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]

    async def _network(self, name: str, *options: str) -> str:
        """Create a /27 and return its gateway address. Docker's own pools hold only about 30 networks."""
        base, count = SUBNETS
        for attempt in range(20):
            net = IPv4Network((base + 32 * random.randrange(count), 27))
            try:
                await _docker("network", "create", *options, "--subnet", str(net), "--gateway", str(net[1]),
                              *(x for label in self.labels for x in ("--label", label)), name)
                return str(net[1])
            except BoxError as e:
                if "overlap" not in str(e):
                    raise
        raise BoxError("no free subnet for a challenge network")

    async def _forwarder(self, name: str, alias: str, group: list[PinnedService], gateway: str) -> None:
        ip = group[0].ip
        if ip_address(ip).is_loopback:                    # local lab: this machine, as seen from the outside network
            ip = gateway
        await _docker("create", "--name", name, "--network", f"{self.name}-out", *self._hardening(), "--init",
                      "--sysctl", "net.ipv4.ip_forward=0", "--user", "65534:65534",
                      "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=1m,mode=1777",
                      "--memory", "64m", "--memory-swap", "64m", "--cpus", "0.5", "--pids-limit", "32",
                      self.image, "python3", "-I", "-c", FORWARDER, ip, *(str(s.port) for s in group))
        await _docker("network", "connect", "--alias", alias, f"{self.name}-in", name)
        await _docker("start", name)
        await _docker("exec", name, "timeout", "20", "sh", "-c", "until [ -e /tmp/ready ]; do sleep 0.05; done")

    async def limit(self, cpus: float) -> None:
        if abs(cpus - float(self.cpus)) > 0.2 * float(self.cpus):
            self.cpus = str(cpus)
            await _docker("update", "--cpus", self.cpus, self.name, check=False)

    async def exec(self, cmd: str, timeout: int = 60) -> ExecResult:
        raw = cmd.encode("utf-8", "replace")
        if b"\0" in raw or len(raw) > 100_000:            # the kernel caps one argument at 128 KiB
            return ExecResult(126, b"command not run: it contains a NUL byte or exceeds 100000 bytes")
        await self._up.wait()
        stops = self._disk_stops
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", self.name, "python3", "-I", "-c", RUNNER, str(timeout), str(self.max_output), raw,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=_env())
        try:
            out, err, _ = await asyncio.wait_for(
                asyncio.gather(_read(proc.stdout, self.max_output), _read(proc.stderr, 10_000), proc.wait()),
                timeout + 20)
        except TimeoutError:
            return ExecResult(124, b"", timed_out=True)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if m := re.search(rb"CTFSOLVE (\d+) ([01]) ([01])\s*$", err):
            return ExecResult(int(m[1]), out, m[2] == b"1", m[3] == b"1")
        if self._disk_stops != stops:
            return ExecResult(137, out + b"\n[all processes killed: the disk is almost full; delete large files in /work]")
        # The command killed its runner (for example `kill -9 -1` or out of memory), or the container is gone.
        if (await _docker("inspect", "-f", "{{.State.Running}}", self.name, check=False)).strip() != "true":
            raise BoxError(f"container is not running: {err.decode(errors='replace').strip()[:300]}")
        return ExecResult(proc.returncode or 137, out, truncated=len(out) >= self.max_output)

    async def stop(self) -> None:
        """Removes by label, so it also works for a box started by a process that has since died."""
        if self._guard:
            self._guard.cancel()
            await asyncio.gather(self._guard, return_exceptions=True)
            self._guard = None
        await _remove(*self.labels)
