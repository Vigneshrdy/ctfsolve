"""Minimal MCP server (streamable HTTP, JSON answers). A solver gets exactly three tools: run, view and submit.

One server per orchestrator, bound to loopback. Every solver session gets its own unguessable path, so one solver
cannot act on another challenge. Sandboxes have no route to the host, so challenge code cannot reach this port.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
from concurrent.futures import CancelledError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

MAX_BODY = 2_000_000
# Byte-identical for every challenge: tool definitions are part of the cached prefix.
TOOLS = [
    {"name": "run",
     "description": "Run a bash command in the challenge container (cwd /work). Returns trimmed stdout+stderr.",
     "inputSchema": {"type": "object", "properties": {
         "cmd": {"type": "string"},
         "timeout": {"type": "integer", "description": "seconds, default 60, max 300"}},
         "required": ["cmd"]}},
    {"name": "view",
     "description": "Look at an image file in /work (scaled to 1024 px). Crop or convert it with run first to see details.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "submit",
     "description": "Submit a flag that appeared in command output.",
     "inputSchema": {"type": "object", "properties": {"flag": {"type": "string"}}, "required": ["flag"]}},
]
Handler = Callable[[str, dict], Awaitable[str | bytes]]      # bytes: a JPEG


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        log.debug("client went away", exc_info=True)      # normal: a session is killed once its challenge is solved


class ToolServer:
    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}
        self._tools: dict[str, list[dict]] = {}     # only for sessions with other tools than a solver
        self._calls: dict[str, set[asyncio.Task]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._http: ThreadingHTTPServer | None = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        outer = self

        class Request(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:   # request paths contain session secrets
                pass

            def _reply(self, code: int, body: bytes = b"") -> None:
                self.send_response(code)
                if body:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._reply(405)            # no server-initiated stream

            do_DELETE = do_GET

            def do_POST(self) -> None:
                # Codex can only be given the key outside its arguments as a bearer token.
                bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
                key = next((k for k in (self.path.strip("/"), bearer) if k in outer._handlers), "")
                handler = outer._handlers.get(key)
                try:
                    size = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    size = -1
                if handler is None or not 0 <= size <= MAX_BODY:
                    self.close_connection = True
                    return self._reply(404 if handler is None else 413)
                try:
                    msg = json.loads(self.rfile.read(size))
                    reply = outer._dispatch(key, handler, msg)
                except (ValueError, KeyError, TypeError, AttributeError):
                    return self._reply(400)
                self._reply(200, json.dumps(reply).encode()) if reply else self._reply(202)

        self._http = _Server(("127.0.0.1", 0), Request)
        Thread(target=self._http.serve_forever, args=(0.05,), daemon=True, name="mcp").start()

    def stop(self) -> None:
        if self._http:
            self._http.shutdown()
            self._http.server_close()
            self._http = None

    def register(self, handler: Handler, tools: list[dict] | None = None) -> tuple[str, str]:
        """Return (key, url) for one session."""
        key = secrets.token_urlsafe(32)
        if tools is not None:
            self._tools[key] = tools
        self._handlers[key] = handler
        return key, f"http://127.0.0.1:{self._http.server_port}/{key}"

    async def unregister(self, key: str) -> None:
        """Revoke a session: no new calls, and calls still running (a command, a submission waiting) are stopped."""
        self._handlers.pop(key, None)
        self._tools.pop(key, None)
        calls = self._calls.pop(key, set())
        for t in calls:
            t.cancel()
        await asyncio.gather(*calls, return_exceptions=True)

    async def _tracked(self, key: str, handler: Handler, name: str, args: dict) -> str | bytes:
        if key not in self._handlers:       # revoked between the request and this call
            raise asyncio.CancelledError
        task, calls = asyncio.current_task(), self._calls.setdefault(key, set())
        calls.add(task)
        try:
            return await handler(name, args)
        finally:
            calls.discard(task)

    def _dispatch(self, key: str, handler: Handler, msg: dict) -> dict | None:
        if not isinstance(msg, dict):
            raise ValueError("batches are not supported")
        if "id" not in msg:
            return None
        method, params = msg["method"], msg.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "ctf", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": self._tools.get(key, TOOLS)}
        elif method == "tools/call":
            result = self._call(key, handler, params)
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "unknown method"}}
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

    def _call(self, key: str, handler: Handler, params: dict) -> dict:
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._tracked(key, handler, params["name"], params.get("arguments") or {}), self._loop)
            text, failed = future.result(), False
        except CancelledError:      # the challenge was stopped while this command ran
            text, failed = "stopped", True
        except Exception as e:      # the model gets a short message; the session must survive a broken tool call
            log.exception("tool call failed")
            text, failed = f"tool error: {type(e).__name__}", True
        content = {"type": "text", "text": text} if isinstance(text, str) else \
            {"type": "image", "data": base64.b64encode(text).decode(), "mimeType": "image/jpeg"}
        return {"content": [content], "isError": failed}
