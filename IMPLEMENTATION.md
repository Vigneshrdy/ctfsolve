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

---

# Phase 4: platform-id cleanup, resume pilot, harness fixes, v2 pilot

Tests: **94/94 pass** (`tests/test_phase4.py` now has regression tests for every fix below). Live spend this phase: resume pilot 152,674 billed tokens; v2 pilot 151,023; plus two small probes (cost probe ~1k tokens, schema probe ~3.5k) outside the pilot budget. Both pilots are capped at 150k total per the request, and both exceeded it by one turn (see Budget section).

## 1. Platform-id cleanup (done)

- Platform-assigned ids moved from `challenge.json` to `lab/runtime/platform_ids.json` (git-ignored). `ChallengeMeta.load` rejects a `platform_id` key inside a definition.
- The seeder writes the runtime map. The bench and `ctfsolve run` read it. `run` refuses to submit when a challenge has no platform id.
- 43 committed `challenge.json` files were stripped of the key; their content is otherwise unchanged.
- Tests: definitions carry no ids; a loader rejects embedded ids; map round trip.

## 2. Resume pilot (claude-resume, same 9 challenges, same model, 150k total)

Run before any harness fix, so it uses the same harness as the stateless baseline. Same config, same challenges, same order.

## 3. Comparison (measured)

All three rows use the same nine challenges and claude-haiku-5-5. Billed = input (uncached) + cache read + cache write + output. Cache hit ratio = read / (read + write).

| Run | Solved | Billed | Wall s | Model calls | Cache read | Cache write | Hit ratio | Output | API-equiv cost* |
|---|---|---|---|---|---|---|---|---|---|
| stateless baseline (pre-fix) | 7/9 | 149,119 | 245.8 | 36 | 60,773 | 58,819 | 51% | 29,427 | $0.0271 |
| resume (pre-fix harness) | 7/9 | 152,674 | 189.1 | 35 | 106,014 | 24,664 | 81% | 21,908 | $0.0170 |
| v2 stateless (all harness fixes, block compaction 8) | 7/9 | 151,023 | 199.8 | 34 | 81,921 | 52,465 | 61% | 16,519 | $0.0196 |

\* API-equivalent value reported by the CLI. Not a subscription charge.

Per trial (solved/billed):

| Challenge (diff) | stateless baseline | resume | v2 stateless |
|---|---|---|---|
| lab-06 (1) | solved 4,368 | solved 4,512 | solved 15,253 |
| lab-08 (1) | solved 13,327 | solved 7,541 | solved 6,181 |
| lab-09 (1) | solved 6,816 | solved 7,232 | solved 6,054 |
| lab-17 (2) | **gave up** 4,352 | solved 8,110 | solved 7,189 |
| lab-20 (2) | solved 7,387 | solved 8,250 | solved 4,294 |
| lab-27 (2) | solved 39,419 | solved 25,363 | solved 18,112 |
| lab-31 (3) | solved 10,100 | solved 30,139 | solved 16,061 |
| lab-32 (3) | budget (turns) 39,559 | budget (turns) 41,566 | budget (turns) 48,960 |
| lab-34 (3) | solved 23,791 | **budget (tokens)** 19,961 | **budget (tokens)** 28,919 |

What the numbers say, and what they do not:
- **Solve rate:** 7/9 in all three. The two misses differ by run: lab-32 hit the turn cap in all three; lab-34 was solved by baseline but cut off by the pilot budget in both later runs.
- **Pilot-budget order effect (confound):** the pilot-wide cap is spent in trial order. Whatever runs before lab-34 decides how much it gets. Its remaining budget was 17,287 in resume and 27,896 in v2. These two stops measure the budget, not the solver. This is a flaw in the comparison design, not just noise.
- **Cache:** resume reads 81% of cache tokens against 51% for stateless. Resume reduces cache writes by 58% (58.8k → 24.7k). This is the largest measured difference. It is consistent with the transcript-edit explanation below.
- **Output:** resume and v2 both produce less output than the baseline (−26% and −44%).
- **Cost:** on the corrected basis (see Fix 5), resume is the lowest (\$0.0170), then v2 (\$0.0196), then baseline (\$0.0271). The differences are on n=9 trials with the budget confound, so they are directional only.
- **Wall time:** resume 189 s, v2 200 s, baseline 246 s. Differences are small and not tested.
- **Budget termination:** each pilot finished one turn over 150k (+2,674 resume, +1,023 v2). The meter checks after each turn, so the last trial can exceed its cap by one call. The mocked test in `test_phase4.py` covers the stop path; the live overshoot is real.
- **Subscription consumption: unknown.** The CLI reports per-call tokens and an API-equivalent cost, but no subscription meter reading. Nothing here measures the subscription, so it is not reported.

## 4. Investigations (from existing logs, plus two probes)

### 4a. Premature GIVE_UP (lab-17, baseline)
- Model said: "I cannot execute commands in this environment because the bash tool is missing." It made 0 tool calls, then gave up on turn 1.
- Cause: the system prompt said "act with tools" but never explained the reply format. The CLI runs with `--tools ""`, so the model saw no tools and concluded none existed. Its only way out was GIVE_UP, which the solver accepted immediately.
- Fixes: (1) the CLI system prompt now states that there are no native tools and that the reply is one structured action (`ACTION_PROTOCOL`); (2) GIVE_UP is rejected once before any tool attempt (`solver`).
- Evidence: v2 solved lab-17 in 2 calls. This is one trial. The gate is not logged, so I cannot confirm it fired.

### 4b. Action-schema overhead (measured before changing)
Probe: same prompt, 3 calls each, output tokens:

