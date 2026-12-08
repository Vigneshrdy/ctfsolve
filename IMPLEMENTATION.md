# Implementation Ledger: ctfsolve MVP

Status: **MVP milestone 1–8 (docs/06) implemented and tested. Stopped for review.**
Not done: live model runs (no API key), CTFd live check, benchmark harness, race rung.

## Run tests

```
cd /home/headcracked/proj/ctfd/test
python3 -m unittest discover -s tests -p "test_*.py" -v
```

48 tests. `tests/test_docker.py` needs the Docker daemon and the `ubuntu:24.04` image; it skips otherwise.

## Layout

| Path | Role |
|---|---|
| `ctfsolve/models.py` | Provider interface, normalized message blocks, Anthropic adapter, scripted provider |
| `ctfsolve/solver.py` | Single solver loop, history trimming (`compact_view`), stop conditions |
| `ctfsolve/tools.py` | 5 tools (bash, read_output, add_fact, submit_flag, read_skill if a skill exists) |
| `ctfsolve/output.py` | Head+tail shaping, binary stub, content-addressed full output, `read_output` |
| `ctfsolve/sandbox.py` | Hardened Docker exec (`docker` CLI, no SDK dependency) |
| `ctfsolve/verify.py` | Format and placeholder checks, dedupe, cooldown, `flags.jsonl` on platform confirmation |
| `ctfsolve/adapter.py` | `CTFdAdapter` (REST, lab allowlist) and `FakeAdapter` |
| `ctfsolve/ladder.py` | Escalation on stall, no race |
| `ctfsolve/budget.py` | Token, USD, turn, wall-clock limits. Prices come from config |
| `ctfsolve/store.py` | SQLite: challenge, fact, model_call, tool_run, submission, artifact |
| `ctfsolve/blobs.py` | Content-addressed blobs, memoized triage |
| `ctfsolve/triage.py` | Magic-byte identification, routing, skill lookup (description only in prompt) |
| `ctfsolve/runner.py` | Per-challenge pipeline |
| `ctfsolve/config.py`, `meta.py`, `__main__.py` | Config, challenge metadata, CLI |
| `lab/` | 3 authorized lab challenges (our own), `make_lab.py`, `answers.json` (outside challenge dirs), `config.lab.json` |
| `tests/` | `test_core.py` (26 unit), `test_providers.py` (fake HTTP), `test_docker.py` (real sandbox + e2e) |

## Decisions and why

1. **Stdlib only, zero dependencies.** Nothing to pin, nothing to audit. HTTP via `urllib`, Docker via the CLI, tests via `unittest`. Revisit only if a measured need appears.
2. **Own loop, no framework.** The loop is about 60 lines (`solver.py`). A framework would hide token accounting.
3. **Platform is the only verifier.** A flag counts only when the platform says `correct` or `already_solved`. Matches the earlier research.
4. **Ladder with no race.** The race is not implemented. It needs a benchmark to justify it, per the spec.
5. **Reversible trimming, not summarization.** Old long tool results become a pointer with a sha256. The full text stays in `blobs/`, so `read_output` can recover it.
6. **Repeat-call dedupe.** An identical bash call (same command and timeout) returns the earlier result without re-executing. Risk: a time-dependent command (for example a live service check) returns stale output. Ablation switch: `dedupe_repeats`.
7. **Output shaping.** Head 40 + tail 40 lines, plus sha pointer. Ablation switch: `shape_outputs` (off = 24 KB raw cap, the ctf-agent value).
8. **Sandbox hardening.** `--cap-drop ALL`, `no-new-privileges`, `--read-only` root, tmpfs `/tmp`, non-root (host uid), memory/CPU/pid limits, `--network none`. Network `host`/`bridge` refused in code. Only the challenge workspace is mounted. Verified by `test_docker.py`.
9. **Prompt caching.** Anthropic `cache_control` on the system block and the last history block. Ablation switch: `prompt_cache`.
10. **Prices and model IDs in config only.** An unpriced model records `cost=0` and increments `unpriced_turns`. It is never silently guessed.
11. **Skill use.** Only the one-line skill description enters the prompt. The full `SKILL.md` is read on request (`read_skill`) and capped at 8000 chars.
12. **Earliest-flag rule** (from `ctf-flag-verification`). Any flag-shaped text in command output goes to `candidates.jsonl` as `UNVERIFIED` before submission.
13. **Cooldown** `[0,30,120,300,600]` s by wrong count (from ctf-agent). Returns `cooldown` instead of sleeping, so the caller decides.
14. **Artifact layout** follows the existing skills: `.ctf-work/<slug>`-style work dir (`data/work/<id>/`), `flags.jsonl`, `candidates.jsonl`. `ctfctl` is not installed, so I did not depend on it.

## Verified (by running)

