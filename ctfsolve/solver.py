"""Single solver loop: model turns, tool execution, trimmed history, ladder decisions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .budget import Meter
from .ladder import Ladder, Rung
from .meta import ChallengeMeta
from .models import Provider, ProviderError
from .store import Store
from .tools import ToolBox

SYSTEM = (
    "You solve one authorized CTF challenge in an isolated sandbox at /challenge.\n"
    "Challenge: {name} (category: {category}). Flag format: {flag_format}.\n"
    "Act with tools, not prose. Keep outputs small. Record confirmed findings and dead ends with add_fact.\n"
    "Submit each candidate flag with submit_flag. Stop when submit_flag reports correct or already_solved. "
    "If the challenge cannot be solved, reply with GIVE_UP and the reason."
)
COMPACT_MIN = 400  # tool results shorter than this are never trimmed


@dataclass(frozen=True)
class Outcome:
    status: str          # solved | gave_up | no_action | budget | exhausted | error
    detail: str = ""
    flag: str | None = None


def compact_view(messages: list[dict], sha_by_id: dict[str, str], keep: int, block: int = 1) -> list[dict]:
    """Trim old long tool results to a pointer. The full text stays in the blob store (reversible).

    block > 1 moves the trim boundary in steps of `block` messages. Between steps the rendered prefix is
    unchanged, so a prompt cache can keep reading it; with block=1 the boundary moves every turn.
    """
    cut = max(0, len(messages) - keep)
    if block > 1:
        cut = (cut // block) * block
    view = []
    for i, m in enumerate(messages):
        if i < cut and isinstance(m.get("content"), list):
            blocks = []
            for b in m["content"]:
                tid = b.get("tool_use_id")
                if (b.get("type") == "tool_result" and tid in sha_by_id
                        and len(b.get("content", "")) >= COMPACT_MIN):
                    b = {**b, "content": f"[earlier output trimmed; {len(b['content'])} chars; "
                                         f"sha256={sha_by_id[tid]}; use read_output]"}
                blocks.append(b)
            m = {**m, "content": blocks}
        view.append(m)
    return view


def solve(*, meta: ChallengeMeta, ladder: Ladder, toolbox: ToolBox, meter: Meter, store: Store,
          provider_for: Callable[[Rung], Provider], flag_format: str,
          system_extra: str = "", compact_after: int = 6, compact_block: int = 1) -> Outcome:
    system = SYSTEM.format(name=meta.name, category=meta.category, flag_format=flag_format)
    if system_extra:
        system += "\n" + system_extra
    files = ", ".join(meta.files) or "none"
    messages: list[dict] = [{"role": "user", "content": [{"type": "text", "text":
        f"Begin. Files: {files}. Connection: {meta.connection or 'none'}."}]}]
    sha_by_id: dict[str, str] = {}
    tool_turns = 0
    gate_used = False

    while True:
        reason = meter.stop_reason()
        if reason:
            return Outcome("budget", reason)
        rung = ladder.rung
        view = compact_view(messages, sha_by_id, compact_after, compact_block) if compact_after else messages
        try:
            turn = provider_for(rung).turn(system, view, toolbox.schemas())
        except ProviderError as e:
            return Outcome("error", str(e))
        cost = meter.charge(turn.model, turn.usage)
        store.record_call(meta.id, turn.model, turn.usage, cost, turn.wall_s, turn.meta)

        blocks: list[dict] = []
        if turn.text:
            blocks.append({"type": "text", "text": turn.text})
        blocks += [{"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.args}
                   for tc in turn.tool_calls]
        if blocks:
            messages.append({"role": "assistant", "content": blocks})

        if not turn.tool_calls:
            if "GIVE_UP" in turn.text.upper():
                # Give-up is accepted only after one tool attempt, and the gate fires once.
                if tool_turns == 0 and not gate_used:
                    gate_used = True
                    messages.append({"role": "user", "content": [{"type": "text", "text":
                        "GIVE_UP is not accepted before a tool attempt. Use a tool now."}]})
                    continue
                return Outcome("gave_up", turn.text.strip()[:300])
            return Outcome("no_action", turn.text.strip()[:300])

        tool_turns += 1
        results: list[dict] = []
        new_info = False
        for tc in turn.tool_calls:
            r = toolbox.call(tc.name, tc.args)
            if r.solved_flag:
                return Outcome("solved", "platform-verified", r.solved_flag)
            results.append({"type": "tool_result", "tool_use_id": tc.id,
                            "content": r.text, "is_error": r.is_error})
            if r.sha:
                sha_by_id[tc.id] = r.sha
            new_info = new_info or r.new_info
        messages.append({"role": "user", "content": results})

        if ladder.observe(new_info=new_info) == "exhausted":
            return Outcome("exhausted", "stalled on the last rung")