| Schema | Output tokens per call | Tools chosen |
|---|---|---|
| full (9 fields, all required) | 657, 539, 594 (mean ~597) | bash ×3 |
| slim (only `tool` required) | 114, 106, 114 (mean ~111) | bash ×3 |

The model filled every required field, including free text, so the schema cost about 480 output tokens per call on this prompt. Changed to `required: ["tool"]`. In the pilot, output fell 29.4k → 16.5k (v2 vs baseline), but v2 also changed other things, so this is not attributed to the schema alone.

### 4c. Transcript stability and cache
- Code path: stateless mode renders the whole history each turn. `compact_view` trims older tool results once the history passes `compact_after`. Each new turn moves the trim boundary by one message, which edits text in the middle of the prompt, so the cache can only read up to that point.
- Per-call evidence (lab-27, baseline): reads fell back to ~936 on calls 2 and 7. Those are full misses.
- Fix: `compact_block` moves the boundary in steps. Measured edit counts over 11 transitions: block 1 → 10 edits, block 4 → 5, block 8 → 2. These are counts of prompt edits, not cache measurements.
- v2 used block 8. Cache hit ratio rose to 61% (from 51%), but lab-27 took only 4 calls and one call still missed (1,010 reads). Too few calls to attribute the rise to the block change. Resume, which never edits history, reached 81%.

### 4d. Turn-cap failure (lab-32), separate from capability
- Baseline logs held only bash rows. Eight model calls but six logged tool runs: two non-bash calls were invisible (`read_output`, `add_fact`). Fixed: every tool call is now recorded.
- Resume run (all 8 calls bash, pre-fix logging): one call returned exit 127 (command not found), one exit 1, one returned 28,566 bytes, and the rest exploratory.
- v2 run: 8 calls, 1 `read_output`, one exit 127 again.
- **Environment gap, not capability:** `python3` and `xxd` are missing from `ubuntu:24.04`. Exit 127 happened in 2/24 baseline bash calls, 3/28 resume bash calls. The commands themselves were not stored (only a hash), so I cannot name them.
- Conclusion: lab-32 needed more than 8 single-action turns. Missing tools in the sandbox consumed some of them. The model's ability on this challenge is not separated from the environment and turn cap by these runs.

## 5. Harness fixes (each committed separately, each with regression tests)

| # | Fix | Test | Commit |
|---|---|---|---|
| 1 | CLI system prompt states the reply format (no native tools) | `test_claude_system_prompt_states_reply_format` | explain action format to claude cli |
| 2 | GIVE_UP rejected once before any tool attempt | `GiveUpGateTest` (3 tests) | reject give up before a tool attempt |
| 3 | Every tool call recorded in `tool_run` | `test_every_tool_call_is_recorded` | record every tool call |
| 4 | Block compaction (`compact_block`, default 1) | `CompactionStabilityTest` (edit counts) | compact history in blocks |
| 5 | Resume cost is per-call (running total differenced) | `ResumeCostTest` | fix resume cost to per call |
| 6 | Only `tool` required in action schema | `ActionSchemaTest` | make only tool required in action schema |
| 7 | Pilot budget arithmetic extracted; graceful stop | `BudgetTerminationTest` (mocked) | test graceful budget stop |

**Fix 5 is a correction to earlier numbers.** The CLI reports a running session total in resume mode (probe: two identical tiny calls gave \$0.000124 then \$0.000255). Summing per-call values overstated resume cost. For the resume pilot the stored sum is \$0.0475 and the corrected total is \$0.0170 (2.8× lower). **The Phase 2 resume cost figures were very likely summed the same way and are probably overstated too. They have not been re-measured.**

Attribution: the v2 run combines fixes 1, 2, 3, 6 and 4 (block 8). The stateless baseline did not have them. I did not run one pilot per fix, so the v2 effects are not separated. Each fix's own test shows it does what it says. Whether it improved solving is not separately measured.

## 6. Budget termination (mocked tests)

- `pilot_limit`: returns the configured cap, or the pilot-wide remainder if smaller; raises `PilotBudgetExhausted` when spent. Tested directly.
- Solver: with a mocked provider that costs 110 tokens per turn against a 100-token cap, the solver stops after the crossing turn, reports `budget/max_tokens`, and makes no further call. Tested.
- Live: both pilots ended with a budget stop inside a trial, and both overshot by one turn. The graceful-stop path is covered by mocks. The live overshoot is a known limitation of the per-turn check.

## 7. Remaining issues

1. **Command-not-found in the sandbox.** `python3`, `xxd`, `openssl` are missing from the image. ~10% of bash calls. Not fixed: changing the image affects all future runs and needs a separate, attributable step and your decision.
2. **Commands are not stored.** `tool_run` keeps only a hash. Auditing failures needs the command text (store it as a blob).
3. **Gate firings are not logged.** Add a counter in the turn metadata.
4. **Pilot-wide budget is order-dependent.** It makes late trials (lab-34 here) depend on earlier spend. Use per-trial caps with equal allocation for fair comparisons.
5. **Budget overshoot by one turn** on every pilot. Fix needs a pre-call estimate; not done.
6. **Phase 2 resume cost figures** are overstated (fix 5). Not re-measured.
7. **`tool_calls` now counts every tool call.** Earlier pilot numbers counted only bash. The per-trial tables above use the same field, so compare within a table only.
8. **Codex**: shared action schema changed (fix 6); Codex is disabled and has not been measured with the new schema.
9. **Subscription consumption**: unknown.

## 8. Benchmark limitations

