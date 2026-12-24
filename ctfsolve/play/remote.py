"""Run a challenge's triage and model stages on another machine of the tailnet.

The worker uses its own Docker and its own CLI login. The orchestrator keeps the only gate, database, evidence store
and budget: every command the worker records is streamed back with its full output, and a flag is only ever submitted
by the orchestrator's gate.

Wire format: signed HTTP/1.1 POSTs, answered with newline-delimited JSON. Each request is authenticated by an HMAC over
the worker's address, path, time, nonce and body hash. Each answer line is authenticated by an HMAC over the request's
nonce, the line number and the line, so a stream cannot be forged, reordered or replayed. Encryption is the tailnet's.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import sqlite3
import time
from contextlib import aclosing, suppress
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler
from importlib.metadata import version
from pathlib import Path
from socketserver import TCPServer
from threading import Lock, Thread
from types import SimpleNamespace
from typing import AsyncIterator, Callable
from urllib.parse import urlsplit

import httpx

from . import box as box_mod
from .backends import SESSIONS, Session, Usage
from .bus import Bus, Event
from .config import ConfigError, Limits, Machine, PlayConfig, Stage, _build, tailnet_address
from .db import DB, sha
from .engine import folder
from .gate import GateResult
from .mcp import ToolServer, _Server
from .prices import cost_usd
from .shape import clean, shape
from .triage import TriageResult, triage
from .types import Box, Chal, Service
from .worker import LATE_USAGE_WAIT, NOTE_CHARS, StageResult, StageRun, Tools, open_plain, stage_files

log = logging.getLogger(__name__)

PROTOCOL = "ctfsolve-worker-2"
KEY_ENV = "CTFSOLVE_WORKER_KEY"
MIN_KEY = 32
WINDOW = 120                    # seconds a request's clock may differ from the worker's
BEAT = 3                        # seconds between signs of life, in both directions
GRACE = 20                      # seconds without one before either side gives the other up
CLEANUP_WAIT = 90               # a cancelled job answers once its container is gone
MAX_JSON = 4 << 20
MAX_LINE = 16 << 20             # one command's full output (2 MB) in base64, plus the command
MAX_QUEUED = 64 << 20           # messages waiting for a slow orchestrator, outputs not counted: they stay on disk
MAX_FILE = 512 << 20
MAX_TOTAL = 1 << 30             # attachments of one challenge
MAX_FILES = 200
CHUNK = 1 << 16
OUTCOMES = ("solved", "failed", "refused", "limited", "error", "stopped", "needs_you", "held")
_KEY = re.compile(r"[0-9a-f]{32}")


class RemoteError(RuntimeError):
    """The other machine refused, failed or went away. The text is safe to show."""


def worker_key() -> str:
    """The pre-shared key. Only ever read from the environment."""
    return _checked(os.environ.get(KEY_ENV, ""))


def require_orchestrator_submit(cfg: PlayConfig) -> None:
    if cfg.options.submit != "orchestrator":
        raise ConfigError('options.submit = "worker" is not supported: only the orchestrator submits flags')


def _checked(key: str) -> str:
    if len(key) < MIN_KEY:
        raise ValueError(f"the worker key must have at least {MIN_KEY} characters; set it in ${KEY_ENV}")
    return key


def _mac(key: str, *parts: str | bytes) -> str:
    data = b"\n".join(p if isinstance(p, bytes) else p.encode() for p in (PROTOCOL, *parts))
    return hmac.new(key.encode(), data, hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode())


def _seal(key: str, nonce: str, seq: int, data: dict) -> bytes:
    payload = json.dumps(data).encode()
    return b'{"mac":"%s","data":%s}\n' % (_mac(key, "reply", nonce, str(seq), payload).encode(), payload)


def _unseal(key: str, nonce: str, seq: int, line: bytes) -> dict:
    mac, payload = line[8:72], line[81:-1]          # fixed offsets of _seal
    if not hmac.compare_digest(mac, _mac(key, "reply", nonce, str(seq), payload).encode()):
        raise RemoteError("the worker's answer failed authentication")
    return json.loads(payload)


def _safe_name(name) -> str:
    if not isinstance(name, str) or not name.isprintable() or "\\" in name or name in ("", ".", "..") \
            or name != Path(name).name or len(name.encode()) > 200:
        raise RemoteError("unsafe attachment name")
    return name


def _count(value, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("number out of range")
    return value


async def _image_present() -> bool:
    try:
        return bool((await box_mod._docker("image", "inspect", "-f", "{{.Id}}", box_mod.IMAGE, check=False)).strip())
    except (OSError, box_mod.BoxError):
        return False


# --- worker ----------------------------------------------------------------------------------------------------

class _Job:
    """One running triage or stage. `out` is drained by the HTTP thread that holds the orchestrator's connection."""

    def __init__(self, job_id: str, stage_no: int, place: _Place):
        self.id, self.stage_no, self.place = job_id, stage_no, place
        self.out: queue.SimpleQueue[tuple[int, dict] | None] = queue.SimpleQueue()     # (size, message)
        self.backlog: list[int] = []        # runs that the orchestrator has missed; sent first, one at a time
        self.queued = self.sent = 0         # bytes; each is written by one thread only
        self.beat = time.monotonic()
        self.ready = asyncio.Event()
        self.ready.set()
        self.replies: dict[int, asyncio.Future] = {}
        self.stop = ""                      # the orchestrator's global budget
        self.run: StageRun | None = None
        self.task: asyncio.Task | None = None
        self.over = False
        self.bus = Bus()
        self.bus.subscribe(self._forward)

    def send(self, kind: str, **data) -> None:
        size = len(json.dumps(data))
        if self.queued - self.sent + size > MAX_QUEUED:
            log.warning("the orchestrator does not keep up; stopping its job")
            return self.cancel()            # what it missed is in the database and comes with the next job
        self.queued += size
        self.out.put((size, {"type": kind, **data}))

    def cancel(self) -> None:
        if not self.over:                   # never interrupt the cleanup
            self.over = True
            self.task.cancel()

    def _forward(self, ev: Event) -> None:
        """Usage and commands are forwarded by the database, from what was really recorded."""
        if ev.kind == "log":
            self.send("log", text=ev.data["text"])
        elif ev.kind == "chal" and "action" in ev.data:
            self.send("action", text=ev.data["action"])

    async def submit(self, cid: str, flag: str, *, source: str) -> GateResult:
        """Stands in for Gate: ask the orchestrator and wait."""
        r = await self._ask("submit", flag=flag[:4000])
        self.place.db.set(cid, reason=r["reason"])
        return GateResult(r["status"], r["text"])

    async def admit(self) -> str:
        """The budget and the pause are the orchestrator's. It has read all usage sent so far when it answers."""
        return self.stop or (await self._ask("admit"))["text"]

    async def spent(self) -> str:
        """Asked before every tool reply: the next beat may be too late to stop the request that follows it."""
        return self.stop or (await self._ask("admit"))["reason"]

    async def _ask(self, kind: str, **data) -> dict:
        n = len(self.replies)
        self.replies[n] = asyncio.get_running_loop().create_future()
        self.send(kind, id=n, **data)
        return await self.replies[n]


