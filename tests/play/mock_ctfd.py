"""A small in-process CTFd for tests: stdlib only, one thread per request, listens on 127.0.0.1.

    with MockCTFd() as ctfd:
        cid = ctfd.add_challenge("Baby RSA", category="crypto", value=100, flag="flag{x}", files={"out.txt": b"n=1"})
        CTFPlatform(ctfd.url, token=ctfd.token)             # or username=ctfd.username, password=ctfd.password

Content (callable at any time, also while a client is running):
    add_challenge(name, *, category, value, flag, description, connection_info, files, hints, max_attempts,
                  tags, type, state) -> int id
        files: {name: bytes}. The name goes into the URL percent-encoded, so "../x" arrives as a hostile name.
        hints: list of {"cost": int, "content": str, "unlocked": bool}. Content is served only if unlocked.
    add_hint(cid, content="", cost=0, unlocked=False) -> int id
    add_file(cid, name, data) -> str URL path            (same name again = the organisers replaced the file)
    add_file_url(cid, url)                               (any URL, for example on another host)
    solve_by_teammate(cid)                               (challenge shows as solved; submissions say already_solved)
    challenges: {id: dict}                               (edit entries directly for anything else)

Switches (plain attributes, change at any time):
    rate_limit = N            the next N submissions answer 429 and are not judged
    retry_after = "7"         Retry-After header of those answers; None = no header
    paused = True             submissions answer 403 with status "paused"
    attempt_delay = seconds   sleep before answering a submission; it is recorded and judged first
    attempt_raw = (status, content_type, body, headers)   answer submissions with exactly this
    files_need_login = True   ignore signed file URLs: without a login the file is the HTML login page
    list_status = 403 / 500   answer the challenge list with this status; None = normal
    redirects = {path: url}   answer GET on this path with a 302 to url
    max_attempts              per challenge, see add_challenge; exhausted = 403 with status "incorrect", as in CTFd

Records:
    attempts: [{"challenge_id", "submission", "status", "auth"}] every submission received, in order
    requests: [(method, path without query, headers dict)] every request
    unlocks:  [path] every request that touches /api/v1/hints or /api/v1/unlocks (should stay empty)
    count(method, path_prefix) -> int

Logins: `token` (Authorization: Token ...; needs Content-Type application/json like CTFd) or `username` and `password`
through the /login form with its csrfNonce. expire_sessions() logs every form session out; set `token` to revoke it.
"""

from __future__ import annotations

import itertools
import json
import re
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit


