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

---

# Phase 3: infrastructure, dataset, config wizard, benchmark plan

Status: **infrastructure built and deterministically tested. No live model calls in this phase.** Tests: **75/75 pass** (62 prior, 13 new in `tests/test_phase3.py`). Repo: private GitHub, 11 commits before this phase.

## Changes

| Area | Change |
|---|---|
| Dataset | `lab/make_dataset.py`: 40 challenges `lab-04`..`lab-43`. Deterministic, own flags, known solutions. Difficulty 1 (12): one encoding (base64, hex, base32, rot13, reversed). Difficulty 2 (15): caesar shift or single-byte XOR + hex, prefix `CTF{` is the only hint. Difficulty 3 (13): three stacked layers. Each chain is round-trip checked before writing. Categories: `misc` and `crypto`. |
| Answers | `make_lab.py` and `make_dataset.py` now merge into `lab/answers.json` instead of overwriting it. The file is git-ignored. |
| Seeding | `seed.py` loads everything listed in `answers.json`. 43 challenges now on the lab CTFd. Second run reports all 43 as existing (idempotent). |
| Config wizard | `ctfsolve init`: writes a run config. Stores only the **name** of the token env var. Refuses non-local hosts without `--allow-remote`, non-http(s) URLs, token-looking names, network other than `none`, and overwrite without `--force`. |
| Detect | `ctfsolve detect`: CLI versions and login state. No account identifiers. |
| Run target | `ctfsolve run` reads the CTFd URL and token env name from the wizard config when flags are omitted. |
| Benchmark | `bench.py`: `--estimate` (no calls), `--resume DIR`, `--status DIR`, `--challenges`. A failing trial is recorded as `error` and the run continues. `trials.jsonl` is appended per trial, so a crash keeps finished work. Rows record the reported model IDs (Claude: real ID; Codex: not exposed) and CLI versions. Summary adds `reasoning` and `errors` columns. |
| Lab config | `lab/config.lab.json` default rung is `claude-cli`, `stateless`. |
| Tests | `tests/test_phase3.py` (13): wizard refusals and loadable output, dataset determinism and difficulty split, answer merge, error isolation and resume, estimate math. |
| Docs | `README.md` covers init, detect, run, bench, dataset, and the missing environments. |

## Telemetry separation (already in place; now surfaced)

Telemetry keeps input (uncached), cached read, cache write, output, and reasoning as separate fields. The budget meter counts input + cached + cache write + output, and does not count reasoning separately. Reported `cli_reported_api_equiv_usd` is an API-equivalent value. It is **not** a subscription charge and not a billed amount. The subscription meter has not been checked against our numbers.

## Model and CLI recording

- Claude: model ID is taken from the CLI's `modelUsage` key and stored per trial. Not yet verified across runs.
- Codex: the CLI does not expose the model name in its JSON events. The record says `codex-default`, which is a label we set, not an observed ID. Treat as unknown.
- CLI versions are recorded per run (`env.json`) and per trial (`cli_versions`).

## Codex fixed-overhead investigation (no new calls spent)

- Measured earlier: about 21.6k–28k input tokens per call for a minimal prompt, before any challenge content.
- `--ignore-user-config` raised input tokens rather than lowering them, so the default invocation was kept.
- Both Codex modes ran with the shell tool disabled. `backend_tool_calls` was 0 in all trials.
- No reduction found without changing the user's auth or config. Not pursued further. Do not bypass provider restrictions to lower this.

## Missing `ctfctl` and `search-writeups.sh` (needs your decision)

- `ctfctl` is not on this machine. No code found outside the skill text. `search-writeups.sh` has no file (only `SKILL.md` exists under `ctf-triage/`).
- Neither is used by this repo. The references are in your **global** skills under `~/.claude/skills`, not in this repo:
  - `ctf-tool-selection/SKILL.md:8` — `ctfctl doctor`
  - `ctf-triage/SKILL.md:13` — `scripts/search-writeups.sh`
  - `ctf-writeup-retrieval/SKILL.md:8` — `ctfctl search`
  - `ctf-event-context/SKILL.md:8` — `ctfctl event status`
  - `ctf-orchestrator/SKILL.md:10-12`, `references/cards.md:4` — `ctfctl event/triage/search/solve`
  - `ctf-artifact-triage/SKILL.md:12` — `ctfctl triage`
- Not fixed. Building a stand-in `ctfctl` would invent an unspecified tool. Editing global skills affects every project. Options: (a) remove or mark these references as not installed, or (b) provide the real `ctfctl` source if it exists somewhere else.

## Benchmark plan for approval (NOT run)

Dry-run output, `bench.py --estimate` (all 43 challenges):

