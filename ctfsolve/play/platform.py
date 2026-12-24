"""The CTF platform, through ctf-dl (folders, READMEs) and ctfbridge (login, listing, submission).

    p = CTFPlatform(url, token=... | username=..., password=..., bus=Bus(), filters=cfg.filters)
    await p.connect()                 # call again after AuthError / Submit.AUTH to log in again
    index = await p.download(dest)
    index = await p.poll()

connect, download, poll, is_solved and score raise PlatformError (AuthError when the login is the problem).
submit never raises for platform or network trouble: it returns a SubmitResult.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

import ctfdl
import httpx
from ctfbridge import create_client
from ctfbridge.exceptions import (
    ChallengesUnavailableError, CTFInactiveError, InvalidAuthMethodError, LoginError, NotAuthenticatedError,
    RateLimitError, SessionExpiredError, UnauthorizedError,
)
from ctfbridge.models.challenge import Challenge, DownloadType
from ctfbridge.platforms import detect
from ctfbridge.platforms.ctfd.http.endpoints import Endpoints
from ctfbridge.platforms.ctfd.models.challenge import CTFdChallenge
from ctfbridge.processors.enrich import enrich_challenge
from ctfdl.challenges import downloader
from ctfdl.core import EventEmitter, ExportConfig
from ctfdl.rendering.context import TemplateEngineContext
from slugify import slugify

from .box import public_address, write_reserved
from .types import Chal, Score, Submit, SubmitResult

log = logging.getLogger(__name__)

PARALLEL = 8
CTFDL_EVENTS = ("connect_success", "connect_fail", "download_start", "challenge_start", "challenge_skipped",
                "challenge_downloaded", "challenge_success", "challenge_fail", "challenge_complete",
                "no_challenges_found", "download_complete")
CTFD_STATUS = {
    "correct": Submit.CORRECT, "already_solved": Submit.ALREADY, "incorrect": Submit.WRONG,
    "partial": Submit.WRONG,   # accepted as one part of several: the challenge is not solved, do not re-send
    "ratelimited": Submit.RATE_LIMITED, "paused": Submit.PAUSED, "authentication_required": Submit.AUTH,
}
VOLATILE = {"solves", "solved_by_me", "solved", "value"}   # copied from the list itself, no detail fetch needed


class PlatformError(Exception):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class AuthError(PlatformError):
    """Not logged in, wrong credentials, or the session expired."""


@dataclass
class _Entry:
    chal: Chal
    core: Challenge          # what ctf-dl renders; names already made safe
    key: object              # list entry without its volatile fields
    fetched: float


# download_challenges always builds its own client. Handing it ours keeps one login, keeps the secrets out of
# ExportConfig (whose repr prints them), and lets names be sanitised before anything reaches the disk.
_feed: ContextVar[_Feed | None] = ContextVar("ctfdl_feed", default=None)
_own_client = downloader.get_authenticated_client


async def _get_client(*args, **kwargs):
    return _feed.get() or await _own_client(*args, **kwargs)


downloader.get_authenticated_client = _get_client


class _Feed:
    """The part of a ctfbridge client that download_challenges uses, backed by the index already fetched."""

    def __init__(self, cores: list[Challenge], sync):
        self.challenges = self.attachments = self
        self._cores, self._sync = cores, sync

    async def iter_all(self, **_):
        for core in self._cores:
            yield core

    async def download_all(self, chal: Challenge, **_) -> Challenge:
        await self._sync(chal.id)
        return chal


class CTFPlatform:
    detail_refresh = 300.0     # seconds after which a challenge's details are read again (new hints, files)
    submit_timeout = 20.0
    max_file = 4 * 1024 ** 3   # bytes; a larger attachment counts as missing

    def __init__(self, url: str, *, token: str | None = None, username: str | None = None,
                 password: str | None = None, bus=None, filters=None):
        if "@" in urlsplit(url if "//" in url else f"//{url}").netloc:
            raise ValueError("put credentials in token/username/password, not in the URL")
        self.base_url = url.rstrip("/")
        self.bus = bus
        self._token, self._username, self._password = token, username, password
        self._filters = filters
        self._client = None
        self._plain: httpx.AsyncClient | None = None   # no login: the only client that talks to other hosts
        self._dest: Path | None = None
        self._index: dict[str, _Entry] = {}
        self._got: dict[Path, str] = {}                # file on disk -> URL path it came from
        _quiet_loggers()

    def __repr__(self) -> str:
        return f"CTFPlatform({self.base_url!r})"

    # --- session -----------------------------------------------------------------------------------------

    async def connect(self) -> None:
        _quiet_loggers()
        await self.close()
        detect._failed_candidate_cache.clear()   # else one failed connect blocks every retry for 5 minutes
        self._plain = httpx.AsyncClient(timeout=30)
        try:
            # cache_platform would trust a predictable file in /tmp to say where credentials are sent
            self._client = await create_client(self.base_url, cache_platform=False,
                                               http_config={"event_hooks": {"response": [_no_post_replay]}})
            self.base_url = self._client.platform_url.rstrip("/")
            if self._token:
                await self._client.auth.login(token=self._token)
            elif self._username and self._password:
                await self._client.auth.login(username=self._username, password=self._password)
            if self._is_ctfd and (self._token or self._password):
                await self._get(Endpoints.Auth.ME)
        except PlatformError:
            await self.close()
            raise
        except Exception as e:
            await self.close()
            # ctfbridge wraps every login failure in LoginError; only a nested LoginError means bad credentials
            bad_login = isinstance(e, InvalidAuthMethodError) or (
                isinstance(e, LoginError) and isinstance(e.__cause__, (LoginError, type(None))))
            why = f" ({type(e.__cause__).__name__})" if e.__cause__ and not bad_login else ""
            raise (AuthError if bad_login else PlatformError)(self._redact(f"cannot connect: {e}{why}")) from None

    async def close(self) -> None:
        client, plain, self._client, self._plain = self._client, self._plain, None, None
        if client:
            await client._http.aclose()
            await client.attachments._http.aclose()
        if plain:
            await plain.aclose()

    @property
    def _is_ctfd(self) -> bool:
        return self._client.platform_name == "CTFd"

    # --- index -------------------------------------------------------------------------------------------

    async def download(self, dest: Path) -> list[Chal]:
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        self._dest = dest.resolve()
        for entry in self._index.values():
            entry.fetched = float("-inf")
        return await self.poll()

    # ponytail: files of new challenges download inside poll(), so a huge one delays that poll; use a task if it hurts
    async def poll(self, fresh=()) -> list[Chal]:
        self._connected()
        listing = {cid: e for cid, e in (await self._list()).items() if cid in self._index or self._wanted(e)}
        now = time.monotonic()
        stale = [cid for cid, e in listing.items()
                 if not (old := self._index.get(cid)) or old.key != _key(e) or now - old.fetched > self.detail_refresh
                 or cid in fresh]
        for cid, result in zip(stale, await _gather(self._detail(cid, listing[cid]) for cid in stale)):
            if isinstance(result, AuthError):
                raise result
            if isinstance(result, BaseException):   # keeps the old details, or stays out of the index, until next poll
                log.warning("challenge %s: details not available: %s", cid, self._redact(str(result)))
            else:
                self._index[cid] = result
        shown = [cid for cid in listing if cid in self._index]
        for cid in shown:
            self._copy_volatile(self._index[cid], listing[cid])
        if self._dest:
            await self._files(shown, stale)
        return [replace(self._index[cid].chal) for cid in shown]

    async def is_solved(self, chal_id: str) -> bool:
        self._connected()
        entry = (await self._list()).get(str(chal_id))
        return bool(entry and _field(entry, "solved_by_me" if self._is_ctfd else "solved"))

    async def score(self) -> Score:
        self._connected()
        if self._is_ctfd:
            me = await self._get(Endpoints.Auth.ME)
            if me.get("team_id"):
                me = await self._get("/api/v1/teams/me")
            place = re.match(r"\d+", str(me.get("place") or ""))   # "1st"
            return Score(str(me.get("name") or ""), int(me.get("score") or 0), int(place[0]) if place else None)
        for row in await self._library(self._client.scoreboard.get_top()):
            if self._username and row.name == self._username:
                return Score(row.name, row.score, row.rank)
        return Score(self._username or "")

    async def attempts(self, chal_id: str) -> tuple[int | None, int | None]:
        self._connected()
        if not self._is_ctfd:
            return None, None
        now = await self._get(Endpoints.Challenges.detail(str(chal_id)))
        used, limit = now.get("attempts"), now.get("max_attempts", "missing") or 0      # null: no limit
        if type(limit) is not int or limit < 0:
            raise PlatformError("the platform did not say how many attempts are allowed")
        return used if type(used) is int and used >= 0 else None, limit

    async def identity(self) -> str:
        self._connected()
        if self._is_ctfd:
            me = await self._get(Endpoints.Auth.ME)
            return f"user {int(me['id'])}, team {me.get('team_id') or '-'}"
        # connect() prefers the token, and then nothing checks the username
        return "token " + hashlib.sha256(self._token.encode()).hexdigest()[:16] if self._token else \
            f"user {self._username}"

    async def _list(self) -> dict[str, dict | Challenge]:
        """One request: every visible challenge, as raw JSON on CTFd and as ctfbridge's model elsewhere."""
        if self._is_ctfd:
            # "hidden" entries are placeholders ("???") for challenges whose prerequisites are not solved
            return {str(c["id"]): c for c in await self._get(Endpoints.Challenges.LIST, list)
                    if c.get("type") != "hidden"}
        rows = await self._library(self._client.challenges.get_all(detailed=False, enrich=False))
        return {str(c.id): c for c in rows}

    async def _detail(self, cid: str, listed) -> _Entry:
        fetched = time.monotonic()
        raw = None
        if self._is_ctfd:
            raw = await self._get(Endpoints.Challenges.detail(cid))
            core = CTFdChallenge(
                id=raw["id"], type="", name=str(raw.get("name") or ""), value=int(raw.get("value") or 0),
                category=str(raw.get("category") or ""), description=str(raw.get("description") or ""),
                connection_info=str(raw.get("connection_info") or ""), tags=raw.get("tags") or [],
                files=raw.get("files") or []).to_core_model()
        elif self._client.challenges.base_has_details:
            core = listed.model_copy(deep=True)
        else:
            core = await self._library(self._client.challenges.get_by_id(cid))
        core = enrich_challenge(core)

        chal = Chal(cid, core.name, core.category or "misc", core.value or 0, core.description or "",
                    "\n".join(s.raw or s.url or f"{s.host}:{s.port}" for s in core.services), list(core.tags))
        if raw is not None:
            chal.connection_info = str(raw.get("connection_info") or "")
            chal.hints = [{"id": h.get("id"), "cost": h.get("cost") or 0, "content": h.get("content") or ""}
                          for h in raw.get("hints") or []]
            chal.max_attempts = int(raw.get("max_attempts") or 0)
            chal.attempts = int(raw.get("attempts") or 0)
            chal.type = str(raw.get("type") or "standard")
        if old := self._index.get(cid):
            chal.dir, chal.files, chal.missing_files = old.chal.dir, old.chal.files, old.chal.missing_files

        core.name = _safe_title(core.name, f"challenge {cid}")
        core.categories = [_safe_title(core.category or "", "misc")]
        names: set[str] = set()
        for n, att in enumerate(core.attachments):
            name = _safe_filename(att.name or unquote(urlsplit(att.download_info.url or "").path))
            att.name = name if name not in names else f"{n}_{name}"
            names.add(att.name)
        return _Entry(chal, core, _key(listed), fetched)

    @staticmethod
    def _copy_volatile(entry: _Entry, listed) -> None:
        chal = entry.chal
        solved = _field(listed, "solved_by_me") if isinstance(listed, dict) else listed.solved
        chal.solved = entry.core.solved = bool(solved)
        chal.points = int(_field(listed, "value") or 0)
        chal.solves = _field(listed, "solves")

    def _wanted(self, listed) -> bool:
        f = self._filters
        if f is None:
            return True
        points = _field(listed, "value") or 0
        cats = {c.lower() for c in f.categories}
        return ((not f.only or str(_field(listed, "id")) in f.only)
                and (not cats or str(_field(listed, "category") or "").lower() in cats)
                and points >= f.min_points and (not f.max_points or points <= f.max_points))

    # --- files -------------------------------------------------------------------------------------------

    async def _files(self, shown: list[str], refreshed: list[str]) -> None:
        unsolved_only = getattr(self._filters, "unsolved", False)
        new = [cid for cid in shown if self._index[cid].chal.dir is None
               and not (unsolved_only and self._index[cid].chal.solved)]
        if new:
            await self._export(new)
            for cid in new:
                if path := self._index[cid].chal.dir:
                    path.mkdir(parents=True, exist_ok=True)   # normally there; ctf-dl only reports its failures
        # Second try for attachments that failed, files of folders ctf-dl skipped, and files added since.
        again = [cid for cid in shown if cid in {*new, *refreshed} and self._index[cid].chal.dir]
        for result in await _gather(self._sync(cid) for cid in again):
            if isinstance(result, BaseException):
                raise result

    async def _export(self, ids: list[str]) -> None:
        """Let ctf-dl create the folders. It returns nothing for folders that exist, so its result is ignored."""
        TemplateEngineContext.initialize(None, Path(ctfdl.__file__).parent / "resources" / "templates")
        engine = TemplateEngineContext.get()
        used = {e.chal.dir for e in self._index.values() if e.chal.dir}
        # Which challenge each folder was made for: a later start may list other challenges under the same names.
        listing = self._dest / ".ctfsolve" / "folders.json"
        owners = json.loads(listing.read_text()) if listing.exists() else {}

        def taken(path: Path, cid: str) -> bool:
            owner = owners.get(path.relative_to(self._dest).as_posix())
            return path in used or owner != cid and (owner is not None or path.exists())

        cores = []
        for cid in sorted(ids, key=lambda i: (len(i), i)):   # stable, so equal names keep their folder on a rerun
            entry = self._index[cid]
            path, title, n = self._dest / engine.render_path("default", entry.core), entry.core.name, 1
            while taken(path, cid):
                entry.core.name = f"{title} {cid}" + (f" {n}" if n > 1 else "")
                path, n = self._dest / engine.render_path("default", entry.core), n + 1
            if not path.resolve().is_relative_to(self._dest):   # a symlink planted in the tree
                log.warning("challenge %s: folder leads outside the download directory, not downloaded", cid)
                continue
            entry.chal.dir = path
            used.add(path)
            owners[path.relative_to(self._dest).as_posix()] = cid
            cores.append(entry.core)
        listing.parent.mkdir(exist_ok=True, mode=0o700)
        tmp = listing.with_name("folders.tmp")
        tmp.write_text(json.dumps(owners))
        os.replace(tmp, listing)

        emitter = EventEmitter()
        done = 0

        def forward(event):
            def listener(challenge=None, reason="", **_):
                nonlocal done
                done += event == "challenge_complete"
                if event == "challenge_fail":
                    log.warning("challenge %s: ctf-dl failed: %s", challenge.id, self._redact(str(reason)))
                if self.bus:
                    self.bus.emit("download", challenge and challenge.id, event=event, done=done, total=len(cores),
                                  name=challenge.name if challenge else "", reason=self._redact(str(reason)))
            return listener

        for event in CTFDL_EVENTS:
            emitter.on(event, forward(event))
        reset = _feed.set(_Feed(cores, self._sync))
        try:
            await downloader.download_challenges(
                ExportConfig(url=self.base_url, output=self._dest, parallel=PARALLEL), emitter)
        finally:
            _feed.reset(reset)

    async def _sync(self, cid: str) -> None:
        """Bring <dir>/files in line with the attachment list, fetching only what is absent or replaced."""
        entry = self._index[cid]
        files, missing = [], []
        for att in entry.core.attachments:
            path = entry.chal.dir / "files" / att.name
            url = att.download_info.url or ""
            source = urlsplit(url).path   # CTFd signs the query anew on every request
            have = (path.is_file() and path.resolve() == path and path.stat().st_size <= self.max_file
                    and self._got.get(path, source) == source)
            if have or (att.download_info.type == DownloadType.HTTP and await self._fetch(url, path)):
                self._got[path] = source
                files.append(path)
            else:
                missing.append(att.name)
        entry.chal.files, entry.chal.missing_files = files, missing

    async def _fetch(self, url: str, path: Path) -> bool:
        """Download one attachment; the login goes only to the platform's own origin, at every redirect."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.resolve() != path.parent:          # a link planted in the tree
            return False
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".part-")
        try:
            with os.fdopen(fd, "wb") as out:
                html = await self._stream(urljoin(self.base_url + "/", url), out)
            if html and _is_login_page(tmp, path.name):
                return False
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
            return True
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, PlatformError) as e:
            log.warning("attachment %s failed: %s", path.name, type(e).__name__)   # str(e) may hold a signed URL
            return False
        finally:
            Path(tmp).unlink(missing_ok=True)

    async def _stream(self, url: str, out) -> bool:
        """Write the body to `out`; True if the server called it HTML."""
        for _ in range(6):
            if urlsplit(url).scheme not in ("http", "https"):
                break
            client, target, more = self._client._http, httpx.URL(url), {}
            if _origin(url) != _origin(self.base_url):
                # This machine makes the request, so a challenge must not be able to name its private neighbours. The
                # checked address is the one connected to; the name stays in the Host header and the TLS handshake.
                ip = await asyncio.to_thread(public_address, target.host, False)
                client = self._plain
                more = {"headers": {"Host": target.netloc.decode()}, "extensions": {"sni_hostname": target.host}}
                target = target.copy_with(host=ip)
            async with client.stream("GET", target, follow_redirects=False, **more) as r:
                if r.has_redirect_location:
                    url = urljoin(url, r.headers["location"])
                    if _to_login(r):
                        break
                    continue
                if r.status_code != 200:
                    break
                async for chunk in r.aiter_bytes(1 << 20):
                    if out.tell() + len(chunk) > self.max_file:
                        raise PlatformError("attachment too large")
                    write_reserved(out, chunk)
                return "text/html" in r.headers.get("content-type", "")
        raise PlatformError("attachment not available")

    # --- submission --------------------------------------------------------------------------------------

    async def submit(self, chal_id: str, flag: str) -> SubmitResult:
        """Send the flag exactly once. The transport retries only failed connects, before anything was sent."""
        self._connected()
        chal_id = str(chal_id)
        try:
            async with asyncio.timeout(self.submit_timeout):
                result = await (self._submit_ctfd if self._is_ctfd else self._submit_library)(chal_id, flag)
        except Exception as e:
            result = SubmitResult(Submit.UNKNOWN, type(e).__name__)
        if entry := self._index.get(chal_id):
            entry.fetched = float("-inf")   # the attempts counter moved
        return replace(result, message=self._redact(result.message)[:300])

    async def _submit_ctfd(self, chal_id: str, flag: str) -> SubmitResult:
        r = await self._client._http.request(
            "POST", self._client.url(Endpoints.Challenges.SUBMIT), raw=True, follow_redirects=False,
            json={"challenge_id": int(chal_id), "submission": flag})
        try:
            body = r.json()
            data = body.get("data") or {}
            status = CTFD_STATUS.get(str(data.get("status")).lower())
            message = str(data.get("message") or body.get("message") or "")
        except (ValueError, AttributeError):
            status, message = None, ""
        message = message or f"HTTP {r.status_code}"
        # The status text comes first: CTFd also uses 403 for "incorrect" when no tries remain.
        if status is None:
            if r.status_code == 429:
                status = Submit.RATE_LIMITED
            elif r.status_code == 401 or _to_login(r):
                status = Submit.AUTH
            elif r.status_code == 403:
                status = Submit.PAUSED if await self._logged_in() else Submit.AUTH
            else:
                status = Submit.UNKNOWN
        return SubmitResult(status, message, _retry_after(r) if status is Submit.RATE_LIMITED else None)

    async def _logged_in(self) -> bool:
        try:
            await self._get(Endpoints.Auth.ME)
        except AuthError:
            return False
        except PlatformError:
            pass
        return True

    async def _submit_library(self, chal_id: str, flag: str) -> SubmitResult:
        """Platforms other than CTFd: only ctfbridge's correct/message and its exceptions are available."""
        try:
            res = await self._client.challenges.submit(chal_id, flag)
        except Exception as e:
            for err in (e, e.__cause__):
                if isinstance(err, RateLimitError):
                    return SubmitResult(Submit.RATE_LIMITED, "rate limited", err.retry_after or None)
                if isinstance(err, (ChallengesUnavailableError, CTFInactiveError)):
                    return SubmitResult(Submit.PAUSED, str(err))
                if isinstance(err, (NotAuthenticatedError, SessionExpiredError, UnauthorizedError)):
                    return SubmitResult(Submit.AUTH, str(err))
            return SubmitResult(Submit.UNKNOWN, type(e).__name__)
        message = str(res.message or "")
        if "already" in message.lower():
            return SubmitResult(Submit.ALREADY, message)
        if message == "FlagSubmitted":   # GZCTF has not judged it yet
            return SubmitResult(Submit.UNKNOWN, message)
        return SubmitResult(Submit.CORRECT if res.correct else Submit.WRONG, message)

    # --- requests ----------------------------------------------------------------------------------------

    def _connected(self) -> None:
        if self._client is None:
            raise PlatformError("not connected")

    async def _get(self, path: str, kind: type = dict):
        """`data` of a CTFd API answer. Waits out short rate limits."""
        for attempt in range(4):
            try:
                r = await self._client._http.request("GET", self._client.url(path), raw=True, follow_redirects=False)
            except httpx.HTTPError as e:
                raise PlatformError(f"GET {path}: {type(e).__name__}") from None
            if r.status_code != 429 or attempt == 3:
                break
            await asyncio.sleep(min(_retry_after(r) or 2 ** attempt, 30))
        if r.status_code == 401 or _to_login(r) or (r.status_code == 403 and path == Endpoints.Auth.ME):
            raise AuthError("not logged in: wrong credentials or expired session")
        try:
            body = r.json()
            if r.status_code == 200 and isinstance(body["data"], kind):
                return body["data"]
            message = str(body.get("message") or "")[:200]
        except (ValueError, KeyError, TypeError, AttributeError):
            message = "unreadable answer"
        raise PlatformError(self._redact(f"GET {path}: HTTP {r.status_code} {message}".rstrip()), _retry_after(r))

    async def _library(self, call):
        try:
            return await call
        except (NotAuthenticatedError, SessionExpiredError, UnauthorizedError) as e:
            raise AuthError(self._redact(str(e))) from None
        except Exception as e:
            cause = e.__cause__ if isinstance(e.__cause__, RateLimitError) else e
            raise PlatformError(self._redact(str(e)), getattr(cause, "retry_after", None)) from None

    def _redact(self, text: str) -> str:
        for secret in (self._token, self._password):
            if secret:
                text = text.replace(secret, "***")
        return re.sub(r"([?&]token=)[^&\s'\"]+", r"\1***", text)