class _RelayDB(DB):
    """The worker's record of one challenge. Every live job on it streams every command, so each orchestrator stream
    holds all evidence that existed before any flag it asks to submit."""

    def __init__(self, path: Path, jobs: set[_Job]):
        super().__init__(path)
        self.jobs, self.first = jobs, 1

    def next_run(self, cid: str) -> int:
        return max(super().next_run(cid), self.first)       # numbers stay equal to the orchestrator's

    def start_run(self, cid, n, stage, cmd, evidence) -> None:
        super().start_run(cid, n, stage, cmd, evidence)
        self._send(cid, n)

    def end_run(self, cid, n, exit_code, seen=None) -> None:
        super().end_run(cid, n, exit_code, seen)
        self._send(cid, n)

    def _send(self, cid: str, n: int) -> None:
        row = next(r for r in self.runs(cid) if r["n"] == n)
        for job in self.jobs:
            job.send(**self.message(row))

    @staticmethod
    def message(r) -> dict:
        about = {"n": r["n"], "stage": r["stage"], "cmd": r["cmd"]}
        if r["seen"] is None:
            return {"kind": "start", **about}
        return {"kind": "run", **about, "seen": r["seen"], "exit_code": r["exit_code"], "evidence": r["evidence"]}   # read by _line

    def reserve(self, key, usd) -> None:
        """Each request that reports late is announced. The orchestrator ends its reservation itself, with the usage."""
        super().reserve(key, usd)
        for job in self.jobs:
            if usd > 0 and job.run and job.run.ref == key:
                job.send("owe")

    def add_usage(self, cid, stage, backend, model, **counts) -> None:
        super().add_usage(cid, stage, backend, model, **counts)
        tokens = {k: counts[k] for k in ("input", "cache_write", "cache_read", "output")}
        for job in self.jobs:
            if job.stage_no == stage:
                job.send("usage", model=model, **tokens)


class _Place:
    """What the worker keeps for one challenge until it is dropped."""

    def __init__(self, root: Path):
        self.work, self.evidence = root / "work", root / "evidence"
        self.evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.jobs: set[_Job] = set()
        self.db = _RelayDB(root / "state.sqlite", self.jobs)
        self.box: Box | None = None
        self.services: list[Service] = []       # what the box was built with
        self.lock = asyncio.Lock()


