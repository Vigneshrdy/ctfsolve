"""Submission gate: the only caller of platform.submit.

submission.status values: pending (about to be sent), unknown (sent, no readable answer), queued (known not
delivered), held (last attempt, waits for the operator), unproven (never printed by a command; not sent), wrong,
correct, already_solved (the challenge is solved; this flag was not confirmed).
"""

from __future__ import annotations

import asyncio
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
from .flags import body_of, derive_pattern, is_placeholder, mask
from .types import Platform, Status, Submit, SubmitResult

log = logging.getLogger(__name__)

COOLDOWNS = (0, 30, 120, 300)          # by number of wrong answers so far
DONE = (Submit.CORRECT.value, Submit.ALREADY.value)
UNCERTAIN = ("pending", Submit.UNKNOWN.value)
MAX_UNKNOWN = 3
MAX_FLAG = 1000
MIN_BODY = 6
PIECE = 4                              # typed fragments at least this long count as typing the flag

_ANSI = re.compile(rb"\x1b\[[0-9;?]{0,32}[A-Za-z]")
_GLUE = re.compile(r"[\s'\"\\+,]")     # what a shell or script can put between the pieces of a typed string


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


def has_evidence(runs, flag: str) -> bool:
    """True if a command printed the flag without it having been typed first.

    `runs` is ordered by n. Once the flag or its body was typed, output holding the flag counts only if the body had
    already come out of the challenge before anything typed it. This catches guesses, not a model that sets out to
    encode one: where a flag came from cannot be proven from commands and output alone.
    """
    body = body_of(flag)
    long_body = len(body) >= MIN_BODY
    needle, body_bytes = flag.encode(), body.encode()
    typed_as = _GLUE.sub("", body if long_body else flag)
    typed = body_seen = False
    history = ""
    for r in runs:
        history += "\0" + _GLUE.sub("", r["cmd"])
        typed = typed or _typed(typed_as, history)
        try:
            out = _ANSI.sub(b"", Path(r["evidence"]).read_bytes())
        except OSError:
            continue
        if needle in out and (not typed or body_seen):
            return True
        if long_body and not typed and body_bytes in out:
            body_seen = True
    return False


class Gate:
    def __init__(self, db: DB, platform: Platform, bus: Bus, clock=time.time, sleep=asyncio.sleep):
        self.db, self.platform, self.bus, self.clock, self.sleep = db, platform, bus, clock, sleep
        self._chal_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._queue = asyncio.Lock()
        self._callbacks: list[Callable] = []
        self._solves: list[tuple[str, str, str]] = []      # confirmed, callbacks not run yet

    def on_solved(self, fn: Callable) -> None:
        """fn(cid, flag, source), plain or async. Runs after the locks are released, so it may be slow."""
        self._callbacks.append(fn)

    async def submit(self, cid: str, raw: str, *, source: str, manual: bool = False) -> GateResult:
        flag = normalize(raw)
        chal = self.db.chal(cid)
        if chal is None or not flag or len(flag) > MAX_FLAG or not flag.isprintable():
            return GateResult("invalid", "Not a usable flag. Submit exactly one flag string.")
        if is_placeholder(flag):
            return self._reject(cid, flag, "placeholder",
                                "That is a placeholder, not the real flag. Keep solving; do not submit it again.")
        if not manual:
            stored = self.db.state(cid)["flag_re"]
            pattern = re.compile(stored) if stored else derive_pattern("", chal)
            if not pattern.fullmatch(flag):
                return self._reject(cid, flag, "format",
                                    "Does not match the flag format; not sent. Submit the complete flag with its prefix.")
            if flag in chal.description:
                self._propose(cid, flag, source)
                return self._reject(cid, flag, "no_evidence", "Not sent: the description shows this flag as an example. "
                                    "Find the real one.")
            if not await asyncio.to_thread(has_evidence, self.db.runs(cid), flag):
                self._propose(cid, flag, source)
                return self._reject(cid, flag, "no_evidence", "Not sent: you typed this flag; no command derived it. "
                                    "Have a script compute and print it from the challenge data, then submit.")
        async with self._chal_locks[cid]:
            result = await self._locked(cid, flag, source)
        while self._solves:
            await self._notify(*self._solves.pop())
        return result

    async def _locked(self, cid: str, flag: str, source: str) -> GateResult:
        if done := await self._settled(cid, flag, source):
            return done
        wait = min(self.db.get(f"gate:cooldown:{cid}", 0) - self.clock(), COOLDOWNS[-1])
        if wait > 0:
            self.bus.emit("log", cid, text=f"submission of {mask(flag)} waits {wait:.0f}s after a wrong answer")
            await self.sleep(wait)
        async with self._queue:
            return await self._send(cid, flag, source)

    async def _settled(self, cid: str, flag: str, source: str) -> GateResult | None:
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
        return None

    async def _send(self, cid: str, flag: str, source: str) -> GateResult:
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
            if chal.max_attempts:
                used = max(used, await self._attempts(cid))
            if chal.max_attempts and chal.max_attempts - used <= 1:
                return self._hold(cid, flag, source, chal.max_attempts - used)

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

    async def _attempts(self, cid: str) -> int:
        """Attempts used according to the platform right now. CTFd cannot reserve one, so a teammate who submits in the
        moment between this answer and our request can still make ours the last."""
        try:
            return await self.platform.attempts(cid) or 0
        except Exception as e:
            log.warning("attempts of %s not available: %s", cid, type(e).__name__)
            return 0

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

    def _hold(self, cid: str, flag: str, source: str, left: int) -> GateResult:
        prior = self.db.submission(cid, flag)
        if prior is None or prior["status"] not in UNCERTAIN:      # an uncertain row must keep forcing the solved check
            self.db.put_submission(cid, flag, "held", source)
        reason = f"{max(left, 0)} attempt(s) left; candidate {mask(flag)} not sent"
        self.db.set(cid, status=Status.NEEDS_YOU, reason=reason)
        self.bus.emit("chal", cid, status=Status.NEEDS_YOU.value, reason=reason)
        return self._reject(cid, flag, Status.NEEDS_YOU.value,
                            "Not sent: it would use the last attempt. The operator will decide. Stop here.")

    async def _solved(self, cid: str, flag: str, source: str, status: str) -> GateResult:
        self.db.put_submission(cid, flag, status, source)
        self.db.set(cid, status=Status.SOLVED, reason="")
        self._emit(cid, flag, status)
        # already_solved says nothing about this flag: a teammate may have solved it with another one
        by = source if status == Submit.CORRECT.value else ""
        self.bus.emit("solved", cid, by=by, model=by, points=self.db.chal(cid).points)
        self._solves.append((cid, flag, source))
        return GateResult(status, "Correct. The challenge is solved. Stop now.")

    async def _notify(self, cid: str, flag: str, source: str) -> None:
        for fn in self._callbacks:
            try:
                out = fn(cid, flag, source)
                if inspect.isawaitable(out):
                    await out
            except Exception as e:
                log.warning("on_solved callback failed: %s", type(e).__name__)