| Plan | Trials | Expected billed tokens | Hard cap (trials × max_tokens 150k) |
|---|---|---|---|
| claude-stateless, all 43 | 43 | ~287k | 6.45M |
| claude-stateless + claude-resume, all 43 | 86 | ~587k | 12.9M |
| codex-stateless, all 43 (optional) | 43 | ~5.5M at the measured 127k/solve (estimate only) | 6.45M |

- "Expected" = trials × mean of the earlier measured trials. Those were all on the easy 3 challenges, so harder difficulties will probably cost more. Treat as a floor.
- "Hard cap" = the budget ceiling per trial. It is a bound, not a prediction.
- Billed tokens here include cache reads. Subscription meters count differently and have not been measured against these numbers.

Recommended order, pending approval:
1. **Pilot:** 9 challenges (3 per difficulty), `claude-stateless`, one rep. Expected ~tens of k billed tokens; hard cap 1.35M. Check solve rate by difficulty before going further.
2. **Full:** 43 challenges, `claude-stateless` plus `claude-resume` only if the pilot shows a meaningful gap.
3. Codex runs only if you want that comparison; they are roughly 19× more expensive per solve on the easy set.

## Category-specific environments (not built)

The plan is one sandbox image per category: pwn (gdb, pwntools), web (a local vulnerable service on an internal network), forensics (binwalk, volatility), crypto (python libs). None is built. The dataset above uses only the existing `ubuntu:24.04` image, and difficulty 2 and 3 do not need extra tools. Building images needs your go-ahead, since they add disk and build time.

## Limitations

1. Dataset challenges are generated encodings and simple ciphers. They are not realistic CTF challenges. Results will not transfer directly to real categories.
2. Difficulty bands are hand-chosen and not calibrated against human solve times.
3. No statistical tests. Plan uses n=1 per challenge; a meaningful comparison needs more reps.
4. Codex model ID is not observed (see above).
5. Subscription usage is not measured. All token numbers are reported by the CLIs, not by the subscription.
6. The wizard only validates the config. It does not test connectivity or the token (run `ctfsolve run` for that).

## Not done in this phase

- Live runs of any kind (by request).
- Category-specific environments.
- Fixes to global `ctfctl` / `search-writeups.sh` references (needs decision).

---

# Phase 3 pilot: claude-stateless, 9 challenges, live

Run: `data/bench/pilot-claude-stateless/` (git-ignored; `trials.csv`, `trials.jsonl`, `summary.csv`, `env.json`, `plan.json`).

**Setup.** Config `lab/config.bench.json`, rung `claude-cli` stateless. Model reported by the CLI on every trial: `claude-haiku-5-5`. CLI 2.1.339. Codex disabled. `ANTHROPIC_API_KEY` stripped from the child env, so no API key was used. Limits per trial: 8 turns, 600 s wall. Pilot-wide budget 150,000 billed tokens; each trial capped at what remained.

**Mix.** Three per difficulty; both categories present, but only `misc` and `crypto` (no pwn, web, or forensics in this dataset).
- d1 (one layer): lab-06 hex, lab-08 rot13, lab-09 reversed
- d2 (cipher, unknown key): lab-17 xor+hex, lab-20 shift, lab-27 xor+hex
- d3 (three layers): lab-31 reversed/shift/base64, lab-32 xor/hex/reversed, lab-34 rot13/base32/hex

## Per-trial results (measured)

| Challenge | Diff | Status | Billed | Model calls | Tool calls | Wall s | Detail |
|---|---|---|---|---|---|---|---|
| lab-06 | 1 | solved | 4,368 | 2 | 1 | 9.2 | |
| lab-08 | 1 | solved | 13,327 | 5 | 2 | 50.1 | |
| lab-09 | 1 | solved | 6,816 | 2 | 1 | 12.5 | |
| lab-17 | 2 | **gave_up** | 4,352 | 1 | 0 | 7.6 | first turn: said bash tool was missing; never used a tool |
| lab-20 | 2 | solved | 7,387 | 2 | 1 | 14.8 | |
| lab-27 | 2 | solved | 39,419 | 7 | 6 | 44.3 | |
| lab-31 | 3 | solved | 10,100 | 3 | 2 | 18.5 | |
| lab-32 | 3 | **budget** | 39,559 | 8 | 6 | 54.7 | `max_turns` (8), not tokens |
| lab-34 | 3 | solved | 23,791 | 6 | 5 | 34.2 | |

## Totals (measured)

