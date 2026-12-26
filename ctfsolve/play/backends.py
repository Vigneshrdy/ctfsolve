"""Model sessions. A backend starts one long-lived CLI process and yields the same small set of events.

The CLI's own tools are off; its only tools are `run` and `submit` from our MCP server. The child gets an allowlisted
environment, an empty working directory and none of the user's settings, hooks or CLAUDE.md. Logins are the CLI's
own: nothing here reads, copies or switches accounts.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import tempfile
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Protocol

from .config import Stage

ENV_KEEP = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "SHELL", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "HTTPS_PROXY", "HTTP_PROXY",
            "NO_PROXY", "SSL_CERT_FILE")
LINE_LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True)
class Usage:
    input: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0

    @property
    def context(self) -> int:
        """Size of the prompt this request sent."""
        return self.input + self.cache_write + self.cache_read

    @property
    def total(self) -> int:
        return self.context + self.output


@dataclass(frozen=True)
class Turn:
    """One model request finished."""
    usage: Usage
    model: str
    text: str = ""
    stop_reason: str = ""
    estimated: int = 0          # part of the output that no backend reported


@dataclass(frozen=True)
class Done:
    """The model stopped calling tools and waits for the next message."""
    text: str = ""
    refused: bool = False


@dataclass(frozen=True)
class RateLimited:
    """The account hit a usage or rate limit. Never a failure of the challenge."""
    resets_at: float | None = None
    text: str = ""


@dataclass(frozen=True)
class Failed:
    text: str


SessionEvent = Turn | Done | RateLimited | Failed


class Session(Protocol):
    async def start(self, message: str) -> None: ...
    async def send(self, message: str) -> None: ...
    def events(self) -> AsyncIterator[SessionEvent]: ...
    async def close(self) -> None: ...


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    return {k: os.environ[k] for k in ENV_KEEP if k in os.environ} | (extra or {})


def write_private(path: Path, text: str) -> Path:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


class CLIProcess:
    """A child process in its own process group and private directory, read line by line as JSON."""

    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="ctfsolve-"))    # mode 0700; holds the session's MCP address
        self.proc: asyncio.subprocess.Process | None = None
        self.stderr: deque[str] = deque(maxlen=20)
        self._err_task: asyncio.Task | None = None

    async def spawn(self, argv: list[str], env: dict[str, str], *, stdin: bool) -> None:
        cwd = self.dir / "cwd"
        cwd.mkdir(exist_ok=True)
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, start_new_session=True, limit=LINE_LIMIT,
            stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._err_task = asyncio.create_task(self._drain_stderr(self.proc))

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        while chunk := await proc.stderr.read(4096):
            self.stderr.append(chunk.decode(errors="replace")[-400:])

    async def write_json(self, obj: dict) -> None:
        self.proc.stdin.write(json.dumps(obj).encode() + b"\n")
        await self.proc.stdin.drain()

    async def lines(self) -> AsyncIterator[dict]:
        while line := await self.proc.stdout.readline():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj

    async def kill(self) -> None:
        p = self.proc
        if p and p.returncode is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    await asyncio.wait_for(p.wait(), 3)
                    break
                except asyncio.TimeoutError:
                    continue
        if self._err_task:
            self._err_task.cancel()

    async def close(self) -> None:
        await self.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


class ClaudeSession:
    """One `claude -p` process fed through stream-json, so the conversation prefix stays cached."""

    GRACE_TURNS = 3     # our tools enforce the stage cap and then ask for the handoff note; this is the backstop

    def __init__(self, stage: Stage, system: str, mcp_url: str, binary: str = "claude"):
        self.stage, self.system, self.mcp_url, self.binary = stage, system, mcp_url, binary
        self.cli = CLIProcess()
        self.sending: Callable[[], Awaitable[bool]] | None = None   # asked before the first message

    def argv(self) -> list[str]:
        d = self.cli.dir
        system = write_private(d / "system.txt", self.system)
        mcp = write_private(d / "mcp.json", json.dumps(
            {"mcpServers": {"ctf": {"type": "http", "url": self.mcp_url}} if self.mcp_url else {}}))
        argv = [self.binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--tools", "", "--strict-mcp-config", "--mcp-config", str(mcp),
                "--allowedTools", "mcp__ctf__*", "--permission-mode", "dontAsk", "--setting-sources", "",
                "--disable-slash-commands", "--no-session-persistence", "--system-prompt-file", str(system),
                "--model", self.stage.model, "--max-turns", str(self.stage.max_turns + self.GRACE_TURNS)]
        if self.stage.budget_usd:
            argv += ["--max-budget-usd", str(self.stage.budget_usd)]
        return argv + (["--effort", self.stage.effort] if self.stage.effort else [])

    async def start(self, message: str) -> None:
        # A tool call may legitimately wait: submission cooldown, or a run the operator paused.
        env = child_env({"MCP_TOOL_TIMEOUT": "86400000", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                         "MAX_MCP_OUTPUT_TOKENS": "50000"})
        await self.cli.spawn(self.argv(), env, stdin=True)
        if self.sending is None or await self.sending():        # a pause may have begun while the process started
            await self.send(message)

    async def send(self, message: str) -> None:
        await self.cli.write_json({"type": "user", "message": {"role": "user", "content": message}})

    async def events(self) -> AsyncIterator[SessionEvent]:
        usage: dict = {}
        model, text, stop = self.stage.model, "", ""
        written = None      # characters of the message being received, thinking included; None between messages

        def turn(received: int = 0) -> Turn:
            told = usage.get("output_tokens", 0)
            output = max(told, received // 4)
            return Turn(Usage(usage.get("input_tokens", 0), usage.get("cache_creation_input_tokens", 0),
                              usage.get("cache_read_input_tokens", 0), output), model, text, stop, output - told)

        async for ev in self.cli.lines():
            kind = ev.get("type")
            starts = (ev.get("event") or {}).get("type") == "message_start"
            if written is not None and (starts or kind == "result"):    # the CLI gave this one up and tries again
                stop = "aborted"
                yield turn(written)
                written = None
            if kind == "stream_event":
                inner = ev.get("event", {})
                if inner.get("type") == "message_start":
                    m = inner["message"]
                    usage, model, text, stop = dict(m.get("usage") or {}), m.get("model", model), "", ""
                    written = 0
                elif inner.get("type") == "content_block_delta":
                    delta = inner.get("delta", {})
                    text += delta.get("text", "")
                    written = (written or 0) + len(delta.get("text", "") + delta.get("partial_json", ""))
                elif inner.get("type") == "message_delta":
                    usage.update({k: v for k, v in (inner.get("usage") or {}).items() if v is not None})
                    stop = inner.get("delta", {}).get("stop_reason") or ""
                elif inner.get("type") == "message_stop":
                    written = None
                    yield turn()
            elif kind == "system" and ev.get("subtype") == "thinking_tokens" and written is not None:
                written += 4 * ev.get("estimated_tokens_delta", 0)
            elif kind == "rate_limit_event":
                info = ev.get("rate_limit_info") or {}
                if info.get("status") == "rejected":
                    yield RateLimited(info.get("resetsAt"), str(info.get("rateLimitType", "")))
            elif kind == "result":
                body = str(ev.get("result") or "")
                status = ev.get("api_error_status")
                if status == 429 or (ev.get("is_error") and "limit" in body.lower() and "reset" in body.lower()):
                    yield RateLimited(None, body[:200])
                elif ev.get("subtype") == "success" and not ev.get("is_error"):
                    yield Done(body, refused=stop == "refusal")
                elif ev.get("subtype") in ("error_max_turns", "error_max_budget_usd"):
                    yield Done("")
                else:
                    yield Failed(f"{ev.get('subtype')} {status or ''} {body[:200]}".strip())
        if written is not None:             # it died in the middle of a message, which was paid for all the same
            stop = "aborted"
            yield turn(written)
        yield Failed("claude exited: " + " ".join(self.cli.stderr)[-300:])

    async def close(self) -> None:
        await self.cli.close()


class _TurnBasedSession:
    """Codex and OpenCode run one process per message and continue the stored conversation by id.

    A message sent while a process runs (an operator hint) is delivered when that process ends.
    """

    def __init__(self, stage: Stage, system: str, mcp_url: str, binary: str):
        self.stage, self.system, self.mcp_url, self.binary = stage, system, mcp_url, binary
        self.cli = CLIProcess()
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.sid = ""
        self.text = ""
        self.sending: Callable[[], Awaitable[bool]] | None = None   # asked before each request that costs money

    def command(self) -> tuple[list[str], dict[str, str]]:
        raise NotImplementedError

    def parse(self, ev: dict) -> SessionEvent | None:
        raise NotImplementedError

    async def start(self, message: str) -> None:
        await self.send(message)

    async def send(self, message: str) -> None:
        await self.inbox.put(message)

    async def events(self) -> AsyncIterator[SessionEvent]:
        while True:
            message = await self.inbox.get()
            if self.sending and not await self.sending():
                yield Done(self.text)
                return
            self.text, answered = "", False
            argv, env = self.command()
            await self.cli.spawn(argv, child_env(env), stdin=True)
            if self.sending and not await self.sending():       # it changed while the process started
                await self.cli.close()
                yield Done(self.text)
                return
            self.cli.proc.stdin.write(message.encode())
            await self.cli.proc.stdin.drain()
            self.cli.proc.stdin.close()
            async for raw in self.cli.lines():
                ev = self.parse(raw)
                if ev:
                    answered |= isinstance(ev, Turn)
                    yield ev
            code = await self.cli.proc.wait()
            if code or not answered:
                err = " ".join(self.cli.stderr)[-300:]
                yield RateLimited(None, err[:200]) if _is_limit(err) else Failed(f"{self.binary} exit {code}: {err}")
                return
            if self.inbox.empty():
                yield Done(self.text)

    async def close(self) -> None:
        await self.cli.close()


_LIMIT = re.compile(r"(usage|rate)[ _-]?limit|too many requests|insufficient_quota|quota exceeded|"
                    r"\b(status|code|http|error)\W{0,8}429\b", re.I)


def _is_limit(error: dict | str) -> bool:
    """An HTTP status decides, wherever it is; without one, the wording. Other fields, such as a request id or an error
    number of the CLI itself, say nothing."""
    if isinstance(error, str):
        return bool(_LIMIT.search(error))
    data = error["data"] if isinstance(error.get("data"), dict) else {}
    for key in ("statusCode", "status_code", "status", "code"):
        for part in (error, data):
            if re.fullmatch("[45][0-9][0-9]", str(part.get(key))):
                return str(part[key]) == "429"
    return bool(data) and _is_limit(data) or any(_is_limit(str(error.get(key) or "")) for key in ("code", "type", "message"))


class CodexSession(_TurnBasedSession):
    """`codex exec`. It reports tokens only when a message is finished (late_usage), so mid-stage only the turn cap
    applies.

    The user's config, skills, apps and rules are off. Codex has no switch for the global AGENTS.md, which stays.
    """

    late_usage = True
    KEY = "CTFSOLVE_MCP_KEY"
    OFF = ("shell_tool", "unified_exec", "view_image", "apps", "browser_use", "browser_use_external",
           "browser_use_full_cdp_access", "computer_use", "goals", "multi_agent", "image_generation", "plugins",
           "tool_suggest")

    def __init__(self, stage: Stage, system: str, mcp_url: str, binary: str = "codex"):
        super().__init__(stage, system, mcp_url, binary)

    def command(self) -> tuple[list[str], dict[str, str]]:
        system = write_private(self.cli.dir / "system.txt", self.system)
        base, _, key = self.mcp_url.rpartition("/")     # arguments are visible to other local users, the key is not
        argv = [self.binary, "exec"] + (["resume", self.sid] if self.sid else [])
        argv += ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"]
        settings = {f"features.{f}": False for f in self.OFF} | {
            "sandbox_mode": "read-only", "approval_policy": "never", "web_search": "disabled",
            "model_instructions_file": str(system), "project_doc_max_bytes": 0, "skills.include_instructions": False,
            "include_permissions_instructions": False, "include_apps_instructions": False,
            "include_environment_context": False, "mcp_servers.ctf.url": base + "/mcp",
            "mcp_servers.ctf.bearer_token_env_var": self.KEY,
            "mcp_servers.ctf.default_tools_approval_mode": "approve", "mcp_servers.ctf.tool_timeout_sec": 86400}
        if self.stage.effort:
            settings["model_reasoning_effort"] = self.stage.effort
        for name, value in settings.items():
            argv += ["-c", f"{name}={json.dumps(value)}"]
        return argv + (["-m", self.stage.model] if self.stage.model else []) + ["-"], {self.KEY: key}

    def parse(self, ev: dict) -> SessionEvent | None:
        kind, item = ev.get("type"), ev.get("item") or {}
        if kind == "thread.started":
            self.sid = ev.get("thread_id", "")
        elif kind == "item.completed" and item.get("type") == "mcp_tool_call":
            return Turn(Usage(), self.stage.model, "", "tool_use")
        elif kind == "item.completed" and item.get("type") == "agent_message":
            self.text = item.get("text", "")
        elif kind == "turn.completed":
            u = ev.get("usage") or {}
            cached, written = u.get("cached_input_tokens", 0), u.get("cache_write_input_tokens", 0)
            return Turn(Usage(u.get("input_tokens", 0) - cached - written, written, cached, u.get("output_tokens", 0)),
                        self.stage.model, self.text, "end_turn")
        elif kind in ("turn.failed", "error"):
            text = str((ev.get("error") or {}).get("message") or ev.get("message") or "") or json.dumps(ev)
            return RateLimited(None, text[:200]) if _is_limit(ev.get("error") or ev) else Failed(text[:300])
        return None


class OpenCodeSession(_TurnBasedSession):
    """`opencode run` with a private server. Model names are provider/model; the login is OpenCode's own."""

    def __init__(self, stage: Stage, system: str, mcp_url: str, binary: str = "opencode"):
        super().__init__(stage, system, mcp_url, binary)

    def command(self) -> tuple[list[str], dict[str, str]]:
        config = {"mcp": {"ctf": {"type": "remote", "url": self.mcp_url, "enabled": True, "timeout": 86400000}},
                  "share": "disabled", "autoupdate": False,
                  "agent": {"ctf": {"mode": "primary", "prompt": self.system, "tools": {"*": False, "ctf_*": True},
                                    "permission": {"*": "deny", "ctf_*": "allow"}}}}
        model = self.stage.model + (f"#{self.stage.effort}" if self.stage.effort else "")
        argv = [self.binary, "run", "--standalone", "--format", "json", "--agent", "ctf", "-m", model, "--archived"]
        return argv + (["-s", self.sid] if self.sid else []), {
            "OPENCODE_CONFIG_CONTENT": json.dumps(config), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}

    def parse(self, ev: dict) -> SessionEvent | None:
        kind, part = ev.get("type"), ev.get("part") or {}
        self.sid = ev.get("sessionID") or self.sid
        if kind == "text":
            self.text = part.get("text", "")
        elif kind == "step_finish":
            t = part.get("tokens") or {}
            cache = t.get("cache") or {}
            return Turn(Usage(t.get("input", 0), cache.get("write", 0), cache.get("read", 0),
                              t.get("output", 0) + t.get("reasoning", 0)),
                        self.stage.model, self.text, str(part.get("reason", "")))
        elif kind == "error":
            error = ev.get("error") or part
            text = json.dumps(error)
            return RateLimited(None, text[:300]) if _is_limit(error) else Failed(text[:300])
        return None


SESSIONS = {"claude": ClaudeSession, "codex": CodexSession, "opencode": OpenCodeSession}
