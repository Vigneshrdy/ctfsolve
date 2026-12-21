"""Inference backends that use the locally installed, already-authenticated Claude Code and Codex CLIs.

The framework owns the loop, tools, state and budgets. A CLI is a one-shot text-to-action function:
each call returns one structured action (see build_action_schema). The CLI's own tools are disabled,
so it cannot run commands or read challenge files. Credentials are never read or copied: each CLI uses
its own login. API-key environment variables are removed from the child process so that a stray key
cannot silently switch the CLI to metered API billing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .models import ProviderError, ToolCall, Turn, Usage

STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
CALL_TIMEOUT_S = 300
CODEX_DISABLED_FEATURES = ("shell_tool", "unified_exec", "view_image")
# The CLI runs with no native tools. Without this, the model reports that its tools are missing (seen in
# the pilot: a false GIVE_UP on turn 1). It states the actual reply format.
ACTION_PROTOCOL = (
    "\n\nYou have no native tools in this session. Your reply is the structured action object only. "
    "Set `tool` to one of the names allowed by the schema (for example bash, read_output, add_fact, "
    "submit_flag). `bash` runs a shell command in the challenge sandbox: put the command in `cmd`. "
    "Use give_up only after you have tried tools."
)


def build_action_schema(tool_names: list[str]) -> dict:
    """One flat object. Only `tool` is required. Measured (Phase 4 probe): when every field was required the
    model filled all of them, about 590 output tokens per call versus about 110 with only `tool` required."""
    names = list(dict.fromkeys(list(tool_names) + ["give_up"]))
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "tool": {"type": "string", "enum": names},
            "cmd": {"type": "string"}, "sha256": {"type": "string"}, "start": {"type": "integer"},
            "end": {"type": "integer"}, "kind": {"type": "string"}, "summary": {"type": "string"},
            "flag": {"type": "string"}, "reason": {"type": "string"},
        },
        "required": ["tool"],
    }


def action_to_turn(action: dict, *, call_id: str, usage: Usage, model: str,
                   meta: dict, wall_s: float) -> Turn:
    tool = action.get("tool", "")
    if tool == "give_up" or not tool:
        return Turn(f"GIVE_UP: {action.get('reason', '')}", (), usage, model, wall_s, meta)
    args = {k: v for k, v in action.items() if k != "tool" and v not in ("", 0, None)}
    return Turn("", (ToolCall(call_id, tool, args),), usage, model, wall_s, meta)


def render_messages(messages: list[dict], *, skip_assistant: bool = False) -> str:
    """Flatten normalized blocks to compact text. skip_assistant: the CLI already holds its own replies."""
    lines = []
    for m in messages:
        if skip_assistant and m["role"] == "assistant":
            continue
        for b in m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]:
            t = b.get("type")
            if t == "text":
                lines.append(f"{m['role'].upper()}: {b['text']}")
            elif t == "tool_use":
                lines.append(f"ACTION {b['name']} {json.dumps(b['input'], separators=(',', ':'))}")
            elif t == "tool_result":
                lines.append(f"RESULT {b['tool_use_id']}: {b['content']}")
    return "\n".join(lines)


def _clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    return env


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, cwd=cwd, env=_clean_env(), capture_output=True,
                              timeout=CALL_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise ProviderError(f"CLI call timed out after {CALL_TIMEOUT_S}s") from e
    except OSError as e:
        raise ProviderError(f"cannot run CLI: {e}") from e


class ClaudeCLIProvider:
    """Claude Code in print mode. Structured output via --json-schema; built-in tools disabled."""

    name = "claude-cli"

    def __init__(self, model: str = "", *, session: str = "stateless", binary: str = "claude"):
        if session not in ("stateless", "resume"):
            raise ValueError("session must be 'stateless' or 'resume'")
        self.model = model
        self.session = session
        self.binary = binary
        self._scratch = Path(tempfile.mkdtemp(prefix="ctfsolve-claude-"))
        self._sid: str | None = None
        self._sent = 0
        self._cost_seen = 0.0  # resume: total_cost_usd is the session's running total, not this call's cost

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn:
        names = [t["name"] for t in tools]
        schema = json.dumps(build_action_schema(names))
        argv = [self.binary, "-p", "--output-format", "json", "--tools", "",
                "--disable-slash-commands", "--strict-mcp-config", "--setting-sources", "",
                "--json-schema", schema]
        if self.model:
            argv += ["--model", self.model]
        if self.session == "resume" and self._sid:
            argv += ["--resume", self._sid]
            prompt = render_messages(messages[self._sent:], skip_assistant=True)
        else:
            argv += ["--system-prompt", system + ACTION_PROTOCOL]
            if self.session == "stateless":
                argv += ["--no-session-persistence"]
            prompt = "Conversation so far:\n" + render_messages(messages)
        argv += [prompt]
        t0 = time.monotonic()
        p = _run(argv, self._scratch)
        wall = time.monotonic() - t0
        self._sent = len(messages)
        try:
            d = json.loads(p.stdout or b"{}")
        except json.JSONDecodeError as e:
            raise ProviderError(f"claude output not JSON (exit {p.returncode})") from e
        if d.get("is_error") or d.get("subtype") != "success" or "structured_output" not in d:
            raise ProviderError(f"claude call failed: subtype={d.get('subtype')} exit={p.returncode}")
        if self.session == "resume":
            self._sid = d.get("session_id")
        u = d.get("usage", {})
        usage = Usage(input=u.get("input_tokens", 0), output=u.get("output_tokens", 0),
                      cached=u.get("cache_read_input_tokens", 0),
                      cache_write=u.get("cache_creation_input_tokens", 0))
        models = list(d.get("modelUsage", {}).keys())
        model = models[0] if models else (self.model or "claude-default")
        reported = d.get("total_cost_usd")
        if self.session == "resume" and reported is not None:
            # Measured: in resume mode the CLI reports a running session total (two identical calls gave
            # 0.000124 then 0.000255). The per-call cost is the difference from the previous reading.
            reported, self._cost_seen = max(0.0, reported - self._cost_seen), reported
        meta = {"source": self.name, "mode": self.session, "session_id": d.get("session_id"),
                "exit_code": p.returncode, "duration_ms": d.get("duration_ms"),
                "reported_cost_usd": reported, "num_turns": d.get("num_turns"),
                "backend_tool_calls": 0}
        return action_to_turn(d["structured_output"], call_id=f"claude-{d.get('uuid', '')[:8]}",
                              usage=usage, model=model, meta=meta, wall_s=wall)


class CodexCLIProvider:
    """Codex CLI `exec` with --json events and --output-schema. Shell and other tools disabled, read-only."""

    name = "codex-cli"

    def __init__(self, model: str = "", *, session: str = "stateless", binary: str = "codex"):
        if session not in ("stateless", "resume"):
            raise ValueError("session must be 'stateless' or 'resume'")
        self.model = model
        self.session = session
        self.binary = binary
        self._scratch = Path(tempfile.mkdtemp(prefix="ctfsolve-codex-"))
        self._tid: str | None = None
        self._sent = 0

    def _off(self) -> list[str]:
        out = []
        for f in CODEX_DISABLED_FEATURES:
            out += ["--disable", f]
        return out + ["-c", 'web_search="disabled"', "--ignore-user-config"]

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn:
        names = [t["name"] for t in tools]
        schema_file = self._scratch / f"schema-{len(names)}.json"
        schema_file.write_text(json.dumps(build_action_schema(names)))
        base = [self.binary, "exec"]
        if self.session == "resume" and self._tid:
            # `exec resume` takes no -s: the sandbox mode is inherited from the first call (read-only).
            argv = base + ["resume", self._tid, "--json", "--skip-git-repo-check"]
            if self.model:
                argv += ["-m", self.model]
            prompt = render_messages(messages[self._sent:], skip_assistant=True)
        else:
            argv = base + ["--json", "--skip-git-repo-check", "-s", "read-only"]
            if self.session == "stateless":
                argv += ["--ephemeral"]
            if self.model:
                argv += ["-m", self.model]
            full = system + "\n\n" + (render_messages(messages) if messages else "")
            prompt = full
        argv += self._off() + ["--output-schema", str(schema_file), prompt]
        t0 = time.monotonic()
        p = _run(argv, self._scratch)
        wall = time.monotonic() - t0
        self._sent = len(messages)

        text, usage_raw, tid, n_exec = None, {}, None, 0
        for line in p.stdout.decode("utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = ev.get("type")
            if kind == "thread.started":
                tid = ev.get("thread_id")
            elif kind == "turn.completed":
                usage_raw = ev.get("usage", {})
            elif kind == "item.completed":
                item = ev.get("item", {})
                if item.get("type") == "agent_message":
                    text = item.get("text", "")
                elif item.get("type") == "command_execution":
                    n_exec += 1
        if text is None or not usage_raw:
            raise ProviderError(f"codex produced no action (exit {p.returncode})")
        if self.session == "stateless":
            self._tid = None
        else:
            self._tid = tid or self._tid
        try:
            action = json.loads(text)
        except json.JSONDecodeError as e:
            raise ProviderError("codex action was not valid JSON") from e
        cached = usage_raw.get("cached_input_tokens", 0)
        usage = Usage(input=usage_raw.get("input_tokens", 0) - cached,
                      output=usage_raw.get("output_tokens", 0), cached=cached,
                      cache_write=usage_raw.get("cache_write_input_tokens", 0),
                      reasoning=usage_raw.get("reasoning_output_tokens", 0))
        meta = {"source": self.name, "mode": self.session, "session_id": tid,
                "exit_code": p.returncode, "reported_cost_usd": None,
                "backend_tool_calls": n_exec}
        return action_to_turn(action, call_id=f"codex-{int(time.time() * 1000) % 10**8}",
                              usage=usage, model=self.model or "codex-default", meta=meta, wall_s=wall)


def detect(claude_bin: str = "claude", codex_bin: str = "codex") -> dict:
    """Report installed CLIs and login state. Never prints or stores account identifiers or tokens."""
    out: dict = {}

    def version(binary: str) -> str | None:
        try:
            p = subprocess.run([binary, "--version"], capture_output=True, timeout=30, env=_clean_env())
            return p.stdout.decode().strip() or None
        except (OSError, subprocess.TimeoutExpired):
            return None

    path = shutil.which(claude_bin)
    out["claude"] = {"path": path, "version": version(claude_bin) if path else None}
    if path:
        try:
            p = subprocess.run([claude_bin, "auth", "status"], capture_output=True, timeout=30,
                               env=_clean_env())
            d = json.loads(p.stdout or b"{}")
            out["claude"].update({"logged_in": bool(d.get("loggedIn")), "auth_method": d.get("authMethod"),
                                  "plan": d.get("subscriptionType")})
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            out["claude"]["logged_in"] = None

    path = shutil.which(codex_bin)
    out["codex"] = {"path": path, "version": version(codex_bin) if path else None}
    if path:
        try:
            p = subprocess.run([codex_bin, "login", "status"], capture_output=True, timeout=30,
                               env=_clean_env())
            text = (p.stdout + p.stderr).decode(errors="replace")
            out["codex"]["logged_in"] = "Logged in" in text
            out["codex"]["auth_method"] = "chatgpt" if "ChatGPT" in text else ("api-key" if "API" in text else None)
        except (OSError, subprocess.TimeoutExpired):
            out["codex"]["logged_in"] = None
    return out
