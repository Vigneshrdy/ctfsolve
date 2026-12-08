"""Platform adapters. Network access is limited to explicitly allowlisted lab hosts."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Protocol


class AdapterError(RuntimeError):
    pass


class PlatformAdapter(Protocol):
    def list_challenges(self) -> list[dict]: ...

    def submit(self, challenge_id: str, flag: str) -> str: ...


class FakeAdapter:
    """In-memory platform for tests and offline runs. Returns the same statuses as CTFd."""

    def __init__(self, answers: dict[str, str]):
        self.answers = dict(answers)
        self.solved: set[str] = set()
        self.submissions: list[tuple[str, str]] = []

    def list_challenges(self) -> list[dict]:
        return [{"id": cid} for cid in self.answers]

    def submit(self, challenge_id: str, flag: str) -> str:
        self.submissions.append((challenge_id, flag))
        if self.answers.get(challenge_id) != flag:
            return "incorrect"
        if challenge_id in self.solved:
            return "already_solved"
        self.solved.add(challenge_id)
        return "correct"


class CTFdAdapter:
    """CTFd REST API v1 (token auth). Field shapes follow CTFd's public API; verify against your lab instance."""

    def __init__(self, base_url: str, token: str, allowed_hosts: tuple[str, ...], timeout: float = 20.0):
        host = urllib.parse.urlsplit(base_url).hostname or ""
        if host not in allowed_hosts:
            raise AdapterError(f"host {host!r} is not in the lab allowlist {allowed_hosts}")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        # CTFd applies token auth only when the request declares JSON, even on GET.
        req = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Authorization": f"Token {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except Exception as e:  # network, HTTP or JSON failure: surface as one error type
            raise AdapterError(f"{method} {path} failed: {e}") from e

    def list_challenges(self) -> list[dict]:
        return self._request("GET", "/api/v1/challenges").get("data", [])

    def submit(self, challenge_id: str, flag: str) -> str:
        resp = self._request("POST", "/api/v1/challenges/attempt",
                             {"challenge_id": int(challenge_id), "submission": flag})
        status = resp.get("data", {}).get("status")
        if status not in ("correct", "incorrect", "already_solved"):
            return "unknown"
        return status