- n=9, one rep. Differences of one trial are noise. No statistical tests.
- One model (`claude-haiku-5-5`). Results may not transfer to other models.
- The nine challenges are encodings and simple ciphers (categories `misc` and `crypto`). Results say nothing about web, pwn, reverse engineering or forensics. Do not assume they transfer.
- Difficulty bands are my own labels. They are not calibrated.
- The pilot-wide budget confounds order (remedy above).
- Cost is the CLI's API-equivalent value, not a bill.

## 9. Proposed diverse fixtures (not built)

Each fixture should be self-contained (no internet), deterministic from a seed, with its own known flag, and runnable in the existing sandbox or a clearly stated extra image.

| Category | Fixture idea | Needs in sandbox | Why it helps |
|---|---|---|---|
| web | Small HTTP app with a login-bypass or SQL injection; flag in a DB row. Run as a second container on an internal network. | Python stdlib HTTP client (present: `python3` would need installing) | Tests network access and HTTP reasoning, not local shell tricks |
| pwn | 32-bit ELF with a stack overflow into a `win()` function; flag in a file the binary reads. | `gcc` or a prebuilt binary; `checksec`-style inspection optional | Tests exploit development; currently no such category |
| reverse | Small crackme: a check routine over the input, flag derived from it. | `python3` or `objdump`/`gdb` | Tests reading code, separate from encodings |
| forensics | PCAP with the flag in an HTTP stream; PNG with the flag in LSBs. Generated with the stdlib (`struct`, `zlib`). | `python3`, or `tshark` | Tests file-format analysis |
| crypto (non-encoding) | RSA with small primes or a small public exponent; flag encrypted as an integer. | `python3` (for big integers) | Tests a math attack, not string ops |

Recommended order: **reverse and crypto first**, because they need only `python3`, which the sandbox lacks. Installing `python3` in the sandbox is a prerequisite for most of them, so that decision comes first. Web and pwn need a second container or a compiler and are larger tasks.

## 10. Recommendations (for your decision)

1. **Decide on the sandbox image** (`python3`, `xxd`, `openssl`). This is the top reliability issue and is cheap to fix once you approve.
2. **Next pilot: resume with the v2 harness fixes**, using per-trial caps instead of a pilot-wide cap. This tests whether the cache advantage of resume and the protocol fixes combine. It spends another ~150k billed.
3. Add command text and gate counters to telemetry before the next pilot, so failures can be audited.
4. Build the fixtures in the order above once the sandbox has `python3`.
5. Do not run the 43-challenge benchmark until (1) and (2) are settled.

## 11. Not done in this phase

- Full 43-challenge benchmark (by request).
- Global skill references (`ctfctl`, `search-writeups.sh`) (by request).
- Sandbox image change (decision needed).
- Per-fix ablation pilots (would cost ~150k each).
- Fixtures other than the encoding set (proposed only).

## Phase 5: Kali sandbox, budget fairness, audit, offline fixtures

### Sandbox migration (measured)
- Base: `kalilinux/kali-rolling@sha256:007d88a0c53beea522372fcb259cf07e2134e1fbeb10ac5dcfdaf2b56a3ee8cd` (pulled 2026-12-08).
- Built image: `ctfsolve-sandbox:kali-2026.1`, ID `sha256:765c0e745772f8847faa579d136830bf16665f77a651f5dc2f6eed85f808390d`.
- Explicit packages: `python3`, `xxd`, `openssl`, `file`, `binutils`, `bsdextrautils`, `unzip`. Full list with versions: `sandbox/packages.lock.txt` (111 packages). Python 3.14.10, OpenSSL 3.6.5.
- Same isolation as before: `--network none`, cap-drop ALL, no-new-privileges, read-only root, tmpfs /tmp, memory/CPU/pid limits, only the workspace mounted.
- Smoke tests (`tests/test_sandbox_deps.py`) pass for each tool. The `command_not_found` failures from Phase 4 are gone: 0 in both pilots.
- Environment note: the shell's `DOCKER_HOST` pointed at a stale rootless Podman socket. Docker worked via `/var/run/docker.sock`. Not changed in the user's profile.

