# Unified Architecture

Design principle: **conventional code does everything it reliably can. The LLM runs only where judgment adds value, and escalates only when stalled.**

## 1. Layers

| # | Layer | Responsibility | LLM? | Reuses |
|---|---|---|---|---|
| L1 | Platform adapter | Login, list challenges, download files, submit flags | No | ctf-dl/ctfbridge shape, CTFd-Python REST |
| L2 | Ingest and state | Normalize challenges, persist state, dedupe | No | Own SQLite schema |
| L3 | Deterministic triage | Hash, file type, archive listing, metadata, category, connection info | No | `ctf-triage`, `ctf-artifact-triage` skills |
| L4 | Routing | Pick category workflow and skill, set budget | No (rules) | `ctfdex` regex classifier, `ctf-orchestrator` budgets |
| L5 | Knowledge | Retrieve up to 3 short similar solves | No | ctfdex FAISS + MiniLM, improved |
| L6 | Solve engine | Model ladder: solver attempts, stall detection, escalation | Yes | ctf-agent loop, pentest-copilot registry |
| L7 | Tool execution | Registry dispatch, sandboxed exec, truncation, loop guard | No | ctf-agent `tools/core.py`, pentest-copilot registry |
| L8 | Sandbox | Isolated container or SSH work host | No | ctf-agent Docker sandbox (hardened), work-host abstraction |
| L9 | Verification | Submit to platform, interpret status, dedupe, cooldown | No | ctf-agent submit path, `ctf-flag-verification` |
| L10 | Budget | Per-challenge token and dollar ceiling, stop conditions | No | Own, using `ctf-orchestrator` tiers |
| L11 | Observability | JSONL event log, cost per solve, human-review hooks | No | Own |
| L12 | Human gate | Approval before risky actions (network to non-target hosts, destructive ops) | No | Own |

**Rule:** only L6 calls an LLM by default. L4 can call a small model only when rules are ambiguous. Everything else is deterministic.

## 2. Flow

```mermaid
flowchart TD
    A[CTFd / platform] -->|L1 list + download| B[L2 ingest + state]
    B --> C[L3 deterministic triage]
    C --> D{L4 route}
    D -->|known category| E[category skill + budget tier]
    D -->|unknown| F[LLM classify, small model]
    F --> E
    E --> G[L5 retrieve <=3 examples]
    G --> H[L6 ladder rung 1: single solver]
    H --> I{stalled?}
    I -->|no| J[L7 tool exec in L8 sandbox]
    J --> H
    I -->|yes, budget left| K[L6 rung 2 / race N]
    K --> J
    H -->|candidate flag| L[L9 submit to platform]
    K -->|candidate flag| L
    L -->|correct| M[solved: cancel siblings, record]
    L -->|incorrect| N[cooldown, dedupe, continue]
    N --> H
    B -->|budget exhausted| O[human review queue]
```

## 3. The model ladder (core change vs ctf-agent)

| Rung | Trigger to enter | Solvers | Stops when |
|---|---|---|---|
| 0 | Challenge enters queue | none | Triage done, category routed |
| 1 | Routed | 1 solver, cheap model | Flag verified, or stall |
| 2 | Stall: no new tool facts in K turns, or repeated tool calls | 1 solver, stronger model, with the ledger from rung 1 | Flag verified, or stall |
| 3 | Stall again, budget allows | Race of N (N = 2 to 3), different models or techniques | First verified flag cancels siblings |
| 4 | Budget ceiling reached | none | Human review |

Stall signals (all deterministic, no LLM judge):
- No new fact recorded in the ledger for K turns (default K = 6).
- Loop detector fired (same tool signature 3 times, ctf-agent `loop_detect.py`).
- Two consecutive wrong submissions on the same candidate.
- Tool errors repeat with identical text.

**Expected effect** (estimate, not measured): most challenges that a single good solver can crack stop at rung 1. ctf-agent always pays for 5 runs. The ladder pays for about 1 run on those, and up to about 1 plus 2 to 3 on hard ones.