class _Http(_Server):
    def __init__(self, address: tuple[str, int], handler):
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, handler)

    def server_bind(self) -> None:          # HTTPServer would look its own name up in DNS
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class WorkerNode:
    """Serves one machine. `bind` is "ip:port"; make_box and make_session are the same callables Engine takes;
    parse_services is box.parse_services, with this machine's own local_lab choice bound if needed."""

    def __init__(self, bind: str, key: str, *, concurrency: int, make_box: Callable[[Chal, Path, list[Service]], Box],
                 make_session: Callable[[Stage, str, str], Session], parse_services: Callable, state_dir: Path):
        self.address, self._key = tailnet_address(bind), _checked(key)
        self.concurrency = concurrency
        self.make_box, self.make_session, self.parse_services = make_box, make_session, parse_services
        self.state_dir = Path(state_dir).resolve()
        self.places: dict[str, _Place] = {}
        self.jobs: dict[str, _Job] = {}
        self.tools = ToolServer()
        self._lock = Lock()
        self._http: _Http | None = None
        self._stopping = False

    async def serve(self) -> None:
        """Start listening and return."""
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._loop = asyncio.get_running_loop()
        self._started = time.time()
        # Accepted nonces outlive a restart: a sender's clock may be ahead of ours by up to WINDOW.
        self._nonces = sqlite3.connect(self.state_dir / "nonces.sqlite", check_same_thread=False)
        self._nonces.execute("PRAGMA synchronous=FULL")
        self._nonces.execute("CREATE TABLE IF NOT EXISTS nonce(id TEXT PRIMARY KEY, ts REAL) WITHOUT ROWID")
        self.tools.start()
        self._http = _Http(self.address, _handler(self))
        self.address = self.address[0], self._http.server_port
        self._target = f"{self.address[0]}|{self.address[1]}"
        Thread(target=self._http.serve_forever, args=(0.05,), daemon=True, name="worker").start()

    async def stop(self) -> None:
        self._stopping = True
        await self._cancel(list(self.jobs.values()))
        self.tools.stop()
        if self._http:
            await asyncio.to_thread(self._http.shutdown)
            self._http.server_close()
            self._http = None
            with self._lock:
                self._nonces.close()
        for place in self.places.values():
            place.db.close()
        self.places.clear()

    @staticmethod
    async def _cancel(jobs: list[_Job]) -> None:
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.wait({job.task for job in jobs})

    # requests: these two run in HTTP threads ---------------------------------------
    def admit(self, path: str, headers) -> str | None:
        """The nonce of an authentic, fresh request, else None."""
        ts, nonce, body, mac = (headers.get(f"X-Ctf-{k}", "") for k in ("Time", "Nonce", "Body", "Mac"))
        if not _KEY.fullmatch(nonce) or not _same(mac, _mac(self._key, "request", self._target, "POST", path, ts, nonce,
                                                            body)):
            return None
        now = time.time()
        # Nothing signed before the start is accepted either, in case the state directory was deleted.
        if abs(now - float(ts)) > WINDOW or float(ts) < self._started:
            return None
        with self._lock, self._nonces as db:    # on disk before the request has any effect
            db.execute("DELETE FROM nonce WHERE ts<?", (now - 2 * WINDOW,))
            new = db.execute("INSERT OR IGNORE INTO nonce VALUES(?,?)", (nonce, now)).rowcount
        return nonce if new else None

    def receive(self, path: str, stream, size: int, digest: str) -> None:
        """Store one attachment: /file/<challenge key>/<file tag>/<name in hex>."""
        m = re.fullmatch(r"/file/([0-9a-f]{32})/([0-9a-f]{32})/((?:[0-9a-f]{2})+)", path)
        if not m:
            raise RemoteError("bad attachment request")
        place = self.state_dir / m[1] / "files" / m[2]
        name = _safe_name(bytes.fromhex(m[3]).decode())
        place.mkdir(parents=True, exist_ok=True, mode=0o700)
        part = place.parent / f".part-{secrets.token_hex(8)}"
        got = hashlib.sha256()
        try:
            with open(part, "xb") as f:
                while size:
                    data = stream.read(min(size, CHUNK))
                    if not data:
                        raise RemoteError("attachment cut short")
                    size -= len(data)
                    got.update(data)
                    f.write(data)
            if not _same(digest, got.hexdigest()):
                raise RemoteError("attachment was altered on the way")
            os.replace(part, place / name)
        finally:
            part.unlink(missing_ok=True)

    # requests: from here on, in the event loop ---------------------------------------
    async def handle(self, path: str, msg: dict) -> dict:
        if path == "/health":
            return {"version": version("ctfsolve"), "concurrency": self.concurrency, "free": self._free(),
                    "image": await _image_present(), "backends": [b for b in SESSIONS if shutil.which(b)]}
        if path == "/files":
            return {"need": self._missing(msg["chal"])}
        if path == "/drop":
            await self._drop(msg["key"])
            return {}
        if path == "/ctl":
            return {"ok": await self._control(msg)}
        raise RemoteError("unknown request")

    def _free(self) -> int:
        return max(0, self.concurrency - len(self.jobs))

    def _root(self, chal: dict) -> Path:
        if not _KEY.fullmatch(chal["key"]):
            raise ValueError("bad challenge key")
        return self.state_dir / chal["key"]

    def _files(self, chal: dict) -> list[Path]:
        """Where the attachments are kept. stage_files recognizes them there, and copies only new ones to /work."""
        root = self._root(chal) / "files"
        if not all(_KEY.fullmatch(tag) for *_, tag in chal["files"]):
            raise ValueError("bad file tag")
        return [root / tag / _safe_name(name) for name, _, tag in chal["files"]]

    def _missing(self, chal: dict) -> list[int]:
        """Indexes of the attachments still to be sent."""
        sizes = [size if type(size) is int and size >= 0 else MAX_FILE + 1 for _, size, _ in chal["files"]]
        if len(sizes) > MAX_FILES or sum(sizes) > MAX_TOTAL or max(sizes, default=0) > MAX_FILE:
            raise RemoteError("attachments exceed the size limit")
        return [i for i, (p, size) in enumerate(zip(self._files(chal), sizes))
                if not p.is_file() or p.stat().st_size != size]

    async def _drop(self, key: str) -> None:
        root = self._root({"key": key})
        if place := self.places.get(key):
            while place.jobs:
                await self._cancel(list(place.jobs))
            if self.places.pop(key, None):
                place.db.close()
        if root.exists():
            trash = root.with_name(f"trash-{secrets.token_hex(8)}")
            root.rename(trash)
            await asyncio.to_thread(_remove, trash)

    async def _control(self, msg: dict) -> bool:
        job = self.jobs.get(msg["job"])
        if job is None:
            return False
        job.beat = time.monotonic()
        if "paused" in msg:
            job.ready.clear() if msg["paused"] else job.ready.set()
        if msg.get("stop"):
            job.stop = str(msg["stop"])
            if job.run:
                job.run.tools.end(job.stop)
        if reply := msg.get("reply"):
            future = job.replies.get(reply["id"])
            if future and not future.done():
                future.set_result({k: str(reply[k]) for k in ("status", "text", "reason")})
        if msg.get("solved"):
            job.run.tools.solved.set() if job.run else job.cancel()
        if msg.get("cancel"):
            await self._cancel([job])
        if "hint" in msg:
            return bool(job.run) and await job.run.hint(str(msg["hint"]))
        return True

    async def start_job(self, path: str, msg: dict) -> _Job:
        root, key = self._root(msg["chal"]), msg["chal"]["key"]
        stage_no = 0 if path == "/triage" else _count(msg["stage_no"], 1, 99)
        if not _KEY.fullmatch(msg["job"]) or msg["job"] in self.jobs:
            raise ValueError("bad job id")
        if place := self.places.get(key):       # the orchestrator lost its connection and starts over
            await self._cancel([j for j in place.jobs if j.stage_no == stage_no])
        # Nothing below waits, so two requests cannot both take the last slot.
        place = self.places.get(key)
        if self._stopping or not self._free() or place and len(place.jobs) >= 2:
            raise RemoteError("no free slot on this worker")
        if self._missing(msg["chal"]):
            raise RemoteError("attachments are missing")
        first, have = _count(msg["first_run"], 1, 1 << 40), set(msg["have"])
        if place is None:
            place = self.places[key] = _Place(root)
        job = _Job(msg["job"], stage_no, place)
        job.ready.clear() if msg.get("paused") else None
        place.db.first = max(place.db.first, first)
        job.backlog = [r["n"] for r in place.db.runs(key) if r["n"] not in have]    # an earlier connection failed
        place.jobs.add(job)
        self.jobs[job.id] = job
        job.task = asyncio.create_task(self._run(job, path, msg), name=f"job-{key}-{stage_no}")
        job.task.add_done_callback(lambda _: self._ended(job))
        return job

    async def missed(self, job: _Job, key: str, n: int) -> dict:
        m = job.place.db.message(next(r for r in job.place.db.runs(key) if r["n"] == n))
        return {"type": m.pop("kind"), **m}

    def _ended(self, job: _Job) -> None:
        self.jobs.pop(job.id, None)
        job.place.jobs.discard(job)
        job.out.put(None)

    async def _run(self, job: _Job, path: str, msg: dict) -> None:
        watch = asyncio.create_task(self._watch(job))
        end = None
        try:
            end = {"type": "result", **await (self._triage if path == "/triage" else self._stage)(job, msg)}
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("job failed: %s", type(e).__name__)
            end = {"type": "error", "text": f"{type(e).__name__}: {e}"[:300]}
        job.over = True
        watch.cancel()
        for future in job.replies.values():
            future.cancel()
        try:
            await self._release(job)
        except Exception as e:
            log.warning("stopping a container failed: %s", type(e).__name__)
        if end:
            job.out.put((0, end))

    async def _watch(self, job: _Job) -> None:
        while time.monotonic() - job.beat < GRACE:
            await asyncio.sleep(min(BEAT, GRACE / 4))
        log.warning("orchestrator went away; stopping its job")
        job.cancel()

    async def _release(self, job: _Job) -> None:
        # ponytail: the container restarts for each stage (about a second); keep idle ones if that ever matters.
        async with job.place.lock:
            job.place.jobs.discard(job)
            if job.place.box and not job.place.jobs:
                box, job.place.box = job.place.box, None
                await box.stop()

    async def _open(self, job: _Job, msg: dict) -> tuple[Chal, Box]:
        c, place = msg["chal"], job.place
        # The key is also the id here: it is unique per run, so labels of two orchestrators cannot collide.
        chal = Chal(c["key"], str(c["name"]), str(c["category"]), description=str(c["description"]),
                    connection_info=str(c["connection_info"]), missing_files=[str(f) for f in c["missing_files"]],
                    files=self._files(c))
        services = await self._services(chal, msg)
        place.db.put_chal(chal)
        async with place.lock:
            if place.box is None:
                await asyncio.to_thread(stage_files, chal, place.work)
                box = place.box = self.make_box(chal, place.work, services)
                try:
                    await box.start()
                except BaseException:
                    place.box = None
                    await box.stop()
                    raise
                place.services = services
            elif place.services != services:
                raise RemoteError("the running container was approved for other services")
            return chal, place.box

    async def _services(self, chal: Chal, msg: dict) -> list[Service]:
        """This machine's own reading of the challenge text decides; the request can only pick from it."""
        hosts = msg["platform_hosts"]
        if not hosts or not all(re.fullmatch(r"[\w.:-]+", h) for h in hosts):
            raise ValueError("bad platform host")
        urls = [f"http://[{h}]" if ":" in h else f"http://{h}" for h in hosts]
        allowed, rejected = await asyncio.to_thread(self.parse_services, chal, platform_url=urls[0], also=urls[-1])
        known = {(s.host, s.port): s for s in allowed}
        for host, port in msg["services"]:
            if (host, port) not in known:
                why = next((r for r in rejected if r.startswith(f"{host}:{port}:".lower())),
                           "not named by the challenge")
                raise RemoteError(f"service {host}:{port} refused by the worker: {why}"[:300])
        return [known[host, port] for host, port in msg["services"]]

    async def _triage(self, job: _Job, msg: dict) -> dict:
        if len(msg["pattern"]) > 5000:
            raise ValueError("pattern too long")
        chal, box = await self._open(job, msg)
        res = await triage(chal, box, job.place.db, evidence_dir=job.place.evidence,
                           pattern=re.compile(msg["pattern"]), bus=job.bus)
        return {"brief": res.brief, "candidates": res.candidates}

    async def _stage(self, job: _Job, msg: dict) -> dict:
        stage = _build(Stage, msg["stage"], "stage")
        cfg = PlayConfig(stages=[stage], limits=_build(Limits, msg["limits"], "limits"),
                         prices={m: [float(x) for x in p] for m, p in msg["prices"].items()}).validate()
        turns, usd = msg["used"]

        def make_session(*args) -> Session:
            job.send("session")
            return self.make_session(*args)
        chal, box = await self._open(job, msg)
        db = job.place.db
        tools = Tools(chal, box, db, job, job.bus, cfg, job.place.evidence, job.stage_no, "", job.ready)
        job.run = StageRun(chal, stage, job.stage_no, tools, self.tools, db, job.bus, make_session,
                           lambda tokens, usd: job.stop, (int(turns), float(usd)), job.admit, job.spent)
        if job.stop:
            tools.end(job.stop)
        return asdict(await job.run.run(str(msg["message"])))


