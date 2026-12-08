"""Local execution audit: one JSONL record per sandbox command, written under the git-ignored work dir.

Commands are redacted before they are written: secret-looking assignments, bearer headers and
flag-shaped strings are masked. Full stdout is never logged; the solver's blob store keeps it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

MAX_CMD_CHARS = 400
_SECRET_ASSIGN = re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASS|CRED|APIKEY|API_KEY|KEY)[A-Z0-9_]*)=\S+")
_BEARER = re.compile(r"(?i)(authorization:\s*bearer\s+|x-api-key:\s*)\S+")
_FLAG = re.compile(r"[A-Za-z0-9_]+\{[^{}\s]+\}")


def redact(text: str) -> str:
    text = _SECRET_ASSIGN.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)}<redacted>", text)
    return _FLAG.sub("<flag-shaped>", text)


def reason_for(exit_code: int, timed_out: bool, truncated: bool) -> str:
    if timed_out:
        return "timeout"
    if truncated:
        return "output_capped"
    if exit_code == 0:
        return "ok"
    if exit_code == 127:
        return "command_not_found"
    return "nonzero_exit"


class AuditLog:
    def __init__(self, path: Path, cid: str):
        self.path = Path(path)
        self.cid = cid
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, rec: dict) -> None:
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")

    def exec_record(self, cmd: str, *, started: datetime, duration_s: float, exit_code: int | None,
                    timed_out: bool, truncated: bool, reason: str) -> None:
        self._write({
            "event": "exec", "cid": self.cid,
            "ts": started.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
            "duration_ms": round(duration_s * 1000),
            "exit_code": exit_code, "timed_out": timed_out, "truncated": truncated,
            "reason": reason,
            "cmd_sha": hashlib.sha256(cmd.encode()).hexdigest()[:16],
            "cmd": redact(cmd)[:MAX_CMD_CHARS],
        })

    def run_end(self, status: str, detail: str) -> None:
        self._write({
            "event": "run_end", "cid": self.cid,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "status": status, "detail": redact(detail)[:MAX_CMD_CHARS],
        })


def now() -> datetime:
    return datetime.now(timezone.utc)