## 4. Data schemas

```sql
-- Challenge and budget state (SQLite, WAL mode)
CREATE TABLE challenge (
  id            TEXT PRIMARY KEY,       -- platform id
  platform      TEXT NOT NULL,
  name          TEXT NOT NULL,
  category      TEXT,                   -- normalized
  category_src  TEXT,                   -- 'platform' | 'rule' | 'llm'
  points        INTEGER,
  status        TEXT NOT NULL,          -- queued|triaged|solving|solved|review|dead
  rung          INTEGER DEFAULT 0,
  tokens_in     INTEGER DEFAULT 0,
  tokens_out    INTEGER DEFAULT 0,
  cost_usd      REAL DEFAULT 0,
  budget_usd    REAL NOT NULL,
  created_at    TEXT, updated_at TEXT
);

-- Structured facts, not transcript (the attempt ledger)
CREATE TABLE fact (
  id            INTEGER PRIMARY KEY,
  challenge_id  TEXT REFERENCES challenge(id),
  kind          TEXT NOT NULL,          -- hypothesis|tried|recovered|dead_end|artifact
  summary       TEXT NOT NULL,          -- <= 300 chars
  evidence_ref  TEXT,                   -- path or event offset, not inline bytes
  solver_id     TEXT,
  created_at    TEXT
);

CREATE TABLE submission (
  id            INTEGER PRIMARY KEY,
  challenge_id  TEXT REFERENCES challenge(id),
  flag_sha256   TEXT NOT NULL,          -- dedupe key
  status        TEXT NOT NULL,          -- correct|already_solved|incorrect|unknown
  created_at    TEXT,
  UNIQUE(challenge_id, flag_sha256)
);

CREATE TABLE artifact (
  sha256        TEXT PRIMARY KEY,       -- content-addressed cache
  path          TEXT NOT NULL,
  kind          TEXT,                   -- file type
  summary_json  TEXT                    -- deterministic triage output
);
```

Event log (JSONL, one line per event, append only):
```json
{"t":"2026-12-08T10:00:00Z","challenge":"c-42","rung":1,"ev":"tool","tool":"bash","in_tok":812,"out_tok":96,"cost":0.0031,"exit":0,"out_bytes":1420,"truncated":false}
```

## 5. Interfaces (Python, sketch)

```python
from typing import Protocol, Literal
from dataclasses import dataclass

@dataclass(frozen=True)
class Challenge:
    id: str; platform: str; name: str
    category: str | None; points: int
    description: str; files: tuple[str, ...]
    connection: str | None

class PlatformAdapter(Protocol):
    def list_open(self) -> list[Challenge]: ...
    def download(self, c: Challenge, dest: str) -> list[str]: ...
    def submit(self, c: Challenge, flag: str) -> Literal[
        "correct", "already_solved", "incorrect", "unknown"]: ...

class Tool(Protocol):
    name: str
    schema: dict                                  # JSON schema for the model
    async def run(self, args: dict, ctx: "Ctx") -> "ToolResult": ...

@dataclass(frozen=True)
class ToolResult:
    text: str                                     # already truncated, head+tail
    truncated: bool
    out_bytes: int

class Sandbox(Protocol):
    async def exec(self, cmd: str, timeout_s: int) -> "ExecResult": ...

class Solver(Protocol):
    id: str
    model: str
    async def step(self, ledger: list["Fact"], budget: "Budget") -> "Turn": ...

class Budget(Protocol):
    def charge(self, tokens_in: int, tokens_out: int, cost_usd: float) -> None: ...
    def exhausted(self) -> bool: ...
```

Key rule: **a solver receives the ledger (facts), not the transcript.** Transcripts stay on disk. The solver gets its last few turns plus the ledger.

## 6. Verification