def _remove(root: Path) -> None:
    """Delete a dropped challenge. Its container ran as this user and may have left read-only directories."""
    for path, dirs, _ in os.walk(root):
        for d in dirs:
            if not os.path.islink(os.path.join(path, d)):
                os.chmod(os.path.join(path, d), 0o700)
    shutil.rmtree(root)


def _handler(node: WorkerNode) -> type[BaseHTTPRequestHandler]:
    class Request(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = GRACE                     # per socket operation

        def log_message(self, *args) -> None:
            pass

        def _refuse(self, code: int) -> None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def _line(self, data: dict) -> None:
            if "evidence" in data:              # a file that is gone ends the connection: nothing false is reported
                output = Path(data["evidence"]).read_bytes()
                data = {k: v for k, v in data.items() if k != "evidence"} | {"output": base64.b64encode(output).decode()}
            line = memoryview(_seal(node._key, self.nonce, self.seq, data))
            self.seq += 1
            for i in range(0, len(line), CHUNK):        # so that the timeout is per chunk, not per line
                self.wfile.write(line[i:i + CHUNK])

        def do_POST(self) -> None:
            self.close_connection = True
            self.seq, self.nonce = 0, node.admit(self.path, self.headers)
            if self.nonce is None:
                return self._refuse(401)
            upload = self.path.startswith("/file/")
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > (MAX_FILE if upload else MAX_JSON):
                return self._refuse(413)
            digest, job, answer = self.headers["X-Ctf-Body"], None, {}
            try:
                if upload:
                    node.receive(self.path, self.rfile, int(length), digest)
                else:
                    body = self.rfile.read(int(length))
                    if not _same(digest, hashlib.sha256(body).hexdigest()):
                        return self._refuse(401)
                    msg = json.loads(body)
                    if self.path in ("/triage", "/stage"):
                        job = self._wait(node.start_job(self.path, msg))
                    else:
                        answer = self._wait(node.handle(self.path, msg))
            except RemoteError as e:
                answer = {"type": "error", "text": str(e)}
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                answer = {"type": "error", "text": f"bad request ({type(e).__name__})"}
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Connection", "close")
                self.end_headers()
                if job is None:
                    return self._line(answer)
                for n in job.backlog:
                    self._line(self._wait(node.missed(job, msg["chal"]["key"], n)))
                while True:
                    try:
                        item = job.out.get(timeout=BEAT)
                    except queue.Empty:
                        item = 0, {"type": "ping"}
                    if item is None:
                        return
                    self._line(item[1])
                    job.sent += item[0]
            finally:
                if job:                     # the connection broke: there is nobody left to report to
                    with suppress(RuntimeError):
                        node._loop.call_soon_threadsafe(job.cancel)

        @staticmethod
        def _wait(coro):
            return asyncio.run_coroutine_threadsafe(coro, node._loop).result()

    return Request


# --- orchestrator ----------------------------------------------------------------------------------------------

class RemoteMachine:
    """The orchestrator's view of one worker. `state` is the engine's state directory (evidence is stored there).
    `platform_url` is the event URL as entered, for a platform that redirects to another host."""

    def __init__(self, machine: Machine, key: str, *, db: DB, bus: Bus, gate, state: Path,
                 platform_url: str = ""):
        ip, port = machine.address()
        self.machine, self._key = machine, _checked(key)
        self.db, self.bus, self.gate, self.state = db, bus, gate, Path(state)
        self.platform_url = platform_url
        self._target = f"{ip}|{port}"
        self._base = f"http://[{ip}]:{port}" if ":" in ip else f"http://{ip}:{port}"
        # trust_env off: a proxy from the environment must never see this traffic.
        self._client = httpx.AsyncClient(trust_env=False, follow_redirects=False)

    @property
    def name(self) -> str:
        return self.machine.name or self.machine.url

    async def close(self) -> None:
        await self._client.aclose()

    # transport ------------------------------------------------------------------
    async def _lines(self, path: str, msg: dict | None = None, *, file: Path | None = None,
                     wait: float | None = None) -> AsyncIterator[dict]:
        """POST a message or a file and yield the authenticated answer lines."""
        if file is None:
            body = json.dumps(msg).encode()
            size, digest = len(body), hashlib.sha256(body).hexdigest()
        else:
            size, digest = await asyncio.to_thread(_measure, file)
            body = _chunks(file)
        ts, nonce = repr(time.time()), secrets.token_hex(16)
        headers = {"X-Ctf-Time": ts, "X-Ctf-Nonce": nonce, "X-Ctf-Body": digest, "Content-Length": str(size),
                   "X-Ctf-Mac": _mac(self._key, "request", self._target, "POST", path, ts, nonce, digest)}
        seq, buf = 0, bytearray()
        try:
            async with self._client.stream("POST", self._base + path, content=body, headers=headers,
                                           timeout=httpx.Timeout(GRACE, connect=5, read=wait or GRACE)) as r:
                if r.status_code != 200:
                    raise RemoteError(f"{self.name} refused the request ({r.status_code}): check {KEY_ENV} and the "
                                      "clocks on both machines" if r.status_code == 401 else
                                      f"{self.name} answered {r.status_code}")
                async for chunk in r.aiter_raw():
                    buf += chunk
                    while 0 <= (end := buf.find(b"\n")) <= MAX_LINE:
                        yield _unseal(self._key, nonce, seq, bytes(buf[:end]))
                        del buf[:end + 1]
                        seq += 1
                    if len(buf) > MAX_LINE:
                        raise RemoteError(f"{self.name} sent an oversized message")
        except httpx.HTTPError as e:
            raise RemoteError(f"connection to {self.name} failed ({type(e).__name__})") from None

    async def _call(self, path: str, msg: dict | None = None, **options) -> dict:
        async with aclosing(self._lines(path, msg, **options)) as lines:
            async for m in lines:
                if m.get("type") == "error":
                    raise RemoteError(f"{self.name}: {m['text']}")
                return m
        raise RemoteError(f"{self.name} gave no answer")

    # API --------------------------------------------------------------------------
    async def health(self) -> dict:
        """version, concurrency, free (slots), image (sandbox image present), backends (installed CLIs)."""
        return await self._call("/health", {})

    async def triage(self, chal: Chal, services: list[Service], *, pattern: re.Pattern) -> TriageResult:
        """Like triage.triage, on the worker. Raises RemoteError if the worker cannot do it."""
        m = await RemoteRun(self, chal, services).play("/triage", {"pattern": pattern.pattern})
        return TriageResult(str(m["brief"]), [str(c) for c in m["candidates"]])

    def make_stage_run(self, chal: Chal, stage: Stage, stage_no: int, services: list[Service], cfg: PlayConfig,
                       on_usage: Callable[[int, float], str], ready: asyncio.Event | None = None,
                       used: tuple[int, float] = (0, 0.0), admit: Callable[[], str] = lambda: "") -> RemoteRun:
        require_orchestrator_submit(cfg)
        return RemoteRun(self, chal, services, stage, stage_no, cfg, on_usage, ready, used, admit)

    async def drop(self, cid: str) -> None:
        """Delete everything the worker keeps for a challenge; stops it first if it is still running."""
        await self._call("/drop", {"key": self._place(cid)}, wait=CLEANUP_WAIT)

    def _place(self, cid: str) -> str:
        return sha(f"{self.db.get('run_id', '')}\n{cid}")[:32]

    async def _describe(self, chal: Chal, services: list[Service]) -> dict:
        """What a worker gets to know; attachments it lacks are sent on the way."""
        key, base = self._place(chal.id), self.gate.platform.base_url
        about = {"key": key, "name": chal.name, "category": chal.category, "description": chal.description,
                 "connection_info": chal.connection_info, "missing_files": chal.missing_files}
        try:
            about["files"] = [_identity(p) for p in chal.files]
            for i in (await self._call("/files", {"chal": about}))["need"]:
                name = chal.files[i].name.encode().hex()
                await self._call(f"/file/{key}/{about['files'][i][2]}/{name}", file=chal.files[i], wait=CLEANUP_WAIT)
        except OSError as e:
            raise RemoteError(f"cannot read an attachment: {type(e).__name__}") from None
        return {"chal": about, "services": [[s.host, s.port] for s in services],
                # Host names only: the URL could hold credentials.
                "platform_hosts": sorted({urlsplit(u).hostname or "" for u in (base, self.platform_url or base)}),
                "first_run": self.db.next_run(chal.id), "have": [r["n"] for r in self.db.runs(chal.id) if r["seen"] is not None]}


class RemoteRun:
    """One triage (no stage) or model stage on a worker. For the engine it has the surface of worker.StageRun."""

    def __init__(self, machine: RemoteMachine, chal: Chal, services: list[Service], stage: Stage | None = None,
                 stage_no: int = 0, cfg: PlayConfig | None = None,
                 on_usage: Callable[[int, float], str] = lambda tokens, usd: "", ready: asyncio.Event | None = None,
                 used: tuple[int, float] = (0, 0.0), admit: Callable[[], str] = lambda: ""):
        self.admit = admit
        self.m, self.chal, self.services, self.stage, self.stage_no = machine, chal, services, stage, stage_no
        self.cfg, self.on_usage, self.ready = cfg or PlayConfig(), on_usage, ready
        self.source = f"{stage.backend}:{stage.model}" if stage else "triage"
        self.tools = SimpleNamespace(solved=asyncio.Event())
        self.used, self.cost = used, used[1]
        self.late = bool(stage) and getattr(SESSIONS[stage.backend], "late_usage", False)
        self.unreported = False                 # as in StageRun: tokens were spent that we have not been told
        self.submits: set[asyncio.Task] = set()
        self.asks: set[asyncio.Task] = set()
        self.known: set[int] = set()            # commands whose output this stream has delivered so far
        self.job = secrets.token_hex(16)
        self.ref = f"{chal.id}/{stage_no}/{self.job}"
        self.over = False
        self._stop = ""
        self._poke = asyncio.Event()

    async def run(self, first_message: str) -> StageResult:
        if self.tools.solved.is_set():
            return StageResult("solved")
        lim = self.cfg.limits
        talk = asyncio.create_task(self.play("/stage", {
            "stage": asdict(self.stage), "stage_no": self.stage_no, "message": first_message,
            "used": self.used, "prices": self.cfg.prices,
            "limits": {k: getattr(lim, k) for k in ("output_chars", "run_timeout", "max_run_timeout")}}))
        solved = asyncio.create_task(self.tools.solved.wait())
        try:
            await asyncio.wait({talk, solved}, return_when=asyncio.FIRST_COMPLETED)
            if self.tools.solved.is_set():
                if not talk.done():             # let it end by itself, so that its last usage still arrives
                    with suppress(RemoteError):
                        await self._ctl(solved=True)
                    await asyncio.wait({talk}, timeout=GRACE + LATE_USAGE_WAIT * self.unreported)
                return StageResult("solved")
            try:
                m = talk.result()
                outcome, note, resets_at = m["outcome"], clean(m["note"]).strip()[:NOTE_CHARS], m["resets_at"]
                if outcome not in OUTCOMES or outcome == "solved" or type(resets_at) not in (int, float, type(None)):
                    raise RemoteError(f"{self.m.name} reported a result the gate did not confirm")
                return StageResult(outcome, note, clean(m["reason"])[:500], resets_at)
            except RemoteError as e:
                return StageResult("error", "", str(e))
        finally:
            talk.cancel()
            solved.cancel()
            await asyncio.gather(talk, solved, return_exceptions=True)
            self.m.db.settle(self.ref)

    def _owe(self, on: bool) -> None:           # as in StageRun
        self.unreported = on
        self.m.db.reserve(self.ref, max(0.0, self.stage.budget_usd - self.cost) if on else 0)

    async def hint(self, text: str) -> bool:
        if self.over:
            return False
        try:
            return await self._ctl(hint=text)
        except RemoteError:
            return False

    async def play(self, path: str, msg: dict) -> dict:
        """Start the job and replay its stream; returns the result message. Always leaves the worker stopped."""
        msg |= await self.m._describe(self.chal, self.services)
        self.known = set(msg["have"])
        if self.stage and (why := self.admit()):                # reached while the attachments were sent
            return {"outcome": "held", "note": "", "reason": why, "resets_at": None}
        msg |= {"job": self.job, "paused": self._paused()}
        beat = asyncio.create_task(self._beats())
        ended = False
        try:
            async with aclosing(self.m._lines(path, msg)) as lines:
                async for m in lines:
                    kind = m["type"]
                    if kind in ("result", "error"):
                        ended = self.over = True
                        if self.submits:        # asked for before the end, so settled before it
                            await asyncio.wait(self.submits, timeout=CLEANUP_WAIT)
                        if kind == "error":
                            raise RemoteError(f"{self.m.name}: {clean(m['text'])}")
                        return m
                    self._replay(kind, m)
            raise RemoteError(f"connection to {self.m.name} lost")
        except (KeyError, TypeError, ValueError) as e:
            raise RemoteError(f"{self.m.name} sent a malformed message ({type(e).__name__})") from None
        finally:
            self.over = True
            beat.cancel()
            for task in self.submits | self.asks:       # as for a local stage: nothing it asked for outlives it
                task.cancel()
            if not ended:
                with suppress(RemoteError):
                    await asyncio.shield(self._ctl(cancel=True))

    async def _ctl(self, **what) -> bool:
        # Short, except for the cleanup: a stalled heartbeat must leave time to send the next one.
        wait = CLEANUP_WAIT if "cancel" in what else GRACE / 4
        return (await self.m._call("/ctl", {"job": self.job, **what}, wait=wait))["ok"]

    def _paused(self) -> bool:
        return self.ready is not None and not self.ready.is_set()

    async def _beats(self) -> None:
        while True:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._poke.wait(), BEAT)
            self._poke.clear()
            if self.stage:                      # another challenge may have used up the budget
                self._stop = self._stop or self.on_usage(0, 0.0)
            with suppress(RemoteError):         # the worker stops by itself after GRACE without one
                await self._ctl(paused=self._paused(), stop=self._stop)

    # replay -----------------------------------------------------------------------
    def _replay(self, kind: str, m: dict) -> None:
        cid, bus = self.chal.id, self.m.bus
        if kind in ("start", "run"):
            self._record(m)
        elif kind == "usage":
            self._account(str(m["model"]), Usage(*(_count(m[k], 0, 1 << 40) for k in
                                                   ("input", "cache_write", "cache_read", "output"))))
        elif kind == "submit":
            # Judged by what the worker had when it asked. A racing stream may already have brought more.
            task = asyncio.create_task(self._submit(m["id"], str(m["flag"]), set(self.known)))
            self.submits.add(task)
            task.add_done_callback(self.submits.discard)
        elif kind == "admit":
            task = asyncio.create_task(self._admit(m["id"]))
            self.asks.add(task)
            task.add_done_callback(self.asks.discard)
        elif kind == "session":
            self._owe(self.late)
        elif kind == "owe":
            self._owe(True)
        elif kind == "log":
            bus.emit("log", cid, stage=self.stage_no, text=clean(m["text"])[:1000])
        elif kind == "action":
            bus.emit("chal", cid, action=clean(m["text"])[:80])

    def _record(self, m: dict) -> None:
        """Same record as worker.Tools._record, under the worker's number: the evidence rule depends on the order."""
        db, cid, n, cmd = self.m.db, self.chal.id, _count(m["n"], 1, 1 << 40), str(m["cmd"])
        known = next((r for r in db.runs(cid) if r["n"] == n), None)
        evidence = self.m.state / "evidence" / folder(cid)
        path, stage = evidence / f"{n}.txt", _count(m["stage"], 0, 99)
        if known is None:
            db.start_run(cid, n, stage, cmd, path)
        if m["type"] == "start":
            return
        self.known.add(n)
        if known and known["seen"] is not None:
            return                              # already here through a racing stage, or sent again
        output = base64.b64decode(m["output"], validate=True)
        evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(output)
        code = _count(m["exit_code"], -1 << 31, 1 << 31)
        db.end_run(cid, n, code, _count(m["seen"], n, 1 << 40))
        if stage:
            preview = shape(output, self.cfg.limits.output_chars, f"/work/out/{n}.txt")[:600]
            self.m.bus.emit("run", cid, stage=stage, cmd=clean(cmd), exit_code=code, chars=len(output), preview=preview)

    def _account(self, model: str, u: Usage) -> None:
        cid, cost, counts = self.chal.id, cost_usd(model, u, self.cfg.prices, self.stage.model), asdict(u)
        self.cost += cost
        with self.m.db.atomic():
            self._owe(self.late and u.total == 0)
            self.m.db.add_usage(cid, self.stage_no, self.stage.backend, model, turns=1, cost=cost, **counts)
        self.m.bus.emit("usage", cid, model=model, stage=self.stage_no, cost=cost, **counts)
        self.m.bus.emit("chal", cid, turns=sum(r["turns"] for r in self.m.db.usage(cid)))
        reason = self.on_usage(u.total, cost)
        if reason and not self._stop:
            self._stop = reason
            self._poke.set()

    async def _admit(self, n: int) -> None:
        while self._paused():
            await self.ready.wait()
        await self._reply(n, "", self.admit(), self.on_usage(0, 0.0))

    async def _submit(self, n: int, flag: str, known: set[int]) -> None:
        cid, reason = self.chal.id, ""
        try:
            res = await self.m.gate.submit(cid, flag, source=self.source, known=known)
            status, text = res.status, res.text
            if status in ("correct", "already_solved"):
                self.tools.solved.set()
            elif status in ("needs_you", "auth"):
                reason = self.m.db.state(cid)["reason"]
        except Exception as e:
            log.warning("gate failed: %s", type(e).__name__)
            status, text = "error", f"tool error: {type(e).__name__}"
        await self._reply(n, status, text, reason)

    async def _reply(self, n: int, status: str, text: str, reason: str = "") -> None:
        while not self.over:
            try:
                await self._ctl(reply={"id": n, "status": status, "text": text, "reason": reason})
                return
            except RemoteError:                 # the model is waiting for this answer
                await asyncio.sleep(BEAT)


def _identity(path: Path) -> list:
    try:
        fd = open_plain(path)
    except ValueError as e:
        raise RemoteError(f"attachment {clean(str(e))}") from None
    st = os.fstat(fd)
    os.close(fd)
    return [_safe_name(path.name), st.st_size, sha(f"{path}\n{st.st_size}\n{st.st_mtime_ns}")[:32]]


def _measure(path: Path) -> tuple[int, str]:
    with os.fdopen(open_plain(path), "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
        return f.tell(), digest


async def _chunks(path: Path) -> AsyncIterator[bytes]:
    with os.fdopen(open_plain(path), "rb") as f:
        while data := f.read(CHUNK):
            yield data
