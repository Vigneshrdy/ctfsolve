"""Tool registry for the solver. Five tools; the skill file is read only on request."""

from __future__ import annotations

import os
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .blobs import Blobs
from .output import READ_MAX_CHARS, read_output, shape
from .store import Store
from .verify import CORRECT, Verifier

SKILL_MAX_CHARS = 8000
FACT_KINDS = ("finding", "dead_end", "hypothesis", "artifact")
FACT_MAX = 300

SCHEMAS = [
    {"name": "bash",
     "description": "Run a shell command in the sandbox (cwd /challenge; challenge files in /challenge/files). "
                    "Long output is shortened; the full text is kept and readable via read_output. "
                    "Pipe through head/grep to keep output small.",
     "input_schema": {"type": "object", "properties": {
         "cmd": {"type": "string"},
         "timeout_s": {"type": "integer", "minimum": 1, "maximum": 300}},
         "required": ["cmd"]}},
    {"name": "read_output",
     "description": "Read lines (text) or a 512-byte chunk (binary) of a stored output by its sha256.",
     "input_schema": {"type": "object", "properties": {
         "sha256": {"type": "string"},
         "start": {"type": "integer", "minimum": 1},
         "end": {"type": "integer", "minimum": 1}},
         "required": ["sha256"]}},
    {"name": "add_fact",
     "description": "Record a finding, dead end, hypothesis or artifact (max 300 chars). Facts survive context trimming.",
     "input_schema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": list(FACT_KINDS)},
         "summary": {"type": "string"}},
         "required": ["kind", "summary"]}},
    {"name": "submit_flag",
     "description": "Submit a candidate flag for platform verification. Only the exact flag text.",
     "input_schema": {"type": "object", "properties": {"flag": {"type": "string"}},
                      "required": ["flag"]}},
]
SKILL_SCHEMA = {"name": "read_skill",
                "description": "Read the full guidance file for this challenge's category. Use only when stuck.",
                "input_schema": {"type": "object", "properties": {}}}


@dataclass(frozen=True)
class ToolResult:
    text: str
    is_error: bool = False
    new_info: bool = False
    sha: str | None = None
    solved_flag: str | None = None


class ToolBox:
    def __init__(self, *, cid: str, sandbox, blobs: Blobs, store: Store, verifier: Verifier,
                 flag_re: re.Pattern, candidates_path: Path, skill_path: Path | None = None,
                 shape_outputs: bool = True, dedupe: bool = True, platform_id: str | None = None):
        self.cid = cid
        self.platform_id = platform_id
        self.sb = sandbox
        self.blobs = blobs
        self.store = store
        self.verifier = verifier
        self.flag_re = flag_re
        self.candidates_path = Path(candidates_path)
        self.skill_path = skill_path
        self.shape_outputs = shape_outputs
        self.dedupe = dedupe

    def schemas(self) -> list[dict]:
        return SCHEMAS + ([SKILL_SCHEMA] if self.skill_path else [])

    def call(self, name: str, args: dict) -> ToolResult:
        """Dispatch and record every call. bash also records its own row (with repeat detection)."""
        r = self._dispatch(name, args)
        if name != "bash":  # bash rows come from _bash, which knows whether the call was a repeat
            sig = hashlib.sha256(json.dumps([name, args], sort_keys=True, default=str).encode()).hexdigest()
            self.store.record_tool(self.cid, name, sig, r.sha, len(r.text), 1 if r.is_error else 0,
                                   is_repeat=False)
        return r

    def _dispatch(self, name: str, args: dict) -> ToolResult:
        if name == "bash":
            return self._bash(args)
        if name == "read_output":
            return self._read_output(args)
        if name == "add_fact":
            return self._add_fact(args)
        if name == "submit_flag":
            return self._submit(args)
        if name == "read_skill" and self.skill_path:
            return ToolResult(self.skill_path.read_text()[:SKILL_MAX_CHARS])
        return ToolResult(f"error: unknown tool {name!r}", is_error=True)

    def _bash(self, args: dict) -> ToolResult:
        cmd = str(args.get("cmd", "")).strip()
        if not cmd:
            return ToolResult("error: empty cmd", is_error=True)
        try:
            timeout = int(min(max(int(args.get("timeout_s", 60)), 1), 300))
        except (TypeError, ValueError):
            timeout = 60  # a bad model-supplied value must not crash the run
        sig = hashlib.sha256(f"bash\x00{cmd}\x00{timeout}".encode()).hexdigest()

        if self.dedupe:
            prior = self.store.prior_execution(self.cid, sig)
            if prior:
                out_sha, code = prior
                text, _ = shape(self.blobs.get(out_sha), self.blobs, enabled=self.shape_outputs)
                self.store.record_tool(self.cid, "bash", sig, out_sha, 0, code, is_repeat=True)
                return ToolResult(f"[identical call already ran; result repeated, not re-executed]\n{text}",
                                  sha=out_sha)

        res = self.sb.exec(cmd, timeout_s=timeout)
        self._note_candidates(res.stdout, cmd)
        text, sha = shape(res.stdout, self.blobs, enabled=self.shape_outputs)
        new_info = not self.store.output_seen(self.cid, sha)
        self.store.record_tool(self.cid, "bash", sig, sha, len(res.stdout), res.exit_code, is_repeat=False)
        if res.timed_out:
            prefix = f"[timed out after {timeout}s]\n"
        elif res.exit_code != 0:
            prefix = f"[exit {res.exit_code}]\n"
        else:
            prefix = ""
        return ToolResult(prefix + text, new_info=new_info, sha=sha)

    def _note_candidates(self, raw: bytes, cmd: str) -> None:
        """Earliest-flag rule: any flag-shaped text is logged as UNVERIFIED until the platform confirms it."""
        seen = set(self.flag_re.findall(raw.decode("utf-8", errors="replace")))
        if not seen:
            return
        self.candidates_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.candidates_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)  # owner-only
        os.fchmod(fd, 0o600)  # also tightens a pre-existing wider mode
        with os.fdopen(fd, "a") as f:
            for c in sorted(seen):
                f.write(json.dumps({"status": "UNVERIFIED", "candidate": c, "cmd": cmd[:200],
                                    "ts": time.time()}) + "\n")

    def _read_output(self, args: dict) -> ToolResult:
        sha = str(args.get("sha256", ""))
        try:
            text = read_output(self.blobs, sha, int(args.get("start", 1)),
                               int(args["end"]) if "end" in args else None)
        except (ValueError, FileNotFoundError) as e:
            return ToolResult(f"error: {e}", is_error=True)
        return ToolResult(text[:READ_MAX_CHARS])

    def _add_fact(self, args: dict) -> ToolResult:
        kind = args.get("kind")
        summary = str(args.get("summary", "")).strip()
        if kind not in FACT_KINDS:
            return ToolResult(f"error: kind must be one of {FACT_KINDS}", is_error=True)
        if not summary or len(summary) > FACT_MAX:
            return ToolResult(f"error: summary must be 1-{FACT_MAX} chars", is_error=True)
        self.store.add_fact(self.cid, kind, summary)
        return ToolResult("ok", new_info=(kind == "finding"))

    def _submit(self, args: dict) -> ToolResult:
        v = self.verifier.submit(self.cid, str(args.get("flag", "")), self.platform_id)
        text = v.status + (f": {v.reason}" if v.reason else "")
        return ToolResult(text, solved_flag=v.flag if v.status in CORRECT else None)