# --- helpers ---------------------------------------------------------------------------------------------


def _quiet_loggers() -> None:
    """ctfbridge logs request bodies (passwords, flags) at DEBUG; httpx logs signed file URLs at INFO."""
    floors = {"ctfbridge": logging.INFO, "ctfdl": logging.INFO, "httpx": logging.WARNING, "httpcore": logging.WARNING}
    for name in [*floors, *logging.root.manager.loggerDict]:
        floor = floors.get(name.split(".")[0])
        logger = logging.getLogger(name) if floor else None
        if logger and logger.level < floor and (logger.level or name in floors):
            logger.setLevel(floor)


async def _no_post_replay(r: httpx.Response) -> None:
    """httpx re-sends the body on 307/308: a second submission, possibly to another host."""
    if r.request.method == "POST" and r.status_code in (307, 308):
        raise httpx.RemoteProtocolError("refusing to repeat a POST after a redirect", request=r.request)


async def _gather(calls) -> list:
    sem = asyncio.Semaphore(PARALLEL)

    async def limited(call):
        async with sem:
            return await call

    return await asyncio.gather(*(limited(c) for c in calls), return_exceptions=True)


def _field(listed, name: str):
    return listed.get(name) if isinstance(listed, dict) else getattr(listed, name, None)


def _key(listed):
    if isinstance(listed, dict):
        return {k: v for k, v in listed.items() if k not in VOLATILE}
    return listed.model_copy(update={"solved": None, "value": None})