- 48/48 tests pass.
- Docker sandbox: exit codes and output preserved; timeout kills; workspace writable and visible on host; root FS read-only; no capabilities; runs as host uid; network `none` blocks egress to 1.1.1.1:80; output capped inside the container; forbidden networks refused.
- End to end on `lab-01`: scripted model → bash → candidate logged → `submit_flag` → platform (fake) `correct` → `flags.jsonl` written, challenge marked solved.
- Repeat-call dedupe works in a real run (1 repeat, 1 real execution).
- Turn budget stops the run and reports `max_turns`.
- Output shaping, measured on synthetic outputs (mechanical only; says nothing about solve accuracy):

  | case | raw bytes | shaping ON | shaping OFF (24 KB cap) |
  |---|---|---|---|
  | 20k-line log | 828,889 | 3,353 | 24,099 |
  | 300 KB single line | 300,000 | 3,126 | 24,099 |
  | 200 KB binary | 204,800 | 562 | 562 |
  | 30-char output | 36 | 36 | 36 |

  Trade-off: with shaping on, the model must call `read_output` to see the elided middle. That costs a turn. Its effect on accuracy is unmeasured.
- Anthropic adapter request shape, `cache_control` placement, usage parsing, retry on 429, no retry on 400, missing key error. Tested against a local fake server.
- CTFd adapter token header, JSON status mapping, lab-allowlist refusal. Tested against a local fake server.

## Not verified / blocked

| Item | Blocker | Next action |
|---|---|---|
| Real model behavior and token counts | No `ANTHROPIC_API_KEY` set. Config `rungs[0].model` is blank | Set key and model ID in config |
| CTFd field names and status values | No live CTFd instance here | Run a live check against a lab CTFd; field shapes are from the public API |
| Benchmark (docs/06 step 12) | Needs model runs and 30–50 challenges. Only 3 toy challenges exist | After review: build the challenge set, then harness |
| Race rung | Intentionally not built (needs benchmark evidence) | Add only if ablation shows gain |
| OpenAI-compatible provider | Not built | Add when a second provider is needed |
| `ctfctl` binary | Not installed; the skills reference it | Install or accept the skills' manual path |
| `ctf-triage/scripts/search-writeups.sh` | Referenced by the skill, file does not exist | Report to skill owner; not used here |
| Cost prices | Config `prices` is empty | Fill from provider pricing page |

## Known limitations (be explicit)

- `repeat-call dedupe` can return stale results for time-dependent commands.
- Sliding history trim changes older message content once they cross the window, so the prompt-cache prefix breaks at that point. The trade-off is unmeasured.
- Ladder stall signal is "no new output hash and no new finding for N turns". Untuned (N = 6).
- Container runs as host uid; if the host uid is 0 the non-root property does not hold. Document or enforce a non-zero uid.
- `ubuntu:24.04` has coreutils and bash only. Pwn, crypto and forensics tooling is not installed. A category image is needed before those challenges can be solved.
- Everything in `docs/04` remains an estimate until the benchmark runs.

---

# Phase 2: local Claude Code / Codex backends, lab CTFd, benchmark

Status: **implemented and run once, n=3 per config. Results are preliminary.** Tests: **62/62 pass**.

## What changed

| Area | Change |
|---|---|
| Backends | `ctfsolve/cli_backends.py`: `ClaudeCLIProvider`, `CodexCLIProvider`, `detect()`. Each CLI is a one-shot action function. Built-in tools are disabled, so the CLI cannot run commands or read challenge files. Output is a strict JSON action schema. |
| Session modes | `session: stateless` (full compacted transcript each call) or `resume` (CLI-native session id, sending only new tool results). Per rung in config. |
| Auth | Uses each CLI's own login. Does **not** read or copy credentials. Strips `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and related vars from the child env, so a stray key cannot switch to metered API billing. |
| Platform IDs | `challenge.json` gets `platform_id` (CTFd numeric id). Verifier and adapter send that, not the lab id. |
| Accounting | `model_call` gains `source, mode, session_id, exit_code, reported_cost_usd, backend_tool_calls`. Token fields come from CLI usage. |
| Adapter bug fix | `CTFdAdapter` GET requests sent no `Content-Type`. CTFd applies token auth only when the request is JSON, so GETs were treated as anonymous. Fixed, and the fake-server tests did not catch it. Found by hitting the real CTFd. |
| CTFd | `lab/ctfd/`: docker-compose (CTFd latest, MariaDB 10.11, Redis 4), bound to 127.0.0.1. `setup.sh`, `bootstrap.py` (finishes setup, creates API token, stores secrets in `.env` mode 600, never prints them), `seed.py` (seeds 3 challenges with flags and files, backfills `platform_id`, `--reset` deletes and reseeds). |
| Benchmark | `bench.py`: dry run by default, `--confirm` for live. Resets CTFd before each trial, gives each trial its own work dir and SQLite DB, writes `trials.jsonl` and `summary.csv`. |
| Tests | `test_cli_backends.py` (11, fake executables, no quota), `test_ctfd_integration.py` (3, real CTFd + Docker, scripted model). Existing 48 kept; one of them updated to use `platform_id`. |