class MockCTFd:
    def __init__(self, *, token="ctfd_mock_token_5f1d", username="player", password="mock-Passw0rd-77", host="127.0.0.1"):
        self.token, self.username, self.password = token, username, password
        self.challenges: dict[int, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.attempts: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []
        self.unlocks: list[str] = []
        self.sessions: dict[str, dict] = {}
        self.redirects: dict[str, str] = {}
        self.rate_limit = 0
        self.retry_after: str | None = "7"
        self.paused = False
        self.attempt_delay = 0.0
        self.attempt_raw: tuple | None = None
        self.files_need_login = False
        self.list_status: int | None = None
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        handler = type("Handler", (_Handler,), {"mock": self})
        self._server = ThreadingHTTPServer((host, 0), handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self.url = f"http://{host}:{self._server.server_port}"

    def __enter__(self) -> MockCTFd:
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def add_challenge(self, name, *, category="misc", value=100, flag="flag{mock}", description="", connection_info=None,
                      files=None, hints=(), max_attempts=0, tags=(), type="standard", state="visible") -> int:
        cid = next(self._ids)
        chal = {"id": cid, "name": name, "category": category, "value": value, "flag": flag, "type": type,
                "description": description, "connection_info": connection_info, "max_attempts": max_attempts,
                "tags": list(tags), "state": state, "files": [], "hints": [], "solves": 0, "solved": False, "tries": 0}
        with self._lock:
            for fname, data in (files or {}).items():
                self._store_file(chal, fname, data)
            for hint in hints:
                chal["hints"].append({"id": next(self._ids), "cost": 0, "content": "", "unlocked": False, **hint})
            self.challenges[cid] = chal
        return cid

    def add_hint(self, cid, content="", cost=0, unlocked=False) -> int:
        hint = {"id": next(self._ids), "cost": cost, "content": content, "unlocked": unlocked}
        self.challenges[cid]["hints"].append(hint)
        return hint["id"]

    def add_file(self, cid, name, data: bytes) -> str:
        with self._lock:
            chal = self.challenges[cid]
            chal["files"] = [f for f in chal["files"] if not f.endswith("/" + quote(name, safe=""))]
            return self._store_file(chal, name, data)

    def add_file_url(self, cid, url: str) -> None:
        self.challenges[cid]["files"].append(url)

    def _store_file(self, chal, name, data) -> str:
        path = f"/files/{secrets.token_hex(16)}/{quote(name, safe='')}"
        self.blobs[path] = data
        chal["files"].append(path)
        return path

    def solve_by_teammate(self, cid) -> None:
        self.challenges[cid].update(solved=True, solves=self.challenges[cid]["solves"] + 1)

    def expire_sessions(self) -> None:
        self.sessions.clear()

    def count(self, method: str, prefix: str) -> int:
        return sum(m == method and p.startswith(prefix) for m, p, _ in self.requests)

    def judge(self, body: dict) -> tuple[int, dict, dict]:
        """(HTTP status, CTFd `data`, headers) for one submission."""
        chal = self.challenges.get(int(body.get("challenge_id") or 0))
        if self.paused:
            return 403, {"status": "paused", "message": "Mock CTF is paused"}, {}
        if self.rate_limit > 0:
            self.rate_limit -= 1
            return (429, {"status": "ratelimited", "message": "You're submitting flags too fast. Slow down."},
                    {"Retry-After": self.retry_after} if self.retry_after is not None else {})
        if chal is None:
            return 404, {}, {}
        if chal["solved"]:
            return 200, {"status": "already_solved", "message": "You or your teammate already solved this"}, {}
        if chal["max_attempts"] and chal["tries"] >= chal["max_attempts"]:
            return 403, {"status": "incorrect", "message": "You have 0 tries remaining"}, {}
        if body.get("submission") == chal["flag"]:
            chal.update(solved=True, solves=chal["solves"] + 1)
            return 200, {"status": "correct", "message": "Correct"}, {}
        chal["tries"] += 1
        return 200, {"status": "incorrect", "message": "Incorrect"}, {}


class _Handler(BaseHTTPRequestHandler):
    mock: MockCTFd
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except ConnectionResetError:   # client closed with an answer unread
            pass

    def _send(self, status, body, ctype="application/json", headers=None):
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):   # client gave up, as in the timeout tests
            self.close_connection = True

    def _page(self, title, headers=None, extra=""):
        nonce = (self.session or {}).get("nonce", "0" * 64)
        self._send(200, f"""<!DOCTYPE html><html><head><title>{title}</title><script type="text/javascript">
            window.init = {{ 'csrfNonce': "{nonce}" }}</script></head><body>{extra}
            <a href="https://ctfd.io">Powered by CTFd</a></body></html>""".encode(), "text/html; charset=utf-8", headers)

    def _begin(self):
        self.path_only, _, query = self.path.partition("?")
        self.query = parse_qs(query)
        with self.mock._lock:
            self.mock.requests.append((self.command, self.path_only, dict(self.headers)))
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("session")
        self.sid = cookie.value if cookie else None
        self.session = self.mock.sessions.get(self.sid)
        is_json = self.headers.get("Content-Type", "").startswith("application/json")
        by_token = is_json and self.headers.get("Authorization") == f"Token {self.mock.token}"
        self.auth = "token" if by_token else "session" if self.session and self.session["user"] else None

    def _denied(self):
        if self.headers.get("Content-Type", "").startswith("application/json"):
            self._send(401 if self.headers.get("Authorization") else 403, {"message": "authentication required"})
        else:
            self._send(302, b"", "text/html", {"Location": f"/login?next={quote(self.path_only)}"})

    def _new_session(self, user=None) -> dict:
        self.sid = secrets.token_hex(16)
        self.session = self.mock.sessions[self.sid] = {"nonce": secrets.token_hex(32), "user": user}
        return {"Set-Cookie": f"session={self.sid}; HttpOnly; Path=/"}

    def do_GET(self):
        self._begin()
        mock, path = self.mock, self.path_only
        if path in mock.redirects:
            return self._send(302, b"", "text/html", {"Location": mock.redirects[path]})
        if path in ("/", "/login", "/challenges"):
            headers = {} if self.session else self._new_session()
            form = '<form method="post"><input name="name"><input name="password" type="password"></form>'
            return self._page("Login" if path == "/login" else "Mock CTF", headers, form if path == "/login" else "")
        if path == "/api/v1/swagger.json":
            return self._send(200, {"info": {"title": "CTFd"}, "x": "Endpoint to disband your current team"})
        if path.startswith("/files/"):
            signed = "token" in self.query and not mock.files_need_login
            if not (signed or self.auth):
                return self._send(302, b"", "text/html", {"Location": f"/login?next={quote(path)}"})
            if path not in mock.blobs:
                return self._send(404, b"not found", "text/html")
            html = path.endswith((".html", ".htm"))
            return self._send(200, mock.blobs[path], "text/html" if html else "application/octet-stream")
        if path.startswith(("/api/v1/hints", "/api/v1/unlocks")):
            mock.unlocks.append(path)
        if not path.startswith("/api/v1/"):
            return self._send(404, b"not found", "text/html")
        if not self.auth:
            return self._denied()
        if path == "/api/v1/users/me":
            solved = [c for c in mock.challenges.values() if c["solved"]]
            return self._ok({"id": 2, "name": mock.username, "team_id": None, "place": "1st",
                             "score": sum(c["value"] for c in solved)})
        if path == "/api/v1/scoreboard":
            score = sum(c["value"] for c in mock.challenges.values() if c["solved"])
            return self._ok([{"pos": 1, "account_id": 2, "name": mock.username, "score": score}])
        if path == "/api/v1/challenges":
            if mock.list_status:
                return self._send(mock.list_status, {"message": "Mock CTF has not started yet"})
            keys = ("id", "type", "name", "value", "solves", "category")
            return self._ok([{**{k: c[k] for k in keys}, "solved_by_me": c["solved"], "template": "", "script": "",
                              "tags": [{"value": t} for t in c["tags"]]}
                             for c in list(mock.challenges.values()) if c["state"] == "visible"])
        if m := re.fullmatch(r"/api/v1/challenges/(\d+)", path):
            chal = mock.challenges.get(int(m[1]))
            if chal is None or chal["state"] != "visible":
                return self._send(404, {"message": "not found"})
            keys = ("id", "type", "name", "value", "solves", "category", "description", "connection_info",
                    "max_attempts", "tags", "state")
            return self._ok({
                **{k: chal[k] for k in keys}, "solved_by_me": chal["solved"], "attempts": chal["tries"],
                "files": [f if urlsplit(f).netloc else f"{f}?token=signed-{secrets.token_hex(8)}" for f in chal["files"]],
                "hints": [{"id": h["id"], "cost": h["cost"], **({"content": h["content"]} if h["unlocked"] else {})}
                          for h in chal["hints"]]})
        self._send(404, {"message": "not found"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._begin()
        mock = self.mock
        if self.path_only == "/login":
            form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            if not self.session or form.get("nonce") != self.session["nonce"]:
                return self._send(403, b"bad nonce", "text/html")
            if (form.get("name"), form.get("password")) != (mock.username, mock.password):
                return self._page("Login", extra="Your username or password is incorrect")
            return self._send(302, b"", "text/html", {"Location": "/challenges", **self._new_session(mock.username)})
        if self.path_only.startswith(("/api/v1/hints", "/api/v1/unlocks")):
            mock.unlocks.append(self.path_only)
        if self.path_only != "/api/v1/challenges/attempt":
            return self._send(404, {"message": "not found"})
        body = json.loads(raw)
        record = {"challenge_id": body.get("challenge_id"), "submission": body.get("submission"),
                  "status": None, "auth": self.auth}
        with mock._lock:
            mock.attempts.append(record)
            if mock.attempt_raw:
                status, ctype, text, headers = mock.attempt_raw
                return self._send(status, text.encode(), ctype, headers)
            if not self.auth:
                record["status"] = "authentication_required"
                return self._send(403, {"success": True, "data": {"status": "authentication_required"}})
            if self.auth == "session" and self.headers.get("CSRF-Token") != self.session["nonce"]:
                return self._send(403, b"<html>Forbidden</html>", "text/html")
            status, data, headers = mock.judge(body)
            record["status"] = data.get("status")
        if mock.attempt_delay:
            time.sleep(mock.attempt_delay)
        self._send(status, {"success": status == 200, "data": data}, headers=headers)

    def _ok(self, data):
        self._send(200, {"success": True, "data": data})
