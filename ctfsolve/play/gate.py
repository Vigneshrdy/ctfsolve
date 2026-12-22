"""Submission gate: the only caller of platform.submit.

submission.status values: pending (about to be sent), unknown (sent, no readable answer), queued (known not
delivered), held (last attempt, waits for the operator), unproven (never printed by a command; not sent), wrong,
correct, already_solved (the challenge is solved; this flag was not confirmed).
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import inspect
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..verify import normalize
from .bus import Bus
from .db import DB
from .flags import CODE, body_of, derive_pattern, is_placeholder, mask
from .types import Platform, Status, Submit, SubmitResult

log = logging.getLogger(__name__)

COOLDOWNS = (0, 30, 120, 300)          # by number of wrong answers so far
DONE = (Submit.CORRECT.value, Submit.ALREADY.value)
UNCERTAIN = ("pending", Submit.UNKNOWN.value)
ABANDONED = "abandoned"                # no answer, and the operator chose to go on without it
MAX_UNKNOWN = 3
NO_ANSWER = "no answer to the last try, which may have used an attempt"
MAX_FLAG = 1000
MIN_BODY = 6
PIECE = 4                              # typed fragments at least this long count as typing the flag

_ANSI = re.compile(rb"\x1b\[[0-9;?]{0,32}[A-Za-z]")
_GLUE = re.compile(r"[\s'\"\\+,]")     # what a shell or script can put between the pieces of a typed string
_GLUE_B = re.compile(rb"[\s'\"\\+,]")
_HEX_GLUE = re.compile(rb"\\x|0x|[\s'\"+,:]")


@dataclass(frozen=True)
class GateResult:
    status: str    # correct | already_solved | wrong | duplicate | format | placeholder | no_evidence | needs_you |
    #                unknown | auth | invalid
    text: str      # what the model sees


def _typed(target: str, history: str) -> bool:
    """True if fragments typed in any commands so far cover the whole target."""
    if len(target) < PIECE:
        return target in history
    covered = [False] * len(target)
    for i in range(len(target) - PIECE + 1):
        if target[i:i + PIECE] in history:
            covered[i:i + PIECE] = [True] * PIECE
    return all(covered)


def _base64_core(data: bytes, before: int) -> bytes:
    """The characters that every base64 text holding `data` has, if `before` bytes (mod 3) precede it."""
    whole = base64.b64encode(b"\0" * before + data)
    return whole[(before * 8 + 5) // 6:(before + len(data)) * 8 // 6]


def _plain64(data: bytes) -> bytes:
    return _GLUE_B.sub(b"", data.replace(b"-", b"+").replace(b"_", b"/"))


def _plain_hex(data: bytes) -> bytes:
    return _HEX_GLUE.sub(b"", data).lower()


def _plain13(data: bytes) -> bytes:
    return _GLUE_B.sub(b"", codecs.encode(data.decode("latin-1"), "rot13").encode("latin-1"))


def _typed_encoded(cmd: str, text: str, shown: list[bytes]) -> bool:
    """True if a command holds the text as base64, hex or rot13 that the challenge had not shown before."""
    raw, target = cmd.encode(), text.encode()
    forms = [(_plain64, _plain64(_base64_core(target, n))) for n in range(3)]
    forms += [(_plain_hex, target.hex().encode())]
    if any(c.isalpha() for c in text):
        forms += [(_plain13, _GLUE_B.sub(b"", target))]
    return any(form in plain(raw) and not any(form in plain(s) for s in shown) for plain, form in forms)


def has_evidence(runs, flag: str, description: str = "", triaged: bool = False) -> bool:
    """True if a command printed the flag without it having been typed first.

    `runs` is ordered by n, the order in which they started. An output is judged against every command that had
    started by the time it was complete. Once the flag or its body was typed, output holding the flag counts only if
    the body had already come out of the challenge before anything typed it. This catches guesses, also encoded ones,
    not a model that sets out to compute one: where a flag came from cannot be proven from commands and output alone.
    Triage prints whatever resembles a flag, so its output counts only if it proposed this one (`triaged`).
    """
    body = body_of(flag)
    long_body = len(body) >= MIN_BODY
    needle, body_bytes = flag.encode(), body.encode()
    typed_as = _GLUE.sub("", body if long_body else flag)
    typed = body_seen = False
    history, started, shown = "", list(runs), [description.encode()]
    for r in sorted((r for r in started if r["seen"] is not None), key=lambda r: (r["seen"], r["n"])):
        while started and started[0]["n"] <= r["seen"]:
            cmd = started.pop(0)["cmd"]
            history += "\0" + _GLUE.sub("", cmd)
            typed = typed or _typed_encoded(cmd, body if long_body else flag, shown)
        typed = typed or _typed(typed_as, history)
        try:
            out = _ANSI.sub(b"", Path(r["evidence"]).read_bytes())
        except OSError:
            continue
        shown.append(out)
        if r["stage"] == 0 and not triaged:
            continue
        if needle in out and (not typed or body_seen):
            return True
        if long_body and not typed and body_bytes in out:
            body_seen = True
    return False


def _from_triage(runs, flag: str) -> bool:
    return any(flag.encode() in Path(r["evidence"]).read_bytes() for r in runs
               if r["stage"] == 0 and Path(r["evidence"]).is_file())


class Gate:
    def __init__(self, db: DB, platform: Platform, bus: Bus, clock=time.time, sleep=asyncio.sleep):
        self.db, self.platform, self.bus, self.clock, self.sleep = db, platform, bus, clock, sleep
        self._chal_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._queue = asyncio.Lock()
        self._callbacks: list[Callable] = []
        self._solves: list[tuple[str, str, str]] = []      # confirmed, callbacks not run yet

    def on_solved(self, fn: Callable) -> None:
        """fn(cid, flag, source), plain or async; flag and source are empty if none of ours was confirmed. Runs after
        the locks are released, so it may be slow."""
        self._callbacks.append(fn)

    async def submit(self, cid: str, raw: str, *, source: str, manual: bool = False,
                     checked: bool = False) -> GateResult:
        """`manual`: the operator decided to send it. `checked`: it passed the checks before an interruption."""
        flag = normalize(raw)
        chal = self.db.chal(cid)
        if chal is None or not flag or len(flag) > MAX_FLAG or not flag.isprintable():
            return GateResult("invalid", "Not a usable flag. Submit exactly one flag string.")
        if is_placeholder(flag):
            return self._reject(cid, flag, "placeholder",
                                "That is a placeholder, not the real flag. Keep solving; do not submit it again.")
        if not (manual or checked):
            stored = self.db.state(cid)["flag_re"]
            pattern = re.compile(stored) if stored else derive_pattern("", chal)
            if not pattern.fullmatch(flag):
                return self._reject(cid, flag, "format",
                                    "Does not match the flag format; not sent. Submit the complete flag with its prefix.")
            if flag in chal.description:
                self._propose(cid, flag, source)
                return self._reject(cid, flag, "no_evidence", "Not sent: the description shows this flag as an example. "
                                    "Find the real one.")
            runs = self.db.runs(cid)
            if CODE.search(flag) and await asyncio.to_thread(_from_triage, runs, flag):
                self._propose(cid, flag, source)
                return self._reject(cid, flag, "no_evidence", "Not sent: this looks like a piece of source code. "
                                    "Find out what the program prints or checks.")
            if not await asyncio.to_thread(has_evidence, runs, flag, chal.description,
                                           flag in self.db.get(f"candidates:{cid}", [])):
                self._propose(cid, flag, source)
                return self._reject(cid, flag, "no_evidence", "Not sent: you typed this flag; no command derived it. "
                                    "Have a script compute and print it from the challenge data, then submit.")
        async with self._chal_locks[cid]:
            result = await self._locked(cid, flag, source, manual)
        while self._solves:
            await self._notify(*self._solves.pop())
        return result

    async def _locked(self, cid: str, flag: str, source: str, manual: bool) -> GateResult:
        if done := await self._settled(cid, flag, source, manual):
            return done
        wait = min(self.db.get(f"gate:cooldown:{cid}", 0) - self.clock(), COOLDOWNS[-1])
        if wait > 0:
            self.bus.emit("log", cid, text=f"submission of {mask(flag)} waits {wait:.0f}s after a wrong answer")
            await self.sleep(wait)
        async with self._queue:
            return await self._send(cid, flag, source, manual)

    async def _settled(self, cid: str, flag: str, source: str, manual: bool) -> GateResult | None:
        """An answer that needs no submission, or None."""
        rows = self.db.submissions(cid)
        solved = self.db.state(cid)["status"] == Status.SOLVED.value
        for r in rows:
            if r["status"] in DONE and not solved:       # stopped between the answer and the status update
                return await self._solved(cid, r["flag"], r["source"], r["status"])
        if solved:
            return GateResult(Submit.ALREADY.value, "Already solved. Stop working on this challenge.")
        prior = self.db.submission(cid, flag)
        if prior and prior["status"] == Submit.WRONG.value:
            return GateResult("duplicate", "Already rejected as wrong; not sent again. Look for a different flag.")
        uncertain = [r for r in rows if r["status"] in UNCERTAIN]
        if uncertain:
            state = await self.is_solved(cid)
            if state:
                return await self._solved(cid, uncertain[-1]["flag"], uncertain[-1]["source"], Submit.ALREADY.value)
            if state is None:
                return self._unknown(cid, flag)
        if (uncertain or prior and prior["status"] == ABANDONED) and self.db.chal(cid).max_attempts and not manual:
            return self._hold(cid, flag, source, NO_ANSWER, "send it with f")
        return None

    async def _send(self, cid: str, flag: str, source: str, manual: bool) -> GateResult:
        """Runs under the queue lock: pauses and rate limits are account-wide, so they hold every challenge."""
        used_key = f"gate:used:{cid}"
        unknowns = delays = 0
        reconnected = paused = False
        while True:
            if self.db.state(cid)["status"] == Status.SOLVED.value:
                return GateResult(Submit.ALREADY.value, "Already solved. Stop working on this challenge.")
            chal = self.db.chal(cid)
            # The platform's counter lags behind ours between polls and includes teammates; trust the higher one.
            used = max(self.db.get(used_key, 0), chal.attempts)
            # Read before every request: the organizers can change the limit. If this fails for a challenge without one,
            # the request goes out: a platform that hides the details refuses the submission as well.
            now, limit = await self._attempts(cid)
            if limit := chal.max_attempts if limit is None else limit:
                used = max(used, now or 0)
                left = "unknown number of" if now is None else max(limit - used, 0)
                if now is None or left <= 1:        # the last one is never used from here, not even by hand
                    return self._hold(cid, flag, source, f"{left} attempt(s) left", "enter it on the platform")

            # Durable before sending: a crash from here on leaves a row that forces a solved check.
            self.db.put(used_key, used + 1)
            self.db.put_submission(cid, flag, "pending", source)
            res = await self._call(cid, flag)
            if paused and res.status is not Submit.PAUSED:
                paused = False
                self.bus.emit("notice", level="info", text="Submissions resumed.")

            if res.status in (Submit.CORRECT, Submit.ALREADY):
                return await self._solved(cid, flag, source, res.status.value)

            if res.status is Submit.WRONG:
                wrong = 1 + sum(r["status"] == Submit.WRONG.value for r in self.db.submissions(cid))
                wait = COOLDOWNS[min(wrong, len(COOLDOWNS) - 1)]
                self.db.put(f"gate:cooldown:{cid}", self.clock() + wait)
                self.db.put_submission(cid, flag, Submit.WRONG.value, source)
                self._emit(cid, flag, Submit.WRONG.value)
                return GateResult(Submit.WRONG.value, "Wrong flag. Do not resend it; recheck your work and find a "
                                  f"different one. The next submit waits {wait}s.")

            if res.status is Submit.UNKNOWN:
                self.db.put_submission(cid, flag, Submit.UNKNOWN.value, source)
                state = None
                while unknowns < MAX_UNKNOWN and state is None:
                    await self.sleep(5 * 2 ** unknowns)
                    unknowns += 1
                    state = await self.is_solved(cid)
                if state:
                    return await self._solved(cid, flag, source, Submit.ALREADY.value)
                if limit:                           # it may have used one; only the operator risks another
                    return self._hold(cid, flag, source, NO_ANSWER, "send it with f")
                if state is None or unknowns >= MAX_UNKNOWN:
                    return self._unknown(cid, flag)
                continue

            # Not delivered: neither an attempt nor a wrong answer.
            self.db.put(used_key, used)
            self.db.put_submission(cid, flag, "queued", source)
            if res.status is Submit.AUTH:
                if not reconnected:
                    reconnected = True
                    if await self._reconnect():
                        continue
                self._emit(cid, flag, Submit.AUTH.value)
                self.bus.emit("notice", level="error", text="Platform login expired; log in again to submit flags.")
                return GateResult(Submit.AUTH.value, "Not sent: the platform login expired and the operator was told. "
                                  "The flag is saved. Stop here.")
            if res.status is Submit.RATE_LIMITED:
                delay = min(max(res.retry_after or 10 * 2 ** min(delays, 5), 1), 3600)
                text = f"Platform rate limit; submissions wait {delay:.0f}s."
            else:
                paused = True
                delay = min(30 * 2 ** min(delays, 4), 300)
                text = f"Event paused or closed; submissions are held, next try in {delay:.0f}s."
            delays += 1
            self.bus.emit("notice", level="warning", text=text)
            await self.sleep(delay)

    # platform calls that must not raise ---------------------------------------
    async def _call(self, cid: str, flag: str) -> SubmitResult:
        try:
            return await self.platform.submit(cid, flag)
        except Exception as e:            # type only: the message may quote the request
            log.warning("submit for %s failed: %s", cid, type(e).__name__)
            return SubmitResult(Submit.UNKNOWN)

    async def is_solved(self, cid: str) -> bool | None:
        try:
            return await self.platform.is_solved(cid)
        except Exception as e:
            log.warning("solved check for %s failed: %s", cid, type(e).__name__)
            return None

    async def _attempts(self, cid: str) -> tuple[int | None, int | None]:
        """Attempts used and allowed according to the platform right now, None if it does not say. CTFd cannot reserve
        one, so a teammate who submits between this answer and our request can still make ours the last."""
        try:
            return await self.platform.attempts(cid)
        except Exception as e:
            log.warning("attempts of %s not available: %s", cid, type(e).__name__)
            return None, None

    async def _reconnect(self) -> bool:
        try:
            await self.platform.connect()
            return True
        except Exception as e:
            log.warning("reconnect failed: %s", type(e).__name__)
            return False

    # outcomes -------------------------------------------------------------------
    def _emit(self, cid: str, flag: str, status: str) -> None:
        self.bus.emit("submit", cid, status=status, masked=mask(flag))

    def _propose(self, cid: str, flag: str, source: str) -> None:
        """Keep a flag that was not sent: the operator can still send it by hand."""
        if self.db.submission(cid, flag) is None:
            self.db.put_submission(cid, flag, "unproven", source)

    def _reject(self, cid: str, flag: str, status: str, text: str) -> GateResult:
        self._emit(cid, flag, status)
        return GateResult(status, text)

    def _unknown(self, cid: str, flag: str) -> GateResult:
        return self._reject(cid, flag, Submit.UNKNOWN.value,
                            "The platform did not answer clearly; the result is unknown. Submit the same flag again later.")

    def _hold(self, cid: str, flag: str, source: str, why: str, how: str) -> GateResult:
        prior = self.db.submission(cid, flag)
        if prior is None or prior["status"] not in (*UNCERTAIN, ABANDONED):      # an uncertain row must keep forcing the solved check
            self.db.put_submission(cid, flag, "held", source)
        reason = f"{why}; candidate {mask(flag)} not sent, {how}"
        self.db.set(cid, status=Status.NEEDS_YOU, reason=reason)
        self.bus.emit("chal", cid, status=Status.NEEDS_YOU.value, reason=reason)
        return self._reject(cid, flag, Status.NEEDS_YOU.value,
                            "Not sent: attempts are limited. The operator will decide. Stop here.")

    async def _solved(self, cid: str, flag: str, source: str, status: str) -> GateResult:
        with self.db.atomic():
            self.db.put_submission(cid, flag, status, source)
            self.db.set(cid, status=Status.SOLVED, reason="")
        self._emit(cid, flag, status)
        # already_solved says nothing about this flag: a teammate may have solved it with another one
        by = source if status == Submit.CORRECT.value else ""
        self.bus.emit("solved", cid, by=by, model=by, points=self.db.chal(cid).points)
        self._solves.append((cid, flag if by else "", by))
        return GateResult(status, "Correct. The challenge is solved. Stop now.")

    async def _notify(self, cid: str, flag: str, source: str) -> None:
        for fn in self._callbacks:
            try:
                out = fn(cid, flag, source)
                if inspect.isawaitable(out):
                    await out
            except Exception as e:
                log.warning("on_solved callback failed: %s", type(e).__name__)