def _origin(url: str) -> tuple:
    u = httpx.URL(url)
    return u.scheme, u.host, u.port


def _to_login(r: httpx.Response) -> bool:
    return r.is_redirect and urlsplit(r.headers.get("location", "")).path.rstrip("/").endswith("/login")


def _retry_after(r: httpx.Response) -> float | None:
    value = r.headers.get("retry-after", "")
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError):
        return None


def _is_login_page(tmp: str, name: str) -> bool:
    """A body served as text/html: a real .html attachment, or the platform's page instead of the file?"""
    with open(tmp, "rb") as f:
        head = f.read(65536).lower()
    if b"csrfnonce" in head:
        return True
    return not name.lower().endswith((".html", ".htm")) and head.lstrip().startswith((b"<!doctype html", b"<html"))


def _safe_filename(name: str) -> str:
    """Last path component only, without control characters, at most 200 bytes, suffix kept."""
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name.replace("\\", "/").rstrip("/").split("/")[-1])
    name = name.encode("utf-8", "replace").decode()
    if name in ("", ".", ".."):
        return "file"
    if len(name.encode()) > 200:
        suffix = PurePosixPath(name).suffix[:20]
        name = name.encode()[:200 - len(suffix.encode())].decode("utf-8", "ignore") + suffix
    return name


def _safe_title(title: str, fallback: str) -> str:
    """ctf-dl slugifies titles into folder names; an empty slug would yield an absolute path or a shared folder."""
    slug = slugify(title)
    if not slug:
        return fallback
    return title if len(slug) <= 100 else f"{slug[:80]} {fallback}"
