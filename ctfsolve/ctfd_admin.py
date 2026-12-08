"""Minimal CTFd REST client for publishing imported challenges. Local hosts only (same allowlist rule as the solver).

Mirrors lab/ctfd/seed.py's request shape: CTFd applies token auth only when the request is JSON, even for GET.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import uuid
from pathlib import Path
from urllib import request

from .adapter import AdapterError


class CTFdAdmin:
    def __init__(self, base_url: str, token: str, allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost"),
                 timeout: float = 30.0):
        host = urllib.parse.urlsplit(base_url).hostname or ""
        if host not in allowed_hosts:
            raise AdapterError(f"host {host!r} is not in the local allowlist {allowed_hosts}")
        self.base = base_url.rstrip("/")
        self._auth = {"Authorization": f"Token {token}"}
        self.timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None, raw: bytes | None = None,
              content_type: str = "application/json") -> dict:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = request.Request(self.base + path, data=data, method=method,
                              headers={**self._auth, "Content-Type": content_type})
        try:
            with request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"{}")
        except Exception as e:
            raise AdapterError(f"{method} {path} failed: {e}") from e

    def challenges(self) -> dict[int, dict]:
        out: dict[int, dict] = {}
        page = 1
        while True:
            body = self._call("GET", f"/api/v1/challenges?page={page}&per_page=100")
            for c in body.get("data", []):
                out[c["id"]] = c
            pages = body.get("meta", {}).get("pagination", {}).get("pages", 1)
            if page >= pages:
                return out
            page += 1

    def challenge(self, challenge_id: int) -> dict:
        """Detail view. The list endpoint omits description, so stale-text checks need this."""
        return self._call("GET", f"/api/v1/challenges/{challenge_id}")["data"]

    def create(self, *, name: str, category: str, description: str, value: int, visible: bool) -> int:
        body = {"name": name, "category": category, "description": description, "value": value,
                "state": "visible" if visible else "hidden", "type": "standard"}
        return self._call("POST", "/api/v1/challenges", body)["data"]["id"]

    def update_challenge(self, challenge_id: int, **fields) -> None:
        self._call("PATCH", f"/api/v1/challenges/{challenge_id}", fields)

    def add_static_flag(self, challenge_id: int, flag: str) -> None:
        self._call("POST", "/api/v1/flags", {"challenge_id": challenge_id, "type": "static",
                                              "content": flag, "data": ""})

    def upload(self, challenge_id: int, path: Path) -> None:
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in (("challenge_id", str(challenge_id)), ("type", "challenge")):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                      f'filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
                     + path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        self._call("POST", "/api/v1/files", raw=b"".join(parts),
                   content_type=f"multipart/form-data; boundary={boundary}")

    def submit(self, challenge_id: int, flag: str, backoff_s: float = 12.0, tries: int = 30) -> str:
        """Submit a flag. CTFd rate-limits attempts (HTTP 429); back off and retry rather than fail."""
        for attempt in range(tries):
            try:
                resp = self._call("POST", "/api/v1/challenges/attempt",
                                  {"challenge_id": challenge_id, "submission": flag})
                return resp.get("data", {}).get("status", "unknown")
            except AdapterError as e:
                if "429" not in str(e) or attempt == tries - 1:
                    raise
                time.sleep(backoff_s)
        return "unknown"

    def delete(self, challenge_id: int) -> None:
        self._call("DELETE", f"/api/v1/challenges/{challenge_id}")
