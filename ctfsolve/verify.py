"""Flag verification: local format and placeholder checks, dedupe, cooldown, platform as oracle.

A flag counts as solved only when the platform says correct / already_solved.
Only then is a line appended to flags.jsonl (single writer, file lock).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .store import Store

CORRECT = ("correct", "already_solved")
COOLDOWNS = (0, 30, 120, 300, 600)  # seconds before the next submit, by wrong-count. Schedule adapted from verialabs/ctf-agent (MIT); see NOTICE.md
PLACEHOLDER = re.compile(r"\S+\{(flag|placeholder|example|test|xxx|redacted)\}", re.IGNORECASE)


@dataclass(frozen=True)
class Verdict:
    status: str          # correct | already_solved | incorrect | unknown | format_reject | placeholder | duplicate | cooldown
    flag: str | None
    reason: str = ""


def normalize(raw: str) -> str:
    return raw.strip().strip("`'\"").strip()


def flag_sha(flag: str) -> str:
    return hashlib.sha256(flag.encode()).hexdigest()


class Verifier:
    def __init__(self, store: Store, adapter, flag_re: re.Pattern, out_dir: Path,
                 clock=time.time):
        self.store = store
        self.adapter = adapter
        self.flag_re = flag_re
        self.out_dir = Path(out_dir)
        self.clock = clock

    def submit(self, cid: str, raw: str, platform_id: str | None = None) -> Verdict:
        flag = normalize(raw)
        if not self.flag_re.fullmatch(flag):
            return Verdict("format_reject", None, "does not match the flag format")
        if PLACEHOLDER.fullmatch(flag):
            return Verdict("placeholder", None, "placeholder value, not a flag")
        sha = flag_sha(flag)
        prior = self.store.submission_status(cid, sha)
        if prior is not None:
            return Verdict(prior, flag if prior in CORRECT else None, "already submitted; not re-sent")

        wrong = self.store.wrong_count(cid)
        if wrong:
            wait = COOLDOWNS[min(wrong, len(COOLDOWNS) - 1)]
            remaining = self.store.last_submit_ts(cid) + wait - self.clock()
            if remaining > 0:
                return Verdict("cooldown", None, f"wait {remaining:.0f}s before the next submission")

        status = self.adapter.submit(platform_id or cid, flag)
        self.store.submission_put(cid, sha, status)
        if status in CORRECT:
            self._record_flag(cid, flag, sha, status)
            self.store.set_status(cid, "solved")
            return Verdict(status, flag)
        return Verdict(status, None)

    def _record_flag(self, cid: str, flag: str, sha: str, status: str) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "challenge": cid,
            "flag": flag,
            "flag_sha256": sha,
            "proof": f"platform status: {status}",
            "confidence": "OBSERVED",
            "method": "platform-verified",
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        path = self.out_dir / "flags.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)   # plaintext flags: owner-only
        os.fchmod(fd, 0o600)   # also tightens a pre-existing wider mode
        with os.fdopen(fd, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(line + "\n")
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
