"""Provider-independent model interface.

Messages use one normalized block format (Anthropic-style content blocks):
  {"role": "user"|"assistant", "content": [block, ...]}
  block types: text, tool_use {id,name,input}, tool_result {tool_use_id,content,is_error}
A provider translates this to its own wire format.
"""

from __future__ import annotations

import copy
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol


class ProviderError(RuntimeError):
    pass


@dataclass(frozen=True)
class Usage:
    input: int = 0        # uncached input tokens
    output: int = 0
    cached: int = 0       # cache-read input tokens
    cache_write: int = 0  # tokens written to the prompt cache
    reasoning: int = 0    # only when the provider reports it separately; otherwise 0


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass(frozen=True)
class Turn:
    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: Usage
    model: str
    wall_s: float = 0.0
    # Backend metadata: source, mode, session id, exit code, reported cost, backend tool calls.
    meta: dict = field(default_factory=dict, compare=False)


class Provider(Protocol):
    name: str

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn: ...


class ScriptedProvider:
    """Replays fixed turns. For tests and harness checks only. It is not a model."""

    name = "scripted"

    def __init__(self, turns: list[Turn]):
        self._turns = list(turns)
        self.requests: list[dict] = []

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn:
        self.requests.append({"n_messages": len(messages), "tools": [t["name"] for t in tools]})
        if not self._turns:
            return Turn("GIVE_UP: script exhausted", (), Usage(), "scripted")
        return self._turns.pop(0)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str, *, api_key: str | None = None,
                 base_url: str = "https://api.anthropic.com", max_tokens: int = 2048,
                 timeout: float = 120.0, prompt_cache: bool = True, retries: int = 2):
        key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise ProviderError("ANTHROPIC_API_KEY is not set")
        self._key = key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.prompt_cache = prompt_cache
        self.retries = retries

    def _body(self, system: str, messages: list[dict], tools: list[dict]) -> dict:
        sys_block: dict = {"type": "text", "text": system}
        msgs = copy.deepcopy(messages)
        if self.prompt_cache:
            sys_block["cache_control"] = {"type": "ephemeral"}
            if msgs and isinstance(msgs[-1].get("content"), list) and msgs[-1]["content"]:
                # Breakpoint at end of history so each turn reuses the earlier prefix.
                msgs[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
        body: dict = {"model": self.model, "max_tokens": self.max_tokens,
                      "system": [sys_block], "messages": msgs}
        if tools:
            body["tools"] = tools
        return body

    def _post(self, payload: bytes) -> dict:
        headers = {"content-type": "application/json", "x-api-key": self._key,
                   "anthropic-version": "2023-06-01"}
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(self.base_url + "/v1/messages", data=payload,
                                         headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (429, 500, 502, 503, 529) and attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise ProviderError(f"HTTP {e.code}: {e.read()[:300]!r}") from e
            except urllib.error.URLError as e:
                raise ProviderError(f"network error: {e.reason}") from e
        raise ProviderError(f"gave up after retries: {last}")

    def turn(self, system: str, messages: list[dict], tools: list[dict]) -> Turn:
        payload = json.dumps(self._body(system, messages, tools)).encode()
        t0 = time.monotonic()
        data = self._post(payload)
        texts, calls = [], []
        for b in data.get("content", []):
            if b.get("type") == "text":
                texts.append(b.get("text", ""))
            elif b.get("type") == "tool_use":
                calls.append(ToolCall(b["id"], b["name"], b.get("input", {})))
        u = data.get("usage", {})
        usage = Usage(
            input=u.get("input_tokens", 0),
            output=u.get("output_tokens", 0),
            cached=u.get("cache_read_input_tokens", 0),
            cache_write=u.get("cache_creation_input_tokens", 0),
        )
        return Turn("\n".join(texts), tuple(calls), usage, self.model, time.monotonic() - t0)