## Missing dependencies investigated

- `ctfctl`: not installed, not present anywhere on disk (`find /` found nothing). The `ctf-orchestrator` and `ctf-triage` skills reference it. Not used. Needs the owner to install or remove the reference.
- `ctf-triage/scripts/search-writeups.sh`: the `ctf-triage` skill directory contains only `SKILL.md`. Not used.

## Environment (detected, no identifiers recorded)

- Claude Code 2.1.339, logged in via claude.ai, plan pro.
- Codex CLI 0.174.0, logged in via ChatGPT.
- Docker 26.1.5, ubuntu:24.04, ctfd/ctfd:latest, mariadb:10.11, redis:4.

## Measurements

All token counts are **measured** from CLI usage fields. CLI cost is the CLI's reported API-equivalent value. It is not what a subscription is billed. Billed tokens = input (uncached) + cache read + cache write + output.

**Fixed per-call overhead (probe, one tiny call, `--tools ""`):**

| Setting | Claude cache-creation tokens |
|---|---|
| Default settings (user CLAUDE.md, skills, MCP, settings loaded) | 63,036 |
| `--disable-slash-commands --strict-mcp-config --setting-sources "" --system-prompt ...` | 1,101 |

Codex fixed overhead per call: about 21.6k–28k input tokens (built-in instructions), with or without `--ignore-user-config`. We did not find a way to shrink it.

**Native resume vs stateless, Codex (controlled probe, same prompt):**

| Call | Input | Cached | Uncached |
|---|---|---|---|
| Fresh, stateless | 24,981 | 0 | 24,981 |
| Resume turn 2 | 50,017 | 24,960 | 25,057 |
| Resume turn 3 | 75,109 | 49,920 | 25,189 |

Resumed turns grow the total input by about 25k per turn. The prefix is cached but still counted. Stateless is cheaper in total tokens here.

**Benchmark, 3 lab challenges, 1 rep per config** (`data/bench/*/summary.csv`):

| Config | Solved | Billed tokens / solve | Total billed | Model calls | Mean wall (s) | Backend tool calls | Notes |
|---|---|---|---|---|---|---|---|
| claude-stateless (smoke run) | 3/3 | 6,679 | 20,037 | 8 | 12.8 | 0 | cache write 8,910 |
| claude-resume (matrix) | 3/3 | 6,964 | 20,893 | 7 | 10.2 | 0 | cache read 14,330, cache write 3,629 |
| codex-stateless (matrix) | 3/3 | 127,154 | 381,462 | 10 | 36.9 | 0 | input uncached 280,565, cached 99,840 |
| codex-resume (matrix) | **0/3** | n/a | 457,799 | 9 | 27.8 | 0 | all 3 stopped at the 150k token budget (`max_tokens`) |

Reading:
- On this setup Claude stateless and Claude resume are within noise of each other at n=3. Resume gave no clear win.
- Codex stateless costs about 19× Claude per solve here, mainly from the ~25k fixed overhead per call.
- Codex resume is clearly worse: the budget is exhausted after 3 calls because each resumed turn re-adds about 25k uncached tokens. Measured, not assumed.
- Both Codex modes disabled the shell tool. `backend_tool_calls` was 0 in every trial, so the CLI did not try to run commands on its own.

Live quota spent, approximately: smoke 20k billed + matrix 21k + 381k + 458k = about 880k billed tokens across 15 live trials, most of it cached. We did not check these against the subscription meter.

## Limitations (important)

1. **n=3 challenges, 1 rep.** These are toy base64/rot13 puzzles. Solve rates of 3/3 say nothing about harder categories. The differences in tokens are large and consistent, but nothing here is statistically tested.
2. Claude default model was not pinned. The probe reported a Haiku-class model. Record the model per run before comparing.
3. Codex model not pinned either. `model` is `codex-default` in the record.
4. `already_solved` is treated as correct. The benchmark avoids it by resetting CTFd before every trial. Any other use needs care.
5. The Codex resume result is a budget stop, not a wrong answer. A larger budget would change it. The budget is the control we chose.
6. CTFd field names checked against the live instance (CTFd 3.x), not against docs.
7. Pwn, crypto and forensics tooling is still not in the sandbox image.
8. Codex sessions from `--ephemeral`-less runs (the resume probe) are stored in the user's Codex home. Those probe sessions are left there. The benchmark resume runs are also persisted.

## Blockers / not done

- Race rung and OpenAI-compatible provider: not built (no measured need yet).
- Larger benchmark (30–50 challenges, multiple reps): needs more authorized challenges and a decision on subscription quota use.
- Claude resume vs stateless with more trials, and Codex with a higher budget: needs approval to spend more quota.
- Codex fixed overhead: no reduction found. Worth asking OpenAI or testing other feature flags.