- Solved **7/9** (78%). With n=9 the interval is wide; do not read this as a rate.
- Billed **149,119** of 150,000 pilot budget (99.4%). The pilot budget was not exceeded. No trial hit its per-trial cap. The graceful-stop path (`PilotBudgetExhausted`) is covered by tests but was not exercised live.
- Model calls 36, tool calls 24, wall 245.8 s total (mean 27.3 s per trial).
- Composition of billed tokens:
  - uncached input 100 (0.1%)
  - cache read 60,773 (40.8%)
  - cache write 58,819 (39.4%)
  - output 29,427 (19.7%)
  - reasoning 0 (not reported on this path)
- Cache hit ratio (read ÷ read+write): **50.8%**.
- Mean billed per solved trial by difficulty: d1 **8.2k** (3/3), d2 **23.4k** (2/3 solved), d3 **16.9k** (2/3 solved). Cost follows the number of calls more than the tier.

## Per-call evidence (store `model_call`, measured)

Cache write is about 1–3k per call. Cache read is usually a few thousand but falls back to ~936 on some calls. Example, lab-27 (7 calls), reads per call: 2,237 · 936 · 3,098 · 3,376 · 3,816 · 4,113 · 936. Writes per call: 1,304 · 930 · 1,856 · 2,147 · 2,646 · 3,049 · 3,068. Calls 2 and 7 miss almost entirely, so the growing transcript is only partly cache-readable and is often re-written.

This is the main cost mechanism in stateless mode: the prefix the cache can read does not reliably extend with the transcript. The exact cause of the full misses on calls 2 and 7 is not yet confirmed.

Earlier Claude resume probe (Phase 2, n=3): resume cache reads were about 80% of cache tokens vs about 46% for stateless. Resume totals were similar on the easy set, but the cache pattern is different. This is the first thing to test on the pilot.

## Failure reasons

1. **lab-17 false give-up on turn 1.** The model reported that bash was unavailable. The action protocol asks for JSON, and no tool was attempted. Harness accepted GIVE_UP immediately. Model echoed the `GIVE_UP:` prefix into its reason, so the detail reads `GIVE_UP: GIVE_UP: ...`. Cosmetic, not a code bug.
2. **lab-32 turn cap.** Three-layer chain (xor, hex, reversed). Used all 8 turns with 6 tool calls; still spent only 39.6k tokens. Turn cap is the binding limit, not the token budget.

## Analysis: bottlenecks

**Reliability** (7/9; both failures are harness or protocol issues, not missing tools):
- Premature GIVE_UP with no tool attempt. Fixable in the harness.
- Turn cap on three-layer chains. Each turn runs one action, so chains of 3 decodes need at least 4 calls plus exploration.

**Resource consumption:**
- Cache writes are 39% of billed. The transcript is re-written each turn because the cached prefix never grows with it. This is the largest lever.
- Output is 20%. Per-call output ranged from ~300 to ~2,000 tokens for single actions. The eight-field action schema is a likely cause; not yet measured.
- Uncached input is negligible (0.1%). Fixed overhead is no longer the problem for Claude; per-turn growth is.

**Environments:** no failure in this pilot was caused by a missing tool in the sandbox. The one tool-related failure was protocol confusion. Category-specific environments are **not needed on this evidence**. The pilot also covers no pwn, web, or forensics challenges, so it cannot rule them out for those categories.

## Recommended next phase (Phase 4): reliability and cache efficiency

Do not build environments or run the full 43 yet. In order:

1. **Test `claude-resume` on the same 9 challenges.** Cheap (about 60–70k tokens), tests the cache hypothesis directly, and uses the same budget. If reads dominate, resume becomes the default for multi-turn solves.
2. **Make stateless rendering cache-stable.** Keep an append-only, byte-stable transcript prefix, and compact only at fixed points. Track cache hit ratio as a first-class metric. Target well above 50%.
3. **Reject GIVE_UP before any tool call.** Re-prompt once with the tool contract. Strip the duplicated prefix.
4. **Slim the action schema.** Make only `tool` required and measure output share before and after.
5. **Turn cap for multi-layer chains.** Either raise `max_turns` for d3 (8 → 12) or allow one multi-command bash action per turn. Decide by measuring cost per solve.
6. **Re-run the same 9 challenges with two reps** (18 trials, about 300k tokens worst case at the same 150k-per-pilot budget). Compare before and after on identical challenges. Only then decide on the full 43.

Estimated cost of steps 1–6 together: one pilot-sized run per variant. Each run is capped at 150k total, so the total is bounded by the number of variants.

## Limitations of this pilot

- n=9, one rep per challenge. Solve-rate differences of one trial are noise.
- Only two categories (misc, crypto). No evidence about pwn, web, or forensics.
- The graceful budget-stop path was not triggered live.
- The per-call evidence comes from one model (haiku-5-5) and from the store's per-call rows. The output-per-call cause is not confirmed.
- Subscription usage was not checked against these numbers.
