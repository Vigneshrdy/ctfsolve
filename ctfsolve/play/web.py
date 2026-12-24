"""Phone dashboard for `ctfsolve play`: follow a run and send hint, retry, skip or pause.

It runs on the engine's asyncio loop, so the database and the controller are only touched from there. The bus subscriber
only appends to a bounded queue; one timer drains it. Every change gets a sequence number and a client is just "the last
number it saw", so a slow phone costs one unsent message at most.

Challenge text is untrusted and may hold flags: it leaves only through Scrub, as JSON, and the page uses textContent.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
import unicodedata
from collections import deque
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

from .bus import Event
from .config import ConfigError
from .control import Controller
from .flags import GENERIC, body_of, derive_pattern
from .shape import clean
from .types import Chal, Status

log = logging.getLogger(__name__)

TICK = 0.5                 # seconds between updates
SYNC = 5.0                 # seconds between re-reads of the database when no event asked for one
QUEUE, BATCH = 2000, 400   # events kept between two updates, events handled in one update
LOG_LINES, FEED_LINES = 150, 100
MAX_HEADERS, MAX_BODY, MAX_HINT = 16_384, 8_192, 1000
MAX_CONNECTIONS, MAX_STREAMS, MAX_SESSIONS, MAX_ACTIONS = 64, 8, 20, 8
READ_SECONDS, WRITE_SECONDS, ACTION_SECONDS, STOP_SECONDS = 10, 20, 20, 3
HEARTBEAT = 15
SESSION_SECONDS = 7 * 86_400
FREE_TRIES, MAX_LOCK, FORGET = 3, 300, 900     # wrong keys before waiting starts, longest wait, seconds until forgotten
MIN_PUBLIC_KEY = 24

LOCAL = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]
HIDDEN = "[hidden]"
# The lookbehind keeps long words linear. The closing brace is optional because previews are cut anywhere.
_WORD = re.compile(r"(?<!\w)\w++\{[^{}\s]++\}?")
# For text that belongs to no challenge, whose format is therefore unknown: spaces inside count too.
_ANY = re.compile(r"(?<!\w)\w++\{[^{}\n]{1,200}+(?:\}|\Z)")
_TAILNET_NAME = re.compile(r"(?:[a-z0-9-]+\.)+ts\.net(?::\d{1,5})?")
_REASONS = {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
            405: "Method Not Allowed", 413: "Content Too Large", 421: "Misdirected Request",
            429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable"}


class HTTPError(Exception):
    def __init__(self, code: int, text: str, **headers: str):
        super().__init__(text)
        self.code, self.text = code, text
        self.headers = {k.replace("_", "-"): v for k, v in headers.items()}


def parse_origin(text: str) -> str:
    """The https origin that a TLS proxy serves the dashboard at, as browsers write it."""
    with contextlib.suppress(ValueError):
        p = urlsplit(text)
        if p.scheme == "https" and p.hostname and p.username is None and p.path in ("", "/") \
                and not p.query and not p.fragment and p.port != 0:
            return f"https://{p.netloc.lower().removesuffix(':443')}"
    raise ConfigError("the public web address must look like https://ctf.example.org")


def public_id(cid: str) -> str:
    """The id that leaves this machine: a platform can put anything into its own ids."""
    return hashlib.sha256(cid.encode()).hexdigest()[:12]


def parse_bind(bind: str, public: bool) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]:
    host, _, port = bind.rpartition(":")
    try:
        ip = ipaddress.ip_address(host[1:-1] if host.startswith("[") and host.endswith("]") else host)
        if not re.fullmatch(r"[0-9]{1,5}", port) or int(port) > 65535:
            raise ValueError
    except ValueError:
        raise ConfigError("web address must be ip:port, for example 100.101.102.103:8080 or [::1]:8080") from None
    if not public and not any(ip in net for net in LOCAL):
        raise ConfigError(f"{ip} is neither a loopback nor a tailnet address; a public bind must be asked for")
    return ip, int(port)


# hiding flags ---------------------------------------------------------------------

@lru_cache(2048)
def _own_pattern(stored: str, text: str) -> re.Pattern | None:
    """The challenge's flag format, also matching a flag that was cut off at the end of the text."""
    pattern = stored or derive_pattern("", Chal("", "", description=text)).pattern
    if pattern == GENERIC.pattern:
        return None                     # _WORD covers it
    return re.compile(pattern[:-2] + r"(?:\}|\Z)" if pattern.endswith(r"\}") else pattern)


def hide(text: str, known: list[str]) -> str:
    """Replace known candidates, also when the end of the text or a cut mark falls inside one."""
    def uncut(part: str, flag: str) -> str:
        n = next((n for n in range(len(flag) - 1, 5, -1) if part.endswith(flag[:n])), 0)
        return part[:-n] + HIDDEN if n else part

    for flag in known:
        if flag[:4] in text:
            text = "…".join(uncut(p, flag) for p in text.replace(flag, HIDDEN).split("…"))
    return text


