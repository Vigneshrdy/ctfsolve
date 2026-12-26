"""In-memory platform, container and model used by the engine tests. No network, Docker or tokens."""

from __future__ import annotations

import asyncio
import json
import urllib.request

from ctfsolve.play.backends import Done, Turn, Usage
from ctfsolve.play.types import Chal, ExecResult, Score, Submit, SubmitResult


class FakePlatform:
    base_url = "http://ctf.invalid"
    account = "user 1, team -"

    def __init__(self, chals: list[Chal], answers: dict[str, str]):
        self.chals, self.answers = {c.id: c for c in chals}, answers
        self.sent: list[tuple[str, str]] = []
        self.closed = False

    async def connect(self): pass

    async def download(self, dest):
        for c in self.chals.values():
            c.dir = dest / c.category / c.name
            c.dir.mkdir(parents=True, exist_ok=True)
        return list(self.chals.values())

    async def poll(self, fresh=()):
        return list(self.chals.values())

    async def submit(self, cid, flag):
        self.sent.append((cid, flag))
        if self.answers.get(cid) != flag:
            return SubmitResult(Submit.WRONG)
        self.chals[cid].solved = True
        return SubmitResult(Submit.CORRECT)

    async def is_solved(self, cid):
        return self.chals[cid].solved

    async def attempts(self, cid):
        return self.chals[cid].attempts, self.chals[cid].max_attempts

    async def identity(self):
        return self.account

    async def score(self):
        return Score("me", sum(c.points for c in self.chals.values() if c.solved), 1)

    async def close(self):
        self.closed = True


class FakeBox:
    """`outputs` maps a command to its output; `echo X` works too."""

    live = 0

    def __init__(self, work, outputs: dict[str, bytes]):
        self.work, self.services, self.outputs = work, [], outputs
        self.up = False

    async def start(self):
        self.up = True
        FakeBox.live += 1

    async def exec(self, cmd, timeout=60):
        assert self.up, "exec on a stopped box"
        await asyncio.sleep(0)
        if cmd.startswith("echo "):
            return ExecResult(0, cmd[5:].encode() + b"\n")
        return ExecResult(0, self.outputs.get(cmd, b"nothing\n"))

    async def stop(self):
        if self.up:
            FakeBox.live -= 1
        self.up = False


def call_tool(url: str, name: str, args: dict) -> str:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": args}}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, body), timeout=20) as r:
        return json.loads(r.read())["result"]["content"][0]["text"]


class FakeSession:
    """Plays a script of steps: ("run", cmd), ("submit", flag), ("say", text), or a ready-made event.

    After a stage-over message it answers with `note`. The real HTTP tool server is used."""

    note = "FACTS: tried things"
    usage = Usage(2, 100, 1000, 50)
    late_usage = False      # like Codex: tokens only with the last request of a message

    def __init__(self, stage, system, url, script):
        self.stage, self.system, self.url, self.script = stage, system, url, list(script)
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.messages: list[str] = []
        self.closed = False

    async def start(self, message):
        await self.send(message)

    async def send(self, message):
        self.messages.append(message)
        await self.inbox.put(message)

    def _turn(self, text="", stop="tool_use"):
        late = self.late_usage and stop == "tool_use"
        return Turn(Usage() if late else self.usage, self.stage.model, text, stop)

    async def events(self):
        while True:
            await self.inbox.get()
            over = False
            while self.script and not over:
                step = self.script.pop(0)
                if not isinstance(step, tuple):
                    yield step
                    continue
                kind, arg, *more = step
                if kind == "say":
                    yield self._turn(arg, "end_turn")
                    yield Done(arg)
                    break
                yield self._turn()
                if kind == "call":              # any tool: ("call", name, arguments)
                    kind, args = arg, more[0]
                else:
                    args = {{"run": "cmd", "submit": "flag"}[kind]: arg}
                reply = await asyncio.to_thread(call_tool, self.url, kind, args)
                self.messages.append(reply)
                over = "STAGE OVER" in reply
            else:
                yield self._turn(self.note, "end_turn")
                yield Done(self.note)

    async def close(self):
        self.closed = True