- Only a platform `correct` or `already_solved` marks a challenge solved (ctf-agent `core.py:76-87`).
- Before submitting, normalize the candidate and check `flag_sha256` against `submission` to avoid resubmitting.
- Reject known placeholders (`CTF{flag}`, `CTF{placeholder}`) in code, not just prompt (the enforcement gap in ctf-agent `prompts.py:175`).
- Wrong-submit cooldown escalates (`[0, 30, 120, 300, 600]` s, from ctf-agent `swarm.py:153`).
- Local `flag_format` regex (ctfdex `main.py:2091-2103`, or CTFd's `flagFormat`) rejects impossible candidates before any network call.

## 7. Sandbox policy

| Setting | Default | Allowed override | Why |
|---|---|---|---|
| Network | bridge, outbound to target only | per-challenge allowlist | prevents accidental scanning |
| `seccomp` | Docker default | `unconfined` only for pwn/forensics, per challenge | ctf-agent uses unconfined everywhere |
| Capabilities | none | `SYS_PTRACE` for pwn, `SYS_ADMIN` only for disk forensics | least privilege |
| Memory | 4 GB | up to 16 GB | ctf-agent default is 16 GB |
| CPUs | 2 | per budget tier | |
| Workspace | rw bind, one per solve | none | |
| Distfiles | `:ro` | none | protect originals |
| Host filesystem | none | none | ctf-agent denies host tools in Claude path |

Run only against authorized CTF or lab targets. Keep the human gate (L12) for any target outside the competition scope.

## 8. Proposed repository structure

```
ctf-solver/
├── pyproject.toml
├── README.md
├── config/
│   ├── default.yaml              # budgets, ladder thresholds, models
│   └── categories.yaml           # category -> skill, tools, caps
├── src/ctfsolve/
│   ├── __main__.py               # CLI entry
│   ├── model.py                  # Challenge, Fact, Budget, ToolResult dataclasses
│   ├── adapters/
│   │   ├── base.py               # PlatformAdapter protocol
│   │   ├── ctfd.py               # REST: /api/v1/challenges, /challenges/attempt
│   │   └── fake.py               # for tests and benchmarks
│   ├── triage/
│   │   ├── deterministic.py      # hash, file type, archive listing
│   │   └── route.py              # rule-based category routing
│   ├── knowledge/
│   │   ├── build.py              # mine writeups -> dataset.jsonl
│   │   └── retrieve.py           # FAISS + MiniLM, max 3 examples, capped
│   ├── solve/
│   │   ├── ladder.py             # rung logic, stall detection
│   │   ├── solver.py             # LLM step, one backend
│   │   ├── backends/
│   │   │   ├── claude_sdk.py
│   │   │   └── codex_cli.py
│   │   └── prompts/              # short, category-specific
│   ├── tools/
│   │   ├── registry.py           # schema generation, dispatch
│   │   ├── core.py               # bash, read_file, submit_flag, ledger_add
│   │   └── output.py             # head+tail truncation, binary stub
│   ├── sandbox/
│   │   ├── docker.py             # aiodocker, hardened defaults
│   │   ├── ssh.py                # remote work host
│   │   └── images/Dockerfile
│   ├── verify/
│   │   ├── submit.py             # dedupe, cooldown, status mapping
│   │   └── placeholders.py
│   ├── budget.py                 # per-challenge ceilings
│   ├── store.py                  # SQLite schema above
│   └── obs.py                    # JSONL event log, cost report
├── skills/                       # symlink or path to ctf-* skills
├── tests/
│   ├── test_ladder.py
│   ├── test_truncation.py
│   ├── test_submit.py
│   └── test_budget.py
└── bench/
    ├── challenges/               # authorized, known-solution set
    ├── run.py
    └── report.py
```

Single package, no plugin framework. Add directories only when a second implementation exists.

## 9. What the framework deliberately does not do

- No coordinator LLM. Scheduling is a loop in Python.
- No chat-history replay. Solvers get the ledger plus recent turns.
- No always-on race. Racing is rung 3 only.
- No untracked network egress. Outbound traffic goes through the sandbox policy.
- No solver writes directly to the platform. Only `verify/submit.py` submits.