def _forms(flags) -> list[str]:
    """What to hide of these flags: each one and its body. Shorter strings would blank out ordinary text."""
    found = {s for f in flags for s, least in ((f, 4), (body_of(f), 6)) if len(s) >= least}
    return sorted(found, key=len, reverse=True)


class Scrub:
    """Removes known candidates of one challenge and everything that looks like a flag."""

    def __init__(self, db, chal: Chal | None):
        self.known, self.own = [], _ANY
        if chal:
            hints = [str(h.get("content") or "") for h in chal.hints]
            self.own = _own_pattern(db.state(chal.id)["flag_re"], "\n".join([chal.description, *hints]))
            self.known = _forms(row["flag"] for row in db.submissions(chal.id))

    def __call__(self, value: object, limit: int = 300) -> str:
        text = clean(str(value)[:limit * 4 + 4000])
        if not text.isprintable():          # bidi and zero-width characters
            text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c)[0] != "C")
        text = hide(text, self.known)
        if self.own:
            text = self.own.sub(HIDDEN, text)
        text = _WORD.sub(HIDDEN, text)      # before cutting, so that no half flag is left at the end
        return text if len(text) <= limit else text[:limit - 1] + "…"


# server ----------------------------------------------------------------------------

class WebDashboard:
    def __init__(self, ctl: Controller, bind: str, *, key: str, public: str = ""):
        """`public`: the https origin of the TLS proxy in front, if the dashboard is reachable from outside."""
        self.public = parse_origin(public) if public else ""
        self.ip, self.port = parse_bind(bind, bool(public))
        if not key:
            raise ConfigError("the web dashboard needs a key")
        if public and len(key) < MIN_PUBLIC_KEY:
            raise ConfigError(f"a public web dashboard needs a key of at least {MIN_PUBLIC_KEY} characters")
        self.ctl, self._key = ctl, key.encode()
        self._queue: deque[Event] = deque(maxlen=QUEUE)
        self._seq = 0
        self._head: tuple[int, dict] = (0, {})
        self._rows: dict[str, tuple[int, dict]] = {}
        self._cids: dict[str, str] = {}                     # public id -> challenge id
        self._live: dict[str, dict] = {}                    # action and model, which only events carry
        self._logs: dict[str, deque[dict]] = {}
        self._feed: deque[dict] = deque(maxlen=FEED_LINES)
        self._known: list[str] = []                         # candidates of all challenges, for the feed
        self._score: dict = {}
        self._download = ""
        self._dirty, self._synced = True, 0.0
        self._sessions: dict[str, float] = {}               # id -> expiry
        self._failures: dict[str, tuple[int, float]] = {}   # address -> wrong keys, locked until (monotonic)
        self._connections: set[asyncio.Task] = set()
        self._streams: set[asyncio.Event] = set()
        self._actions: set[asyncio.Task] = set()
        self._server: asyncio.Server | None = None
        self._timer: asyncio.Task | None = None
        self._unsubscribe = lambda: None

    async def start(self) -> str:
        """Returns the login URL, without the key: append #<key> only where nobody else can read it."""
        self._server = await asyncio.start_server(self._connection, str(self.ip), self.port, limit=MAX_HEADERS)
        self.port = self._server.sockets[0].getsockname()[1]
        self._unsubscribe = self.ctl.bus.subscribe(self._queue.append)
        self._timer = asyncio.create_task(self._tick(), name="web")
        return f"{self.public or 'http://' + self._authority()}/login"

    async def stop(self) -> None:
        """Call before the database is closed."""
        self._unsubscribe()
        if self._server:
            self._server.close()
        tasks = [t for t in (self._timer, *self._connections) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._actions:                       # none may run on while the engine closes
            _, late = await asyncio.wait(self._actions, timeout=STOP_SECONDS)
            for t in late:
                t.cancel()
            await asyncio.gather(*late, return_exceptions=True)
        self._server = self._timer = None
        self._sessions.clear()

    def _authority(self) -> str:
        return f"[{self.ip}]:{self.port}" if self.ip.version == 6 else f"{self.ip}:{self.port}"

    # events and database -> state ----------------------------------------------------

    async def _tick(self) -> None:
        told = self._seq                         # kept between rounds: a snapshot request also moves _seq
        while True:
            await asyncio.sleep(TICK)
            try:
                self._refresh(bool(self._streams))
            except Exception as e:
                log.error("web update failed: %s", type(e).__name__)
            if self._seq != told:
                told = self._seq
                for wake in self._streams:
                    wake.set()

    def _refresh(self, sync: bool = True) -> None:
        for _ in range(min(len(self._queue), BATCH)):
            ev = self._queue.popleft()
            try:
                self._apply(ev)
            except Exception as e:               # one malformed event must not stop the updates
                log.error("cannot show %s event: %s", ev.kind, type(e).__name__)
        if sync and (self._dirty or time.monotonic() - self._synced >= SYNC):
            self._sync()
            self._dirty, self._synced = False, time.monotonic()

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _apply(self, ev: Event) -> None:
        d, cid = ev.data, ev.chal_id
        chal = self.ctl.db.chal(cid) if cid else None
        scrub = Scrub(self.ctl.db, chal)
        who = scrub(chal.name if chal else cid or "", 120)

        def line(text: str, level: str = "") -> dict:
            return {"n": self._next(), "t": ev.ts, "x": text, "l": level}

        def write(text: str, level: str = "") -> None:
            self._logs.setdefault(cid, deque(maxlen=LOG_LINES)).append(line(text, level))

        if ev.kind != "log":
            self._dirty = True
        if ev.kind == "chal" and chal:
            live = self._live.setdefault(cid, {})
            for k in ("action", "model"):
                if d.get(k) is not None:
                    live[k] = scrub(d[k])
            if d.get("reason") or d.get("status") == Status.NEEDS_YOU.value:
                status = scrub(d.get("status", ""), 30)
                self._feed.append(line(f"{who}: {status.replace('_', ' ')}. {scrub(d.get('reason', ''))}",
                                       "warn" if status == Status.NEEDS_YOU.value else ""))
        elif ev.kind == "run" and chal:
            code = d.get("exit_code")
            live = self._live.setdefault(cid, {})
            live["action"] = "$ " + scrub(d.get("cmd", "")).replace("\n", " ")
            write(f"$ {scrub(d.get('cmd', ''), 600)}\nexit {scrub(code, 20)}, {scrub(d.get('chars', 0), 20)} chars\n"
                  f"{scrub(d.get('preview', ''), 600)}", "" if code == 0 else "warn")
        elif ev.kind == "log":
            text = scrub(d.get("text", ""), 1000).strip()
            if text and chal:
                write(text)
            elif text:
                self._feed.append(line(text[:300]))
        elif ev.kind == "submit":
            status = scrub(d.get("status", ""), 30)
            level = "good" if status in ("correct", "already_solved") else "bad" if status == "wrong" else "warn"
            self._feed.append(line(f"{who}: flag {status.replace('_', ' ')}", level))
        elif ev.kind == "solved" and chal:
            by = scrub(d.get("model") or d.get("by") or "", 60)
            self._live.setdefault(cid, {})["action"] = "flag accepted"
            self._feed.append(line(f"SOLVED {who}, {chal.points} points{', ' + by if by else ''}", "good"))
        elif ev.kind == "score":
            self._score = {k: None if d.get(k) is None else scrub(d[k], 20) for k in ("score", "rank")}
        elif ev.kind == "download":
            done, total = int(d.get("done") or 0), int(d.get("total") or 0)
            self._download = f"downloading {done}/{total}" if done < total else ""
        elif ev.kind == "notice":
            level = {"error": "bad", "warning": "warn", "warn": "warn"}.get(str(d.get("level")), "")
            self._feed.append(line(scrub(d.get("text", "")), level))

    # ponytail: reads every challenge on each change (about 30 ms for 200, only while somebody watches); track dirty ids
    # if events get much larger
    def _sync(self) -> None:
        db = self.ctl.db
        usage: dict[str, list] = {}
        for u in db.usage():
            sums = usage.setdefault(u["chal_id"], [0, 0.0, 0, ""])
            sums[0] += u["input"] + u["cache_write"] + u["cache_read"] + u["output"]
            sums[1] += u["cost"]
            sums[2] += u["turns"]
            sums[3] = u["model"]
        solved = 0
        chals, rows = db.chals(), {}
        self._cids = {public_id(c.id): c.id for c in chals}
        for c in chals:
            s, scrub, live = db.state(c.id), Scrub(db, c), self._live.get(c.id, {})
            tokens, cost, turns, model = usage.get(c.id, (0, 0.0, 0, ""))
            solved += s["status"] == Status.SOLVED.value
            rows[c.id] = {
                "id": public_id(c.id), "name": scrub(c.name, 120), "category": scrub(c.category, 30),
                "points": c.points, "status": s["status"], "stage": s["stage"],
                "model": scrub(live.get("model") or model, 60), "turns": turns, "tokens": tokens,
                "cost": round(cost, 4), "action": scrub(live.get("action", "")), "reason": scrub(s["reason"]),
                "note": scrub(s["note"], 4000)}
        self._known = _forms(db.flags())
        for cid, row in rows.items():            # a flag of one challenge can appear in the text of another
            row |= {k: hide(row[k], self._known) for k in ("name", "category", "model", "action", "reason", "note")}
            if cid not in self._rows or self._rows[cid][1] != row:
                self._rows[cid] = self._next(), row
        base = getattr(getattr(self.ctl, "platform", None), "base_url", "")     # not part of Controller
        head = {"event": urlsplit(base).hostname or "CTF", "score": self._score.get("score"),
                "rank": self._score.get("rank"), "solved": solved, "total": len(chals),
                "tokens": sum(u[0] for u in usage.values()), "cost": round(sum(u[1] for u in usage.values()), 4),
                "budget": self.ctl.cfg.limits.global_usd, "token_budget": self.ctl.cfg.limits.global_tokens,
                "paused": self.ctl.paused(), "download": self._download}
        if head != self._head[1]:
            self._head = self._next(), head

    def _message(self, since: int, pid: str) -> bytes:
        """What changed after `since`; everything for 0. Lines are scrubbed again: a candidate may be known only now."""
        if _forms(self.ctl.db.flags()) != self._known:      # proposed since the last update
            self._sync()
        out: dict = {"seq": self._seq}
        if self._head[0] > since:
            out["head"] = self._head[1]
        # the note is long, so only the open challenge carries it
        out["rows"] = [{k: v for k, v in row.items() if k != "note" or row["id"] == pid}
                       for n, row in self._rows.values() if n > since]
        out["feed"] = [{**f, "x": hide(f["x"], self._known)} for f in self._feed if f["n"] > since]
        chal = self.ctl.db.chal(self._cids[pid]) if pid in self._cids else None
        if chal:
            scrub = Scrub(self.ctl.db, chal)
            out["log"] = [{**e, "x": hide(scrub(e["x"], 1400), self._known)} for e in self._logs.get(chal.id, ())
                          if e["n"] > since]
        return _json(out)

    # HTTP ------------------------------------------------------------------------------

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._connections) >= MAX_CONNECTIONS:
            return writer.transport.abort()
        task = asyncio.current_task()
        self._connections.add(task)
        writer.transport.set_write_buffer_limits(0)        # drain() then means "all sent"
        try:
            with contextlib.suppress(AttributeError, OSError):      # Linux only; the deadlines below work everywhere
                writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 30_000)
            try:
                async with asyncio.timeout(READ_SECONDS):
                    method, target, headers, body = await self._read(reader)
                await self._route(method, target, headers, body, reader, writer)
            except HTTPError as e:
                await self._reply(writer, e.code, _json({"message": e.text}), **e.headers)
            async with asyncio.timeout(WRITE_SECONDS):
                writer.close()
                await writer.wait_closed()
        except (OSError, EOFError, TimeoutError):
            pass                                           # the client went away or is too slow
        except asyncio.CancelledError:
            pass                                           # stop(); ending quietly keeps asyncio from logging it
        except Exception as e:                             # the message could quote the request
            log.error("web request failed: %s", type(e).__name__)
        finally:
            writer.transport.abort()
            self._connections.discard(task)

    async def _read(self, reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes]:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError:
            raise HTTPError(413, "request too large") from None
        first, *lines = raw[:-4].decode("latin-1").split("\r\n")
        headers: dict[str, str] = {}
        for item in lines:
            name, colon, value = item.partition(":")
            name = name.lower()
            if not colon or not re.fullmatch(r"[a-z0-9_-]+", name) or name in headers:
                raise HTTPError(400, "bad header")
            headers[name] = value.strip(" \t")
        m = re.fullmatch(r"([A-Z]+) (/[!-~]*) HTTP/1\.[01]", first)
        length = headers.get("content-length", "0")
        if not m or not re.fullmatch(r"[0-9]{1,9}", length) or "transfer-encoding" in headers:
            raise HTTPError(400, "bad request")
        if int(length) > MAX_BODY:
            raise HTTPError(413, "request too large")
        return m[1], m[2], headers, await reader.readexactly(int(length))

    def _host_ok(self, host: str) -> bool:
        """Only names that DNS rebinding cannot point here."""
        host = host.lower()
        if self.public:
            return f"https://{host.removesuffix(':443')}" == self.public
        if self.port == 80 and not re.search(r":\d+\Z", host):
            host += ":80"                                  # browsers leave out the default port
        if host == self._authority() or _TAILNET_NAME.fullmatch(host):
            return True
        return self.ip.is_loopback and host == f"localhost:{self.port}"

    async def _route(self, method: str, target: str, headers: dict, body: bytes, reader, writer) -> None:
        if not self._host_ok(headers.get("host", "")):
            raise HTTPError(421, "unknown host name")
        path, _, query = target.partition("?")
        if path in ("/", "/login") and method == "GET":
            nonce = secrets.token_urlsafe(16)
            return await self._reply(
                writer, 200, PAGE.replace("NONCE", nonce).encode(), "text/html; charset=utf-8",
                Content_Security_Policy=f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                                        "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                                        "frame-ancestors 'none'")
        reads, writes = ("/api/state", "/events"), ("/login", "/api/hint", "/api/retry", "/api/skip", "/api/pause")
        if path not in reads + writes:
            raise HTTPError(404, "not found")
        if method != ("GET" if path in reads else "POST"):
            raise HTTPError(405, "method not allowed")
        if path != "/login" and not self._session(headers):
            raise HTTPError(401, "log in first")
        if path in reads:
            return await self._get(path, query, headers, reader, writer)

        origins = [self.public] if self.public else [f"{s}://{headers['host'].lower()}" for s in ("http", "https")]
        if headers.get("origin", "").lower() not in origins or headers.get("x-ctfsolve") != "1":
            raise HTTPError(403, "cross-site request refused")
        try:
            data = json.loads(body)
            json.dumps(data, ensure_ascii=False).encode()      # refuses lone surrogates, which SQLite cannot store
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise HTTPError(400, "bad request")
        if path == "/login":
            cookie = self._login(data.get("key"), writer.get_extra_info("peername")[0])
            return await self._reply(writer, 200, _json({"message": ""}), Set_Cookie=cookie)
        code, text = await self._act(path.rpartition("/")[2], data)
        await self._reply(writer, code, _json({"message": text}))

    async def _get(self, path: str, query: str, headers: dict, reader, writer) -> None:
        try:
            args = parse_qs(query, max_num_fields=4)
        except ValueError:
            raise HTTPError(400, "bad request") from None
        cid = args.get("chal", [""])[0]
        if path == "/api/state":
            self._refresh()
            return await self._reply(writer, 200, self._message(0, cid))
        if len(self._streams) >= MAX_STREAMS:
            raise HTTPError(503, "too many open dashboards")
        since = args.get("since", ["0"])[0]
        since = int(since) if re.fullmatch(r"[0-9]{1,15}", since) else 0
        wake = asyncio.Event()
        gone = asyncio.create_task(reader.read(1))         # ends when the client closes its side
        gone.add_done_callback(lambda _: wake.set())
        self._streams.add(wake)
        try:
            await self._send(writer, _headers(200, "text/event-stream", {}))
            while not gone.done() and self._session(headers):
                wake.clear()
                if self._seq > since:
                    data, since = self._message(since, cid), self._seq
                    await self._send(writer, b"data: " + data + b"\n\n")
                else:
                    await self._send(writer, b":\n\n")
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(HEARTBEAT):
                        await wake.wait()
        finally:
            self._streams.discard(wake)
            gone.cancel()
            await asyncio.gather(gone, return_exceptions=True)

    async def _send(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        writer.write(data)
        async with asyncio.timeout(WRITE_SECONDS):
            await writer.drain()

    async def _reply(self, writer, code: int, body: bytes, kind: str = "application/json", **extra: str) -> None:
        extra = {k.replace("_", "-"): v for k, v in extra.items()}
        await self._send(writer, _headers(code, kind, {"Content-Length": str(len(body)), **extra}) + body)

    # login -------------------------------------------------------------------------------

    @property
    def _cookie(self) -> str:
        return f"ctfsolve_{self.port}"         # cookies ignore the port, so two runs on one machine need two names

    def _session(self, headers: dict) -> bool:
        for part in headers.get("cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self._cookie and self._sessions.get(value, 0) > time.time():
                return True
        return False

    def _login(self, key: object, address: str) -> str:
        """Check and count without an await in between, so parallel guesses cannot slip through."""
        now = time.monotonic()
        ip = ipaddress.ip_address(address.partition("%")[0])
        if ip.version == 6 and ip not in LOCAL[3]:         # one customer usually has a whole /64
            ip = ipaddress.ip_network((ip, 64), strict=False)
        who = str(ip)
        self._failures = {a: f for a, f in self._failures.items() if f[1] + FORGET > now}
        count, until = self._failures.pop(who, (0, 0.0))
        if until > now:
            self._failures[who] = count, until
            wait = int(until - now) + 1
            raise HTTPError(429, f"too many wrong keys; wait {wait}s", Retry_After=str(wait))
        given = key.encode("utf-8", "replace") if isinstance(key, str) else b""
        if not hmac.compare_digest(given, self._key):
            count += 1
            wait = min(2 ** min(count - FREE_TRIES + 1, 20), MAX_LOCK) if count >= FREE_TRIES else 0
            if len(self._failures) >= 1000:
                self._failures.pop(next(iter(self._failures)))
            self._failures[who] = count, now + wait
            raise HTTPError(401, "wrong key")
        session = secrets.token_urlsafe(32)
        while len(self._sessions) >= MAX_SESSIONS:
            self._sessions.pop(next(iter(self._sessions)))
        self._sessions[session] = time.time() + SESSION_SECONDS
        return f"{self._cookie}={session}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict" \
            + "; Secure" * bool(self.public)

    # actions --------------------------------------------------------------------------------

    async def _act(self, name: str, data: dict) -> tuple[int, str]:
        chal = None
        if len(self._actions) >= MAX_ACTIONS:
            raise HTTPError(503, "earlier actions are still running")
        if name == "pause":
            if not isinstance(data.get("on"), bool):
                raise HTTPError(400, "on must be true or false")
            work = self.ctl.pause(data["on"])
        else:
            pid, text = data.get("chal"), data.get("text")
            self._refresh()
            cid = self._cids.get(pid) if isinstance(pid, str) else None
            if cid is None:
                raise HTTPError(404, "unknown challenge")
            chal = self.ctl.db.chal(cid)
            if name == "hint":
                if not isinstance(text, str) or not text.strip() or len(text) > MAX_HINT:
                    raise HTTPError(400, f"a hint needs 1 to {MAX_HINT} characters")
                work = self.ctl.hint(cid, text.strip())
            else:
                work = {"retry": self.ctl.retry, "skip": self.ctl.skip}[name](cid)
        task = asyncio.ensure_future(work)
        self._actions.add(task)                 # a phone that hangs up must not stop the action half-way
        task.add_done_callback(self._actions.discard)
        done, _ = await asyncio.wait({task}, timeout=ACTION_SECONDS)
        if not done:
            return 202, "still working on it"
        self._dirty = True
        if task.cancelled() or task.exception():
            kind = type(task.exception()).__name__ if not task.cancelled() else "cancelled"
            log.error("%s failed: %s", name, kind)
            return 500, f"{name} failed ({kind})"
        text = Scrub(self.ctl.db, chal)(task.result() or ("paused" if data.get("on") else "running"))
        return 200, hide(text, self._known)


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c").encode()


def _headers(code: int, kind: str, extra: dict[str, str]) -> bytes:
    lines = [f"HTTP/1.1 {code} {_REASONS[code]}", f"Content-Type: {kind}", "Connection: close",
             "Cache-Control: no-store", "X-Content-Type-Options: nosniff", "Referrer-Policy: same-origin",
             "Cross-Origin-Resource-Policy: same-origin", *(f"{k}: {v}" for k, v in extra.items())]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>ctfsolve</title>
<style nonce="NONCE">
:root { --bg: #0a0d12; --panel: #141a22; --line: #2e3947; --text: #f1f5f9; --dim: #a3adbb; --accent: #7dd3fc;
        --good: #4ade80; --warn: #fbbf24; --bad: #f87171; }
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0 auto; max-width: 1200px; padding: 12px; background: var(--bg); color: var(--text);
       font: 16px/1.4 system-ui, sans-serif; overflow-wrap: anywhere; }
h1, h2 { margin: 0; font-size: 18px; }
h2 { margin: 20px 0 8px; }
button, textarea, input { font: inherit; color: var(--text); background: var(--panel); border: 1px solid var(--line);
                          border-radius: 8px; padding: 9px 14px; min-height: 44px; }
button { cursor: pointer; }
button.main { background: var(--accent); border-color: var(--accent); color: #06121a; font-weight: 600; }
textarea, input { width: 100%; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
#login { max-width: 360px; margin: 18vh auto 0; }
#login label, #login input { display: block; margin: 12px 0; }
.bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.bar button { flex: none; }
#link { color: var(--dim); font-size: 14px; }
dl { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 12px 0; }
dl div { background: var(--panel); border-radius: 8px; padding: 8px 10px; }
dt { color: var(--dim); font-size: 13px; }
dd { margin: 0; font-size: 18px; font-weight: 600; font-variant-numeric: tabular-nums; }
progress { display: block; width: 100%; height: 8px; border: 0; border-radius: 4px; overflow: hidden;
           background: var(--line); accent-color: var(--accent); }
progress::-webkit-progress-bar { background: var(--line); }
progress::-webkit-progress-value { background: var(--accent); }
progress::-moz-progress-bar { background: var(--accent); }
#chals { display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; }
#chals button { width: 100%; text-align: left; padding: 9px 12px; }
#chals button[aria-current=true] { border-color: var(--accent); }
.top, .sub { display: flex; justify-content: space-between; gap: 10px; }
.top span:first-child { font-weight: 600; min-width: 0; }
.top span:last-child { flex: none; }
.sub, .act { color: var(--dim); font-size: 14px; }
.act { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.solving, .triage { color: #67e8f9; } .waiting { color: #c4b5fd; }
.needs_you, .warn { color: var(--warn); } .parked { color: #fb923c; }
.refused, .bad { color: var(--bad); } .solved, .good { color: var(--good); }
.skipped, .dim { color: var(--dim); }
.lines { font-size: 14px; }
.lines div { padding: 6px 0; border-top: 1px solid var(--line); white-space: pre-wrap; }
.lines time { color: var(--dim); margin-right: 8px; font-variant-numeric: tabular-nums; }
#log, #note { font: 13px/1.45 ui-monospace, monospace; }
#note { white-space: pre-wrap; background: var(--panel); border-radius: 8px; padding: 10px; }
.actions { display: flex; gap: 8px; margin: 12px 0; }
form textarea { display: block; margin: 6px 0 8px; }
#toast { position: fixed; left: 12px; right: 12px; bottom: 12px; margin: 0 auto; max-width: 480px; padding: 12px 16px;
         background: var(--text); color: #0a0d12; border-radius: 8px; font-weight: 600; }
@media (min-width: 900px) {
  dl { grid-template-columns: repeat(6, 1fr); }
  #app main { display: grid; grid-template-columns: 1fr 1fr; gap: 24px; align-items: start; }
  #app main.open { grid-template-columns: 2fr 3fr; }
  #app main.open #side { display: none; }
}
@media (max-width: 899px) { main.open #list, main.open #side { display: none; } }
</style>
</head>
<body>
<form id="login" hidden>
  <h1>ctfsolve</h1>
  <label for="key">Dashboard key</label>
  <input id="key" type="password" autocomplete="current-password" required>
  <button class="main">Log in</button>
</form>
<div id="app" hidden>
  <header>
    <div class="bar">
      <div><h1 id="event">CTF</h1><div id="link">○ connecting</div></div>
      <button id="pause" type="button">Pause</button>
    </div>
    <dl>
      <div><dt>Score</dt><dd id="score">-</dd></div>
      <div><dt>Rank</dt><dd id="rank">-</dd></div>
      <div><dt>Solved</dt><dd id="solved">-</dd></div>
      <div><dt>Tokens</dt><dd id="tokens">-</dd></div>
      <div><dt>Cost</dt><dd id="cost">-</dd></div>
      <div><dt>Budget</dt><dd id="budget">-</dd></div>
    </dl>
    <progress id="used" max="1" value="0" aria-label="Budget used"></progress>
  </header>
  <main id="main">
    <section id="list"><h2>Challenges</h2><div id="chals"></div><p id="empty" class="dim">No challenges yet</p></section>
    <section id="detail" hidden>
      <div class="bar"><h2 id="name"></h2><button id="back" type="button">Back</button></div>
      <div id="state"></div>
      <div id="facts" class="dim"></div>
      <div id="reason" class="warn"></div>
      <div class="actions">
        <button id="retry" type="button">Retry</button>
        <button id="skip" type="button">Skip</button>
      </div>
      <form id="hint">
        <label for="text">Hint for the solver</label>
        <textarea id="text" rows="2" maxlength="1000" required></textarea>
        <button class="main">Send hint</button>
      </form>
      <h2>Note</h2><div id="note"></div>
      <h2>Live log, newest first</h2><div id="log" class="lines"></div>
    </section>
    <section id="side"><h2>Feed, newest first</h2><div id="feed" class="lines"></div></section>
  </main>
</div>
<div id="toast" role="status" hidden></div>
<script nonce="NONCE">
'use strict';
const $ = id => document.getElementById(id);
const STATUS = {solving: '▶ solving', triage: '◆ triage', needs_you: '! needs you', waiting: '~ waiting',
  queued: '· queued', new: '+ new', parked: '■ parked', refused: '× refused', skipped: '» skipped', solved: '✓ solved'};
const ORDER = Object.keys(STATUS), LEVEL = {good: '✓ ', warn: '! ', bad: '× '};
const LIMIT = {log: 150, feed: 100};
const rows = new Map(), items = new Map();
let paused = false, open = null, stream = null, turn = 0, retryTimer = 0, toastTimer = 0;

function set(node, text) { text = String(text); if (node.textContent !== text) node.textContent = text; }
function make(tag, name) { const e = document.createElement(tag); if (name) e.className = name; return e; }
function human(n) {
  for (const [size, unit] of [[1e9, 'B'], [1e6, 'M'], [1e3, 'k']])
    if (n >= size) return (n / size).toFixed(n >= size * 100 ? 0 : 1) + unit;
  return String(n);
}
function statusClass(s) { return ORDER.includes(s) ? s : ''; }
function toast(text) {
  set($('toast'), text); $('toast').hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { $('toast').hidden = true; }, 4000);
}
function link(live) { set($('link'), live ? (paused ? '‖ paused' : '● live') : '○ reconnecting'); }

function drawHead(h) {
  paused = h.paused;
  set($('event'), h.event);
  document.title = h.solved + '/' + h.total + ' ' + h.event;
  set($('score'), h.score ?? '-'); set($('rank'), h.rank ?? '-');
  set($('solved'), h.solved + '/' + h.total);
  set($('tokens'), human(h.tokens)); set($('cost'), '$' + h.cost.toFixed(2));
  const used = Math.max(h.budget ? h.cost / h.budget : 0, h.token_budget ? h.tokens / h.token_budget : 0);
  set($('budget'), h.budget ? '$' + h.budget.toFixed(2) : h.token_budget ? human(h.token_budget) : 'no limit');
  $('budget').className = used >= 1 ? 'bad' : used >= 0.8 ? 'warn' : '';
  $('used').hidden = !(h.budget || h.token_budget);
  $('used').value = Math.min(1, used);
  set($('pause'), paused ? 'Resume' : 'Pause');
  set($('empty'), h.download || 'No challenges yet');
}

function drawRow(r) {
  let item = items.get(r.id);
  if (!item) {
    const b = make('button'), top = make('div', 'top'), sub = make('div', 'sub');
    b.type = 'button';
    item = {b, name: make('span'), status: make('span'), info: make('span'), cost: make('span'), act: make('div', 'act')};
    top.append(item.name, item.status); sub.append(item.info, item.cost); b.append(top, sub, item.act);
    b.addEventListener('click', () => { location.hash = '#' + encodeURIComponent(r.id); });
    items.set(r.id, item);
  }
  set(item.name, r.name);
  set(item.status, STATUS[r.status] || r.status); item.status.className = statusClass(r.status);
  set(item.info, r.category + ' · ' + r.points + ' pts' + (r.stage && r.model ? ' · S' + r.stage + ' ' + r.model : ''));
  set(item.cost, r.tokens ? human(r.tokens) : '');
  set(item.act, r.status === 'solved' ? '' : r.status === 'solving' || r.status === 'triage' ? r.action : r.reason);
  item.act.hidden = !item.act.textContent;
}
function sortRows() {
  const list = [...rows.values()].sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status)
    || a.category.localeCompare(b.category) || a.points - b.points || a.name.localeCompare(b.name));
  // move only what is out of place, so a tap or the focus is not lost
  list.forEach((r, i) => {
    const b = items.get(r.id).b, at = $('chals').children[i];
    if (at !== b) $('chals').insertBefore(b, at || null);
  });
  $('empty').hidden = list.length > 0;
}
function drawDetail() {
  const r = open === null ? null : rows.get(open);
  $('detail').hidden = !r;
  $('main').className = r ? 'open' : '';
  for (const [id, item] of items) item.b.setAttribute('aria-current', String(id === open));
  if (!r) return;
  set($('name'), r.name);
  set($('state'), STATUS[r.status] || r.status); $('state').className = statusClass(r.status);
  set($('facts'), [r.category, r.points + ' points', 'stage ' + r.stage, r.model, r.turns + ' turns',
    human(r.tokens) + ' tokens', '$' + r.cost.toFixed(2)].filter(Boolean).join(' · '));
  set($('reason'), r.reason);
  set($('note'), r.note || 'No note yet');
  $('retry').disabled = $('skip').disabled = r.status === 'solved';
}
function addLines(id, lines) {
  const box = $(id);
  for (const l of lines) {
    const div = make('div', LEVEL[l.l] ? l.l : ''), at = make('time'), text = make('span');
    at.textContent = new Date(l.t * 1000).toLocaleTimeString([], {hour12: false});
    text.textContent = (LEVEL[l.l] || '') + l.x;
    div.append(at, text); box.prepend(div);
  }
  while (box.childElementCount > LIMIT[id]) box.lastElementChild.remove();
}
function apply(d) {
  if (d.head) drawHead(d.head);
  for (const r of d.rows) { rows.set(r.id, r); drawRow(r); }
  if (d.rows.length) { sortRows(); drawDetail(); }
  addLines('feed', d.feed);
  addLines('log', d.log || []);
}

function showLogin() {
  halt();
  $('app').hidden = true; $('login').hidden = false; $('key').focus();
}
function halt() { turn++; clearTimeout(retryTimer); if (stream) stream.close(); stream = null; }
function later() { halt(); link(false); retryTimer = setTimeout(connect, 2000); }

// Every (re)connect starts from a full snapshot, then follows the changes after it.
async function connect() {
  halt();
  const mine = turn, query = 'chal=' + encodeURIComponent(open ?? '');
  try {
    const r = await fetch('/api/state?' + query);
    if (mine !== turn) return;
    if (r.status === 401) return showLogin();
    if (!r.ok) return later();
    const d = await r.json();
    if (mine !== turn) return;
    $('login').hidden = true; $('app').hidden = false;
    $('feed').replaceChildren(); $('log').replaceChildren();
    if (open !== null && !d.rows.some(x => x.id === open)) open = null;
    apply(d); drawDetail(); link(true);
    stream = new EventSource('/events?since=' + d.seq + '&' + query);
    stream.onmessage = e => { apply(JSON.parse(e.data)); link(true); };
    stream.onerror = later;
  } catch (e) { if (mine === turn) later(); }
}
async function post(path, body) {
  try {
    const r = await fetch(path, {method: 'POST', body: JSON.stringify(body),
      headers: {'Content-Type': 'application/json', 'X-CTFSolve': '1'}});
    const d = await r.json();
    if (r.status === 401 && path !== '/login') showLogin();
    if (d.message) toast(d.message);
    return r.ok;
  } catch (e) { toast('no connection'); return false; }
}
async function login(key) {
  if (await post('/login', {key})) { $('key').value = ''; history.replaceState(null, '', '/'); connect(); }
  else showLogin();
}
function route() {
  let id = '';
  try { id = decodeURIComponent(location.hash.slice(1)); } catch (e) { /* not one of our links */ }
  open = id || null;
  scrollTo(0, 0);
  connect();
}

$('login').addEventListener('submit', e => { e.preventDefault(); login($('key').value); });
$('pause').addEventListener('click', () => post('/api/pause', {on: !paused}));
$('back').addEventListener('click', () => { location.hash = ''; });
$('retry').addEventListener('click', () => post('/api/retry', {chal: open}));
$('skip').addEventListener('click', () => {
  if (confirm('Skip ' + rows.get(open).name + '? This stops its solver.')) post('/api/skip', {chal: open});
});
$('hint').addEventListener('submit', async e => {
  e.preventDefault();
  if (await post('/api/hint', {chal: open, text: $('text').value})) $('text').value = '';
});
addEventListener('hashchange', route);
document.addEventListener('visibilitychange', () => {
  if ($('app').hidden) return;
  if (document.hidden) halt(); else connect();
});

if (location.pathname === '/login' && location.hash.length > 1) {
  const raw = location.hash.slice(1);
  history.replaceState(null, '', '/login');      // keep the key out of the history
  let key = raw;
  try { key = decodeURIComponent(raw); } catch (e) { /* a key with a plain % */ }
  login(key);
} else route();
</script>
</body>
</html>
"""
