"""Minimal MCP server (streamable HTTP, JSON answers) exposing exactly two tools: run and submit.

One server per orchestrator, bound to loopback. Every solver session gets its own unguessable path, so one solver
cannot act on another challenge. Sandboxes have no route to the host, so challenge code cannot reach this port.
"""

from __future__ import annotations

import asyncio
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
    {"name": "submit",
     "description": "Submit a flag that appeared in command output.",
     "inputSchema": {"type": "object", "properties": {"flag": {"type": "string"}}, "required": ["flag"]}},
]
Handler = Callable[[str, dict], Awaitable[str]]


class ToolServer:
    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}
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
                handler = outer._handlers.get(self.path.strip("/"))
                try:
                    size = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    size = -1
                if handler is None or not 0 <= size <= MAX_BODY:
                    self.close_connection = True
                    return self._reply(404 if handler is None else 413)
                try:
                    msg = json.loads(self.rfile.read(size))
                    reply = outer._dispatch(handler, msg)
                except (ValueError, KeyError, TypeError, AttributeError):
                    return self._reply(400)
                self._reply(200, json.dumps(reply).encode()) if reply else self._reply(202)

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Request)
        self._http.daemon_threads = True
        Thread(target=self._http.serve_forever, args=(0.05,), daemon=True, name="mcp").start()

    def stop(self) -> None:
        if self._http:
            self._http.shutdown()
            self._http.server_close()
            self._http = None

    def register(self, handler: Handler) -> tuple[str, str]:
        """Return (key, url) for one solver session."""
        key = secrets.token_urlsafe(32)
        self._handlers[key] = handler
        return key, f"http://127.0.0.1:{self._http.server_port}/{key}"

    def unregister(self, key: str) -> None:
        self._handlers.pop(key, None)

    def _dispatch(self, handler: Handler, msg: dict) -> dict | None:
        if not isinstance(msg, dict):
            raise ValueError("batches are not supported")
        if "id" not in msg:
            return None
        method, params = msg["method"], msg.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "ctf", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = self._call(handler, params)
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "unknown method"}}
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

    def _call(self, handler: Handler, params: dict) -> dict:
        try:
            future = asyncio.run_coroutine_threadsafe(handler(params["name"], params.get("arguments") or {}),
                                                      self._loop)
            text, failed = future.result(), False
        except CancelledError:      # the challenge was stopped while this command ran
            text, failed = "stopped", True
        except Exception as e:      # the model gets a short message; the session must survive a broken tool call
            log.exception("tool call failed")
            text, failed = f"tool error: {type(e).__name__}", True
        return {"content": [{"type": "text", "text": text}], "isError": failed}