### Budget allocation (fixed)
- Old: each trial capped at `min(configured cap, pilot remainder)`. The first trial could take the whole pool.
- New: `pilot_limit` gives each trial a fair share, `remaining // trials_left`, capped by the configured limit. Unused budget rolls forward.
- Recorded per trial: `token_limit` and `overshoot` (billed − cap, the final call's excess). The meter checks after each turn, so overshoot cannot be avoided without predicting the next call's size. It is kept and reported.
- Regression tests: `tests/test_phase5.py`.

### Execution audit
- `ctfsolve/audit.py`: one JSONL record per sandbox command, written to `work/<cid>/audit.jsonl` (git-ignored). Fields: UTC timestamp, duration_ms, exit_code, timed_out, truncated, reason (ok | nonzero_exit | command_not_found | timeout | output_capped), command sha256 prefix, redacted command (≤400 chars). Plus a `run_end` record with the solver status.
- Redaction masks `*_TOKEN=`, `*_SECRET=`, `*_PASS*=`, `*_KEY=` style assignments, bearer and X-API-Key headers, and flag-shaped strings. A bug (`PASS=` not matched) was caught by a test and fixed before the pilots.
- Raw stdout is not logged; it stays in the blob store as before.

### Regression tests added
- GIVE_UP gate, budget stop mid-solve, and tool logging: already in `test_phase4.py` (unchanged).
- Missing dependencies: `test_sandbox_deps.py`.
- Cache accounting (Claude cache read/write map to usage, each billed once; reasoning not billed) and session isolation (a second provider never resumes the first session; resume sends only new messages): `tests/test_cache_session.py`.
- Budget fair share and overshoot: `tests/test_phase5.py`.
- Suite: 117 tests, all passing (Docker tests included, run against the Kali image).

### Pilots (same nine challenges, claude-haiku-5-5, 150k pilot-wide budget, fair share per trial, one run each)
Challenges: lab-06, 08, 09, 17, 20, 27, 31, 32, 34. Config: `lab/config.bench.nocompact.json` (`compact_after: 0`) for the mode comparison.

| Run | Solved | Termination | Billed | Output | Cache read | Cache write | API-equiv $ | Mean wall | Bash exit≠0 |
|---|---|---|---|---|---|---|---|---|---|
| stateless, no compaction | 8/9 | 8 solved, 1 budget (lab-32) | 132,587 | 15,788 | 76,384 | 40,315 | 0.0167 | 18.1 s | 0 of 21 |
| resume, no compaction | 7/9 | 7 solved, 2 budget (lab-09, lab-32) | 132,483 | 13,372 | 95,897 | 23,132 | 0.0123 | 17.2 s | 1 of 24 (nonzero) |
| stateless, compaction (block 8) | 8/9 | 8 solved, 1 budget (lab-32) | 135,377 | 14,917 | 78,841 | 41,519 | 0.0166 | 23.7 s | 1 of 21 (nonzero) |

Per-trial rows: `data/bench/p5-*/trials.csv` (git-ignored). Summaries: `summary.csv` in each directory.

Per-trial detail for the no-compaction pair:

| Challenge | Stateless | Resume |
|---|---|---|
| lab-06 | solved, 10,452 | solved, 6,628 |
| lab-08 | solved, 6,273 | solved, 6,479 |
| lab-09 | solved, 6,664 | budget, 22,594 (cap 19,556, overshoot 3,038) |
| lab-17 | solved, 9,565 | solved, 9,738 |
| lab-20 | solved, 6,893 | solved, 4,301 |
| lab-27 | solved, 15,847 | solved, 23,688 |
| lab-31 | solved, 19,058 | solved, 9,955 |
| lab-32 | budget, 41,381 (cap 37,624, overshoot 3,757) | budget, 34,425 (cap 33,308, overshoot 1,117) |
| lab-34 | solved, 16,454 | solved, 14,675 |

### Interpretation (limits stated)
- Stateless vs resume: solve rate differs by one challenge (lab-09) out of nine, one run each. Not significant.
- Resume reads more from cache (81% of cache-eligible input vs 65%). Billed totals are almost identical. Resume is cheaper in API-equivalent cost ($0.0123 vs $0.0167), but that figure is the CLI's estimate.
- Both arms hit the cap on lab-32. The cap was a fair share of the remainder, so this measures a per-trial allocation limit, not capability.
- Compaction (stateless, block 8): no measurable effect on solve rate, billed total, or cost at n=9. Wall time was higher in this run (23.7 s vs 18.1 s), which is within the spread seen across runs. The one nonzero exit is a single bash call.
- Subscription consumption: not measured. API-equivalent cost is not subscription usage.

### Limitations
- n=9, one repetition per arm. No confidence intervals.
- Tool-call and exit-code counts come from the audit log, which only exists for runs after commit `2f52a1e`. The two no-compaction pilots and the compaction pilot all post-date it.
- Overshoot is unavoidable with a post-turn meter. Only reported.
- Fixtures below are not yet tested against a model.

### Offline fixtures (built, not yet benchmarked)
- `fixtures/build.py` writes four deterministic, self-authored challenges into `fixtures/challenges/` (no flags or answers in them): `fx-crypto-01` (repeating-key XOR), `fx-crypto-02` (RSA e=3, small message), `fx-rev-01` (table-driven key checker, Python), `fx-rev-02` (stack-VM bytecode, Python).
- Expected flags live only in `fixtures/evaluator/answers.json` (git-ignored, regenerated by `build.py`).
- `fixtures/solve_ref.py` holds reference solvers that read only challenge files. All four recover the flag (`tests/test_fixtures.py`). These are verification tools, not model inputs.
- Not yet covered: forensics, web, pwn. No compiled binaries (no compiler in the sandbox image).

### Outstanding issues
- Kali image: `python3`, `openssl`, etc. are pinned by version in `packages.lock.txt`, but the base digest is the only pin on the image itself. Rebuilds with the same digest can still pull newer packages from apt. Pin apt snapshot if strict reproducibility is needed.
- `ClaudeCLIProvider` creates a scratch directory per provider and never removes it (ResourceWarning in tests).
- Commands are recorded in the audit log now, so the Phase 4 "command text not stored" issue is resolved for pilots after this phase.
- Global `ctfctl` / `search-writeups.sh` references still pending a decision. Not touched.
- Full 43-challenge benchmark not run (per request).

## Phase 6: CTF collection import, local instances, platform integration

### 1. Housekeeping
- Gitleaks, full history (36 commits at the time): no leaks. Working tree: one hit, `lab/ctfd/.env` (CTFd lab secrets). It is git-ignored and untracked.
- Tracked files checked for runtime maps, audit logs, answer keys, databases and env files: none tracked.
- Suite before push: 125 passing. Phase 5 commits pushed: `e18a001..e7f7208` on `origin/main`.

### 2. Collection import
Source: `~/ctf` (read only; nothing is written there). Three structured roots (`challenges/`, `no-mac/challenges/`, `tu/challenges/`), CTFd exports in `.ctf-work/`, L3mon verified flags in `writeups/README.md`, and the four Phase 5 fixtures.

| Measure | Count |
|---|---|
| Discovered (records + skipped) | 117 (collection 113, fixtures 4) |
| Unique challenges | 74 |
| Duplicates (identical content, same title and attachment hashes) | 6 |
| Importable and published | 56 (52 collection, 4 fixtures) |
| Incomplete (not published) | 18 |
| Skipped entries | 37 |
| Deployable (local Dockerfile) | 1, not deployable under the hardened profile (see section 3) |

Skipped, with the exact reason recorded in `manifest.json`:
- 31 loose working folders (`ch*`, `undertow`, `larp`, ...): no README and no CTFd export.
- 3 `.ctf-work` folders with free-text `challenge.txt` and working files, no metadata.
- 2 `Challenge Index` READMEs: index pages, no `**Category:**` line.
- 1 Dockerfile without a README (`no-mac/polypwn_work`): reported, not imported.

Incomplete (not published), with reasons:
- 13 with no known flag. These are tu "Unsolved, with leads" challenges and two CTFd exports (emulaSON, Passgen Epoch, Lemon Grove, Oracle's Lattice, No Return Address). No flag is invented.
- 5 L3mon challenges known only from the writeups index (verified flag, no descriptor, no attachments, no points).

Metadata rules:
- Title, category, points, description, attachments, services and `Originally from` lines come from the README or export. Nothing is guessed.
- Categories normalise to the platform set (`crypto`, `pwn`, `reverse`, `web`, `forensics`, `misc`, ...). The original label is kept, and `category_mapped` is false when the mapping fell back to `misc` (`Car`, 6 challenges).
- `difficulty` is null everywhere: no source states it.
- `author` comes from the CTFd `attribution` field (5 exports).
- Flag provenance is recorded (`SOLVED_FLAGS.md` of `no-mac` or `tu`, the writeups index, or the fixture evaluator). The flag value is never written to the manifest.

Solutions and writeups: 22 challenge folders contain `WRITEUP.md`, `solve.py` or `exploit.py`. They are copied to `private/<id>/` and never published. Attachments named like solutions are not published either.

Deduplication: the content id is `sha256(normalised title | category | sorted attachment hashes)`, or the description hash if there are no attachments. Identical records keep one canonical copy, preferring the one with a known flag, then source order. The rest are marked `duplicate`.

Idempotency: ids are content-derived, so rescans produce the same ids. CTFd ids already recorded in the manifest are kept. A rescan that once lost them produced six CTFd duplicates (found on the first live publish rerun). The cause was that a duplicate row shares its canonical record's id and overwrote the id map. The fix only lets canonical rows feed that map. A regression test covers it, and the six duplicates were removed (zero solves).

Archives: nine declared attachments are archives (zip, tar.gz). Their member lists are recorded in the manifest. Extraction exists only as a guarded function that writes to an empty private directory; it rejects traversal, absolute paths, links and oversize members before writing anything. The participant copy stays byte-identical.

Store layout (`runtime/ctf/`, git-ignored):
- `manifest.json`: all records, status, reasons, archive listings, CTFd ids. No flags.
- `evaluator/flags.json`: flag per canonical id, mode 0600.
- `public/<id>/`: README-declared attachments, byte-identical copies (8.2 MB total).
- `private/<id>/`: solutions and writeups.
- `deploy/<id>/`: Dockerfile build context.

### 3. Challenge instances
Architecture: one container per challenge, only where a local Dockerfile exists. Static crypto, reverse and forensics challenges need no container, and no collection challenge has a compose file.
- Each challenge gets its own bridge network with NAT and inter-container traffic disabled. The published port is bound to 127.0.0.1 only.
- The container drops all capabilities, sets no-new-privileges, uses a read-only root with a 64 MB tmpfs `/tmp`, and has memory (256 MB), CPU (0.5) and pid (128) limits and a restart policy of `no`.
- Lifecycle: build, start, stop, restart, reset (fresh container from the same image), status, health (TCP probe on the published port), teardown, and cleanup (removes labelled instances older than a given age, with their networks). State lives in Docker labels.
- Flags: if a Dockerfile copies `flag.txt` that the collection does not contain, the known flag is written into a temporary copy of the build context. The deploy directory is never modified.

Verified by `tests/test_instances.py` (6 tests): start, health, restart, reset and stop work; a container cannot connect to 1.1.1.1 (blocked); the injected flag reaches the image while the deploy directory stays unchanged; cleanup removes the container and network; malformed ids are rejected.

Deployable challenge `apletgpt-at-home` (`pwn.red/jail` base):
- `docker pull pwn.red/jail` succeeds (digest `sha256:ee52ad5f…`). The image builds.
- Starting it fails: the `redpwn/jail` wrapper runs `nsjail` with cgroup and namespace setup (`unshare cgroup: operation not permitted`). The hardened profile drops those capabilities. The wrapper's own settings (`JAIL_PORT` 5000, `JAIL_MEM`, `JAIL_PIDS`, `JAIL_CPU`, `JAIL_TIME`) do not switch the cgroup setup off.
- Status: not deployable under the hardened profile. The two options both need your decision:
  (a) add `SYS_ADMIN` and an unconfined seccomp profile for this one container, which weakens isolation, or
  (b) replace the jail launcher with a plain TCP wrapper, which changes the challenge deployment.
- No other challenge in the collection has a local Dockerfile, so no other instances are possible.

### 4. Platform integration
The existing local CTFd (`127.0.0.1:8000`) is the only platform. Imported challenges are ordinary CTFd challenges, so category filtering, search, attachment download, submission and solve tracking are CTFd's own.
- Publishing (`ctfsolve/ctf_import.py`, `ctfsolve/ctfd_admin.py`): creates each importable challenge once, then its static flag and public attachments. Re-running creates nothing (verified: second run 0 created, 56 existing). Each new id is persisted before the next call.
- Name collisions get a `[source]` suffix rather than being merged. Incomplete challenges are never created.
- Validation account (`ctfsolve/ctfd_participant.py`): a normal player account created with the admin token, logged in through the login form, with an API token issued. Its credentials live in `runtime/ctf/participant.json` (mode 0600). Live tests run as this account, not as admin.
- Instance status is not shown in CTFd. It is available through `python3 -m ctfsolve instance status|health <id>`.
- Limitation: static flags are stored in CTFd, and the admin token can read them. The separation between evaluator answers and the solver is by convention and file permissions. The solver only uses `POST /api/v1/challenges/attempt`.
- CTFd rate-limits attempts (HTTP 429). The client backs off and retries instead of failing.

### 5. Validation
Live run, participant account, 56 published challenges (`tests/test_platform_live.py`, 5 tests, all passing):
- Every published challenge is visible in its category.
- No duplicate challenge names on the platform.
- Every published attachment downloads with the same SHA-256 as the source.
- Every published challenge accepts its evaluator flag and records solved status for the player.
- On the four Phase 5 fixtures: wrong flag returns `incorrect`, the correct flag returns `correct`, a repeat returns `already_solved`.

Offline regression tests (`tests/test_ctf_import.py`, 24 tests): category normalisation and fallback, point and service parsing, index READMEs skipped, known-flag table shapes, verified-flag table only, duplicate collapse with flagged canonical copy, flags kept out of the manifest, evaluator file mode 0600, traversal attachments refused, solutions kept private, rescan idempotency, the duplicate-id regression, loose folders reported, publish creating once, public copies byte-identical, and the archive guards (traversal, absolute path, symlink, non-empty destination).

Whole suite: 160 tests. Five live tests skip without `CTFD_TOKEN`; with the token they pass (above).

### 6. Limitations and open items
- The apletgpt instance is blocked (section 3). Decision needed: option (a) or (b).
- 17 records are per-team handouts. Their flags match the copy recorded in `SOLVED_FLAGS.md`. A re-downloaded handout from another team will not validate.
- Services listed in the collection are external hosts that this lab cannot reach. They appear in the challenge description only.
- Difficulty is unknown for every challenge. The `Car` category is a fallback to `misc`.
- Writeups for L3mon challenges are not published. Their five challenges have no descriptor, so they stay incomplete.
- Loose folders (31) are reported but not imported. Recovering them needs per-folder decisions.
- The live tests submit real flags as the validation account. That leaves solved state in the local CTFd, reset by deleting that account.
- Commit note: `5d2f900` ships `tests/test_ctf_import.py`, which imports the importer added in `0479f5e`. The history builds in order, but that test file is not runnable at `5d2f900` alone.

### 7. Not done
- Full 43-challenge model benchmark (not run, per request).
- Global `ctfctl` / `search-writeups.sh` references (untouched).
- Phase 6 commits are not pushed (`origin/main` is at `e7f7208`). Push on request.

## Phases 7–9: evaluation, reliability, local platform

Full consolidated report: `FINAL_REPORT.md`. This section records what changed and what was verified.

### Phase 7: platform correctness and evaluation
- Phase 6 pushed to `origin/main` (`e7f7208..a97117f`). Gitleaks: history clean, working tree hits limited to git-ignored `lab/ctfd/.env` and runtime files.
- **Flag leak found and fixed.** Two published challenges (Cruise Night, Welcome) had their own flag inside the description. Fix: known flag values are scrubbed from descriptions at import and again on the composed text sent to CTFd. Publish now also updates stale descriptions on existing challenges (`updated` count). Live result after fix: 0 of 56 published descriptions contain a known flag; a rerun creates 0 and updates 0.
- **Loose folders reviewed, originals untouched.** `ctfsolve/loose_inventory.py` inventories the 31 loose folders read-only (before/after snapshot of 3,412 entries identical). Verdicts: 4 full, 27 partial, 6 none. Category and flag hints are noisy; the two Challenge Index READMEs were mis-marked "full". Nothing from this inventory is imported.
- **Unpublished drafts.** The 18 incomplete challenges stay in the manifest as drafts with reasons. None are created in CTFd, and no flag or description is invented.
- **Benchmark freeze.** `benchmarks/lab43.manifest.json` (version 1.0.0): 43 challenges, digests of each challenge, lab config, answers file digest (`67a4d8fcd4b4…`, digest only), and the harness code. `python3 -m benchmarks.freeze --check` detects drift in any ctfsolve module, the sandbox Dockerfile, the package lock or the bench config.
- **Outcome classes.** `ctfsolve/outcomes.py` classifies trials as SOLVED, INCORRECT, PLATFORM_ERROR, ENVIRONMENT_ERROR, BUDGET_CUTOFF or TIMEOUT. Mapping is documented in the module. `bench.py` records `outcome` per trial and per-outcome counts in summaries. Limitation: existing trial rows have no outcome field; the viewer marks them "not recorded".
- **Offline evaluator tests.** 17 tests in `tests/test_benchmark_eval.py` drive correct, incorrect, duplicate, missing attachment, wall and turn timeouts, token budget, and platform 429 or adapter errors through `run_challenge` with a fake sandbox and scripted agent. An unavailable instance is exercised through `DockerSandbox.start` with subprocess mocked. The `ctfsolve/instances.py` path is covered only by `classify()` and the ownership-guard tests.
- **Account separation.** The validator and benchmark accounts are separate from the personal `lab-admin` account. Bench trials now submit with a `ctfsolve-benchmark` player token (store `runtime/ctf/benchmark_account.json`, mode 0600, admin token never written). Trial reset (`lab/ctfd/seed.py`) deletes challenges, not users.
- **Open separation issue.** `lab-admin` (user 1) still holds 23 submissions from my earlier validation runs (6 correct, 17 incorrect). Not deleted: this is destructive and needs your approval. Earlier benchmark trials also ran on the admin token and their solves stay on that account.

### Phase 8: reliability, reproducibility, maintenance
- **Base image pinned** by digest (`kalilinux/kali-rolling@sha256:007d88a0…`). No-cache rebuild reproduces all 111 `packages.lock.txt` entries exactly, checked today. Limitation: apt installs are unversioned and the Kali mirror is not a frozen snapshot, so reproducibility holds for today's mirror only.
- **Lab images pinned** (`lab/ctfd/docker-compose.yml`): CTFd, MariaDB and Redis were floating tags; now pinned to the digests running in the lab. `docker compose config -q` validates.
- **Compaction off by default.** `compact_after` defaults to 0 in `config.py`, `solver.py` and `wizard.py`. `lab/config.bench.json` keeps 6 deliberately: it is the frozen benchmark setting (covered by the freeze digest). `lab/config.lab.json` also still sets 6 and was not changed.
- **Container isolation** unchanged from Phase 6 and re-reviewed: capabilities dropped, read-only root, memory/CPU/pid limits, loopback publish, per-challenge network with masquerade and ICC disabled. Ownership guard added: stop, teardown and start refuse to remove or reuse objects that lack the `ctfsolve.instance` label; network reuse requires the isolation options. Known limitation: the container can reach the bridge gateway, so a host service bound to 0.0.0.0 is reachable from a challenge.
- **Credentials.** Admin token used only in headers and for account creation or seeding. Participant and benchmark stores hold only `{name, token}`, mode 0600, parent dir 0700. Stored tokens are validated on use and the account is recreated if invalid; name-taken triggers a password reset via the admin API.
- **Publish hardening.** `ctfd_id` is persisted only after the flag and uploads succeed. A failed create or upload deletes the half-made challenge. A failed delete is reported, and a live orphan with the same name is reported as a candidate and skipped rather than duplicated.
- **Audit redaction** tested in `tests/test_phase5.py`; the report viewer also hides flag- and token-shaped strings in audit entries.
- **Operations scripts.** `scripts/up.sh`, `down.sh`, `backup.sh`, `restore.sh`, `clean.sh` (dry-run default), `test.sh`. Backup verified: SHA256SUMS valid, no `.env`, modes 600/700. Backup contains the DB dump, uploads and the evaluator flags file (intended, mode 600). Restore verified only on tampered copies (refuses without `--yes`, refuses on checksum mismatch). Not run against the live lab. `down.sh` not run against the live lab.
- **Retention.** `clean.sh` removes old benchmark run dirs and unlabelled-by-label instances after the age threshold. Its "keep latest run" rule is picked by directory mtime and needs your confirmation before `--apply`.
- **Token and cost accounting.** Reported as API-equivalent value from CLI usage fields, never as subscription consumption. Viewer labels it that way and shows "not recorded" for missing fields.
- **Stateless and resume** configurations preserved (rungs unchanged).
- **apletgpt-at-home** remains BLOCKED under the hardened profile. No modified fixture was created. Viewer does not yet show a blocked state (the manifest has no field for it).

### Phase 9: complete personal local platform
- CTFd remains the platform for browsing, attachments, submission and solve tracking. Nothing replaced.
- **Static viewer** `python3 -m ctfsolve report --out runtime/report` → `runtime/report/index.html` (offline, no scripts from elsewhere). Sections: challenge browser with search and category filter (80 rows: 56 published, 18 draft, 6 duplicate); import status with all 37 skipped entries and reasons; benchmark results per run; token and cost report (API-equivalent label); execution audit (27 files, last 20 entries shown, redacted); model configuration with key/token/secret/password fields stripped; local control commands as text. The viewer never reads evaluator files, `answers.json` or `.env`. Leak check: 61 known flag values, none present in the generated HTML.
- **Not shown:** the blocked state for apletgpt (see above); instance status (instance state lives in Docker labels; shown as commands only).
- **Local-only.** CTFd bound to 127.0.0.1:8000; viewer is a file.

### Verification (this phase)
- Default suite: `env -u CTFD_TOKEN DOCKER_HOST=unix:///var/run/docker.sock python3 -m unittest discover -s tests -p "test_*.py"` → **214 tests, OK, 5 skipped** (the 5 skipped are the live platform tests, which need `CTFD_TOKEN`).
- With `CTFD_TOKEN`: `tests.test_platform_live` 5 of 5 pass against the live lab; `tests.test_ctfd_integration` passes.
- `python3 -m benchmarks.freeze --check` → manifest matches tree.
- Live publish rerun: created 0, existing 56, updated 0, not_published 18, errors 0.
- Sonnet independent review, two rounds (findings and re-verification), all findings addressed; details in `FINAL_REPORT.md`.

### Not done / open
- No full benchmark run, per instruction. Benchmark harness validated offline only.
- `down.sh` and restore not run against the live lab.
- 23 admin-account validation submissions not deleted (needs approval).
- apletgpt blocked (needs decision: relaxed container profile, or a clearly labelled modified fixture).
- `clean.sh --apply` retention rule needs confirmation.
- GPT-6.2 external review: not performed; no access in this environment (Codex has been kept disabled).

## Phase 10: release audit and closure

Start point: `3656810`. Commits for this phase are listed in `FINAL_REPORT.md`.

### Resolved decisions, executed
1. **apletgpt-at-home** stays blocked. Reason and both unblock options are in `config/challenge_states.json`. No modified fixture was created.
2. **lab-admin validation submissions.** Backup taken first (`runtime/backups/ctfd-backup-20261208T112814Z`, checksums verified). The 23 earliest test submissions were selected by timestamp and checked to be 6 correct and 17 incorrect before deletion, then deleted by id. Score 800 → 0, exactly the expected drop. Other accounts unchanged. The 13 later test submissions on lab-admin were kept, as the directive said to remove only the 23.
3. **Synthetic test token, history not rewritten.** Confirmed not a credential: it matches neither the lab admin token nor any stored player token. Allowlisted by fingerprint in `.gitleaksignore` (`039868149e…:tests/test_report.py:generic-api-key:12`). Working-tree and history Gitleaks both run before the push.
4. **Retention.** `ctfsolve/runmeta.py` writes `run.json` (status active / completed / interrupted, from `bench.py`). Cleanup deletes only completed runs older than N days that are not the newest completed run. Dry run on `data/bench`: 8 runs, all `keep-unknown` (no metadata before this phase), nothing removed.
5. **Viewer states.** Blocked from the config file; unavailable when a published file is missing on disk; duplicate, draft and published as before. Filter by state.
6. **prowl-agent hook.** Cause: the binary `prowl-agent` is not installed on this machine. `PATH` is fine. The hook is in `~/.claude/skills/prowl/hooks/hooks.json` (a global skill, not modified). Not installed: it would bring upstream code onto the host, which needs your go-ahead.
7. **Kali reproducibility.** `snapshot.kali.org` unreachable from this host; no immutable package snapshot could be pinned. A no-cache rebuild reproduced all 111 `packages.lock.txt` entries exactly. Documented as bounded by the mirror date.
8. **Backup, restore, startup, shutdown on a disposable copy.** Details below.
9. **Verification.** See Verification below.
10. **`~/ctf` unchanged by this phase.** No scan, no write. See the layout note below.

### Disposable-copy verification (item 8)
- Scripts gained `CTFSOLVE_LAB_DIR` and `CTFSOLVE_URL` overrides (defaults unchanged). The copy used a second compose project (`ctfd-copy`) on `127.0.0.1:8001` with its own volumes.
- **Bug found and fixed:** `restore.sh` restarted CTFd without flushing Redis. CTFd caches config there, and a stack that was up before the restore kept a stale "not set up" state, so the site redirected to `/setup`. Reproduced on a fresh empty copy: before restore `/` → 302; after the old script the same redirect. Fixed: `redis-cli FLUSHALL` before the restart. After the fixed restore: `/` → 200.
- Copy compared with live (counts and sets, no values): challenges 99/99 with identical name, category and value sets; submissions 91/91; users 1/1 (API count); attachment references 80/80.
- Shutdown: `scripts/down.sh` on the copy stopped it and kept volumes; then `down -v` removed the copy's three volumes. Live stack still answered 200 throughout. The copy directory (which held a `.env` copy) was removed.
- Limitation: the restore check was done on a copy created on this host, not on another machine.

### Import and platform checks
- `collection publish` against live: created 0, existing 56, updated 0, not_published 18, errors 0 (idempotent).
- Live platform and integration tests: 8 of 8 pass with the token.
- `collection scan` was NOT re-run, deliberately (see layout note).

### `~/ctf` layout change (important)
On 2026-12-20 the collection was reorganised into `black/`, `bsides/`, `gdg/` and `iitm/`. The old roots `challenges/`, `no-mac/challenges/` and `tu/challenges/` no longer exist, and none of the 76 recorded source paths resolve. Consequences:
- A scan now finds 0 records. Running it would overwrite `runtime/ctf/manifest.json` and lose the mapping that publish needs. Do not scan until the import logic is updated for the new layout.
- The real-collection test now skips with that reason instead of failing.
- The published challenges and `runtime/ctf/public/` copies are unaffected.

### Hardening fixes
- `verify.py` (`flags.jsonl`) and `tools.py` (`candidates.jsonl`) are created 0600. Both hold plaintext flags.
- `runner.py` redacts `outcome.detail` in `run.json`. The detail comes from up to 300 chars of model text (`solver.py:99-100`), which can contain a flag-shaped guess.
- `cli_backends.py`: `codex exec resume` now gets `-m`. It takes no `-s`; the resumed session keeps the read-only sandbox of its first call. That inheritance is from the CLI help, not a live test.

### Architecture and attribution (item from the directive)
- Opus-level review (requested model `opus`; the executing model was not separately confirmed) compared every upstream Python file (verialabs/ctf-agent, pentest-copilot, ctfdex, CTFd-Python, auto-ctfd, ctf-dl) against this repo with an exact-line match, and searched the full history. **No third-party code was copied.** Two numeric values were reused from ctf-agent (output cap, cooldown schedule). The category skills are loaded at runtime from a directory whose source is `ljagiello/ctf-skills` (MIT).
- The repo has no licence. `NOTICE.md` records the attributions and the open items. Choosing a licence is the owner's decision.
- `ARCHITECTURE.md` documents the original implementation, dependencies, components, model integration, data stores, execution environment, trust boundaries and limitations.

### Known limitations carried into release
- Benchmark: harness validated offline only. No model-solving result exists. The full 43-challenge run was not performed.
- Prompts go to the CLIs as argv; long transcripts can hit the 128 KiB limit (documented in README).
- `apletgpt-at-home` blocked; the viewer shows it as blocked.
- The 13 remaining lab-admin test submissions are kept by decision.
- Solver sandbox has no network, so challenges needing a live service cannot be solved by the solver.
- Kali apt installs unversioned; not reproducible beyond the mirror's current state.
