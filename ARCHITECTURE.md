# ctfsolve architecture

Section 0 describes `ctfsolve play` (package `ctfsolve/play/`). Sections 1 to 9 describe the older single-challenge solver as
of commit `c875aa9`; `play` shares only
`verify.normalize` and the archive limits with it.

## 0. `ctfsolve play`

One asyncio process, no model calls of its own. Everything needed to resume is in SQLite.

```
platform.py  login, download (ctf-dl, ctfbridge), polling, one POST per submission
    |
engine.py    schedule, stages, budgets, pause/resume, machines  ----> bus.py ----> tui.py, web.py, windows.py, log lines
    |                                                                 (events; never holds plain flags)
worker.py    one stage: caps, loop detection, handoff note
    |-- backends.py   claude / codex / opencode as a child process with its own tools switched off
    |-- mcp.py        loopback tool server: `run`, `view` (an image from /work) and `submit`, one unguessable key per session
    |-- box.py        one container per challenge; one TCP forwarder per listed service
    `-- gate.py       the only caller of platform.submit
memory.py    lessons from finished challenges, kept across events
db.py        challenges, commands, submissions, token usage, settings of the run
remote.py    the same stage on another machine: signed HTTP over the tailnet
tui.py       terminal interface: one live lane per running solver, table, log, settings; tui_art.py draws its animated parts
windows.py   one tmux window per running session
```

Rules that hold everywhere:

- **Evidence.** The full output of every command is stored outside the container before the model sees it. A command is recorded
  before it starts, so an output is judged against everything typed by the time it was complete.
- **One submission path.** A row is written before each POST. After a crash or a lost answer the solved state is checked
  first; with limited attempts only the operator sends it again.
- **Network.** The solver's network has no route out. A forwarder accepts one address and port pair, resolved once and pinned.
  Addresses of the platform and of this machine are refused; private ones too, except with `--local-lab`.
- **Caps** are enforced by the tools, not by the model: once one is reached they return a request for the handoff note.
  What a stage has spent survives a restart.
- **Budget.** Costs are computed from reported tokens and list prices (`prices.py`). A session that ended without reporting is
  counted with the rest of its stage budget, if it has one, and shown separately. There is no dollar limit by default. Before every model request that a session starts (first message,
  nudge, waiting hint) the pause, the budget and the usage limit are checked again; a tool reply also waits for a pause and
  asks for the handoff note once the budget is used up. The global budget is a threshold for starting
  requests, not a hard ceiling: what each running session has already asked for, and its note, still gets spent.
- **Memory.** A finished challenge is condensed by the first stage's model into SIGNS, METHOD, TRAPS, FIRST. Its flags are removed
  before and after that call. The command that printed the flag is kept word for word beside it, without flags. Lookup is TF-IDF similarity without a model; at most two lessons enter the first message, as
  advice. A lesson shown four times without a solve is retired. Comparisons of solvers run with `--no-memory`.
- **Disk.** Below 5 GB free, attachments are not saved and commands that keep writing are killed. The dashboard says so.
- **Workers** run a stage with their own login and Docker, decide again which services are allowed, and send every command back. The orchestrator submits flags and only the platform confirms a solve, but it judges the output that a worker reports: whoever holds the worker key is trusted that far, and a dishonest worker could spend attempts, never the last one.
  They ask the orchestrator before each submission and each model request, and cannot make it accept a solve. A submission is
  judged by the outputs the worker had sent when it asked. Both machines must run the same version.

## 1. Purpose and scope

`ctfsolve` is a stdlib-only Python package (Python 3.12 on the host) that solves authorized CTF
challenges on a local lab. It runs a model-driven loop, executes model-issued shell commands in a
hardened Docker sandbox, and counts a flag as solved only when the platform (a local CTFd) says
`correct` or `already_solved`. Around the solver are:

- a benchmark harness (`bench.py`) over 43 generated lab challenges (`lab/lab-01` .. `lab-43`), frozen by
  digest (`benchmarks/freeze.py`, `benchmarks/lab43.manifest.json`);
- an importer that reads a personal CTF collection read-only, deduplicates it, and publishes it to the
  local CTFd (`collection.py`, `ctf_import.py`, `ctfd_admin.py`);
- per-challenge Docker instances for challenges that ship a Dockerfile (`instances.py`);
- a static offline HTML report (`report.py`) and operations scripts (`scripts/`).

Out of scope: remote or third-party CTF platforms (the adapters refuse non-allowlisted hosts), a parallel
"race" rung (not built), and any network access from the solver sandbox.

## 2. Original implementation and phase history

### Design as first built (Phase 1, commits `c7b19ba`..`26c0cfe`)

Per `IMPLEMENTATION.md` ("Decisions and why") and the code:

- **Solver loop** (`solver.py: solve`). One loop: ask the current rung's provider for a turn, charge the
  meter, run tool calls through `ToolBox`, append results, ask `Ladder.observe(new_info=...)` whether to
  escalate. Stops on platform-verified flag, `GIVE_UP` (rejected once if no tool has been tried),
  no action, budget stop, ladder exhaustion or `ProviderError`. `compact_view` replaces old long tool
  results with a sha256 pointer (reversible: the full text is in the blob store).
- **Ladder** (`ladder.py: Ladder, Rung`). Ordered rungs; escalate after `stall_turns` (default 6) turns
  with no new output hash and no new `finding` fact. No race rung.
- **Providers** (`models.py`). One normalized Anthropic-style block format. `AnthropicProvider` (urllib,
  `cache_control` on the system block and last history block, retry on 429/5xx/529),
  `ScriptedProvider` for tests. Phase 2 added CLI providers (section 5).
- **Tools** (`tools.py: ToolBox`). `bash`, `read_output`, `add_fact`, `submit_flag`, plus `read_skill`
  when a category skill exists. Identical bash calls (same command and timeout) are deduplicated from
  `tool_run` (`Store.prior_execution`). Flag-shaped output is logged to `candidates.jsonl` as UNVERIFIED.
- **Output shaping** (`output.py: shape, read_output`). Head 40 + tail 40 lines, binary preview, full output
  in blobs. With shaping off, a 24,000-char raw cap (`RAW_CAP`, the value ctf-agent uses).
- **Sandbox** (`sandbox.py: DockerSandbox`). `docker` CLI, one container per challenge run (section 7).
- **Verifier** (`verify.py: Verifier.submit`). Format regex, placeholder rejection, per-flag dedupe by
  sha256, wrong-count cooldown `(0, 30, 120, 300, 600)` s returned as a status rather than slept, then
  `adapter.submit`. Confirmed flags are appended to `flags.jsonl` under a file lock.
- **Store** (`store.py`, SQLite, section 6) and **blobs** (`blobs.py`, content-addressed, memoized triage).
- **Triage** (`triage.py`). Magic-byte file kinds, kind-to-category routing, skill lookup. Only the
  skill's one-line `description` goes into the prompt; the full `SKILL.md` (max 8000 chars) is read on
  request.
- **Audit** was added in Phase 5 (`audit.py`), not in Phase 1.

### Phase history (from `git log` and `IMPLEMENTATION.md`)

| Phase | Commits | Summary |
|---|---|---|
| 0 | `c7b19ba` | Research docs only (`docs/`, `research_notes/`). No code. |
| 1 | `466f60e`..`26c0cfe` | Solver core, Docker isolation, CTFd adapter, unit and Docker e2e tests. 48 tests. |
| 2 | `2ef0b8b`..`ea8a628` | Claude Code / Codex CLI backends, lab CTFd compose, `bench.py`. 62 tests. |
| 3 | `b4781be`..`02ff1c4` | 43-challenge generator, config wizard, benchmark controls, first 9-challenge pilot. |
| 4 | `6b319ad`..`de2e18a` | Platform ids moved to a runtime map, action-protocol and GIVE_UP gate fixes, block compaction, per-call resume cost, minimal action schema. |
| 5 | `e18a001`..`e7f7208` | Kali sandbox pinned by digest, fair per-trial budget share, audit log with redaction, offline fixtures. 117 tests. |
| 6 | `5d2f900`..`a97117f` | Collection import, publish to CTFd, local instances, live platform tests. 160 tests. |
| 7-9 | `4d9fc18`..`c875aa9` | Flag scrub in descriptions, loose-folder inventory, benchmark freeze and outcome classes, benchmark player account, instance ownership guard, compaction off by default, lab image digests, ops scripts, report viewer. 214 tests (5 live tests skip without `CTFD_TOKEN`). |

No full benchmark has been run (`FINAL_REPORT.md` section 13).

## 3. Third-party dependencies

### Runtime

| Dependency | Where | Pin in repo |
|---|---|---|
| Python standard library only | all of `ctfsolve/`, `bench.py`, `benchmarks/`, `lab/` | none needed; no `requirements`/`pyproject` |
| Docker engine and CLI | `sandbox.py`, `instances.py`, `scripts/` | not pinned (Docker 26.1.5 recorded in `IMPLEMENTATION.md` Phase 2) |
| Docker Compose | `scripts/up.sh`, `down.sh`, `backup.sh`, `restore.sh` | not pinned |
| CTFd image | `lab/ctfd/docker-compose.yml` | `ctfd/ctfd@sha256:84aff1e50b6a6f931b5da90c6f5b7c623ba4583217a9b00e9d4c1b7c53b9739f` (CTFd 3.x per `IMPLEMENTATION.md`) |
| MariaDB | same | `mariadb@sha256:aed943ea1f5904cc600bc1459fb25fe09b1a4cf76b6c1ef9a65af57a8b9f1738` (was `mariadb:10.11`) |
| Redis | same | `redis@sha256:2e03fdd159f4a08d2165ca1c92adde438ae4e3e6b0f74322ce013a78ee81c88d` (was `redis:4`) |
| Kali base image | `sandbox/Dockerfile` | `kalilinux/kali-rolling@sha256:007d88a0c53beea522372fcb259cf07e2134e1fbeb10ac5dcfdaf2b56a3ee8cd`; apt packages unversioned, resolved set recorded in `sandbox/packages.lock.txt` (111 entries) |
| Built sandbox image | `config.py: SandboxCfg.image` | tag `ctfsolve-sandbox:kali-2026.1`; image ID `sha256:765c0e74...` recorded in `IMPLEMENTATION.md` only |
| `pwn.red/jail` base | Dockerfile of the collection challenge `apletgpt-at-home` (lives in the git-ignored `runtime/ctf/deploy/`, not in this repo) | not pinned in repo; digest prefix `sha256:ee52ad5f...` recorded in `IMPLEMENTATION.md`. Instance is BLOCKED (section 9). |
| Claude Code CLI (`claude`) | `cli_backends.py: ClaudeCLIProvider` | not pinned; version recorded per run by `detect()` (2.1.339 in Phase 2) |
| Codex CLI (`codex`) | `cli_backends.py: CodexCLIProvider` | not pinned (0.174.0 in Phase 2); Codex configs are disabled in practice |
| Anthropic Messages API | `models.py: AnthropicProvider` | `anthropic-version: 2023-06-01`; needs `ANTHROPIC_API_KEY`; never used in recorded runs |
| Category skills (`SKILL.md`) | `triage.py: skill_path`, `skills_root` in `lab/config.*.json` | not in repo, not pinned, not covered by the freeze digest. Most are installed from `ljagiello/ctf-skills` (MIT per frontmatter); see Part A of the review |
| `curl` | `scripts/up.sh`, `scripts/test.sh` | host tool |

### Development (not in the repo)

- `gitleaks` (history and tree scans recorded in `IMPLEMENTATION.md` Phase 6/7; `.gitleaksignore` is
  untracked at the time of writing; commit `c875aa9` allowlists one synthetic placeholder finding).
- Independent review by separate model agents (Sonnet, two rounds; Haiku-class runs in pilots) as recorded
  in `FINAL_REPORT.md` sections 3 and 10. No review tooling is checked in.

## 4. Component responsibilities

| Module | Responsibility (key functions) |
|---|---|
| `ctfsolve/__main__.py` | CLI: `run`, `detect`, `init`, `instance build/start/stop/restart/reset/status/health/cleanup`, `collection scan/inventory/publish`, `report`. `cmd_run` reads the CTFd token from the env var named in config (default `CTFD_TOKEN`). |
| `adapter.py` | `PlatformAdapter` protocol; `CTFdAdapter` (REST v1, token header, host allowlist, maps attempt status to correct/incorrect/already_solved/unknown); `FakeAdapter` for tests. |
| `archives.py` | `list_members` for zip/tar manifests; guarded `extract` into an empty private dir (rejects traversal, absolute paths, links, oversize). |
| `audit.py` | `AuditLog.exec_record/run_end`: JSONL per sandbox command with `redact()` (secret assignments, bearer/x-api-key headers, flag-shaped strings), command capped at 400 chars, no stdout. |
| `blobs.py` | `Blobs.put/get/memo`: sha256-addressed files under `blob_root`, atomic writes, memoized JSON results. |
| `budget.py` | `Limits`, `Prices`, `Meter.charge/stop_reason`: billed tokens, USD (only for models priced in config), turns, wall clock. Checked after each turn. |
| `cli_backends.py` | `ClaudeCLIProvider`, `CodexCLIProvider`, `build_action_schema`, `action_to_turn`, `render_messages`, `detect()`. Section 5. |
| `collection.py` | `discover`, `parse_readme`, `parse_ctfd_export`, `load_known_flags`, `finalize`, `_scrub_descriptions`, `_mark_duplicates`: read-only parse of the collection into `Record`s; flag kept in memory only. |
| `config.py` | `Config.load`: JSON config, relative paths resolved against the config file; `SandboxCfg`; ablation switches; no model ids or prices in code. |
| `ctf_import.py` | `scan` (writes `manifest.json`, `evaluator/flags.json` 0600, `public/`, `private/`, `deploy/`), `publish` (create challenge, flag, uploads; persist `ctfd_id` only after success; delete half-made challenges). |
| `ctfd_admin.py` | `CTFdAdmin`: admin REST client for publish (`create`, `update_challenge`, `add_static_flag`, `upload`, `delete`, `submit` with 429 backoff). Local hosts only. |
| `ctfd_participant.py` | `participant_token`: create a player account with the admin token, log in through the form, issue an API token, store `{name, token}` at mode 0600. Password is generated and not stored. |
| `instances.py` | `build/start/stop/restart/reset/teardown/status/health/cleanup` for one container per challenge; state in Docker labels; ownership checks before removal. |
| `ladder.py` | `Rung`, `Ladder.observe`: stall-based escalation. |
| `loose_inventory.py` | `build/run`: read-only inventory of skipped collection folders; writes booleans and counts only. |
| `meta.py` | `ChallengeMeta.load`: validates `challenge.json` (id regex, category set, refuses `platform_id` in definitions). |
| `models.py` | `Usage`, `ToolCall`, `Turn`, `Provider` protocol, `AnthropicProvider`, `ScriptedProvider`. |
| `outcomes.py` | `classify`: SOLVED / INCORRECT / PLATFORM_ERROR / ENVIRONMENT_ERROR / BUDGET_CUTOFF / TIMEOUT from trial fields and error text. |
| `output.py` | `looks_binary`, `shape`, `read_output`. |
| `platform_ids.py` | `read_map/write_map`: runtime `{challenge id: CTFd id}` map (git-ignored). |
| `report.py` | `build`: static `index.html` from `runtime/ctf/manifest.json`, `data/bench/*`, `lab/config.bench.json`; scrubs flag/token-shaped strings; never reads evaluator files, `answers.json` or `.env`. (Being edited.) |
| `runmeta.py` | In progress: `write_start/finish/read/classify/apply_deletions` for `data/bench/<run>/run.json` and status-based cleanup. |
| `runner.py` | `run_challenge`: stage files (0444, path-escape check) -> triage -> skill lookup -> `Verifier`, `Ladder`, `Meter` -> `DockerSandbox` + `ToolBox` -> `solve` -> `run.json`. `make_provider` maps rung provider names to classes. |
| `sandbox.py` | `DockerSandbox.start/exec/stop` with hardening flags; output capped in-container; audit hook. |
| `solver.py` | `solve`, `compact_view`, `Outcome`. |
| `store.py` | `Store`: SQLite schema and queries (section 6). |
| `tools.py` | `ToolBox` and tool schemas. |
| `triage.py` | `identify`, `route`, `skill_path`, `skill_description`. |
| `verify.py` | `Verifier.submit`, `normalize`, `flag_sha`, `_record_flag`. |
| `wizard.py` | `validate/write`: writes a run config; refuses non-loopback hosts (unless `--allow-remote`), sandbox networks other than `none`, token-looking values. |
| `bench.py` | Benchmark: dry run/estimate by default, `--confirm` for live; per trial: `seed.reset_lab()` + `seed.main()`, own work dir and SQLite, `run_challenge` with a player token (`submission_token`), append to `trials.jsonl`, write `summary.csv`, `trials.csv`, `plan.json`, `env.json`; fair-share pilot budget (`pilot_limit`). |
| `benchmarks/freeze.py` | `build/check`: digests of the 43 challenges, configs, `answers.json` (digest and count only) and every `ctfsolve/*.py`, `bench.py`, sandbox inputs. `--check` exits 1 on drift. |
| `scripts/` | `up.sh`/`down.sh` (compose, wait for 127.0.0.1:8000), `backup.sh` (umask 077, DB dump via `MYSQL_PWD` inside container, uploads, manifest, evaluator copy, SHA256SUMS), `restore.sh` (requires `--yes`, checksum verified), `clean.sh` (dry-run default; being changed to status-based retention), `test.sh` (unit tests; passes `CTFD_TOKEN` only when the lab answers). |
| `lab/ctfd/` | `setup.sh` (generates `.env`, umask 077), `bootstrap.py` (finish CTFd setup, admin API token into `.env` mode 0600), `seed.py` (seed/reset the 43 lab challenges, write `lab/runtime/platform_ids.json`). |

## 5. Model integration

**Invocation.** `runner.make_provider` picks a provider per rung (`anthropic`, `claude-cli`, `codex-cli`);
one instance per rung is cached for the whole solve so a resumed CLI session persists. All tracked configs
and `bench.py: CONFIGS` use `claude-cli` (stateless or resume) with `model: ""`, i.e. the CLI's default model.

- `ClaudeCLIProvider.turn`: `claude -p --output-format json --tools "" --disable-slash-commands
  --strict-mcp-config --setting-sources "" --json-schema <action schema>` plus `--system-prompt` and
  `--no-session-persistence` (stateless) or `--resume <session>` (resume, only new messages sent). The
  transcript is the last positional argument. Runs in a private temp dir.
- `CodexCLIProvider.turn`: `codex exec --json --skip-git-repo-check -s read-only [--ephemeral]
  --disable shell_tool --disable unified_exec --disable view_image -c web_search="disabled"
  --ignore-user-config --output-schema <file>`; resume uses `codex exec resume <thread>`.
- The model returns one action object (`build_action_schema`: only `tool` required). `action_to_turn`
  converts it to a `ToolCall`; the framework executes it. The CLIs' native tools are disabled, so the CLI
  process cannot run commands or read challenge files; only the sandbox executes commands.
- `AnthropicProvider` posts to `/v1/messages` directly (no recorded runs).

**Measured** (from CLI output): `input_tokens`, `output_tokens`, `cache_read_input_tokens`,
`cache_creation_input_tokens` (Claude); `input_tokens`, `cached_input_tokens`, `output_tokens`,
`reasoning_output_tokens` (Codex); wall time; session id; exit code; Codex `command_execution` events
(`backend_tool_calls`, expected 0). Stored per call in `model_call`.

**Estimated / not billed.** `reported_cost_usd` is Claude's `total_cost_usd`, an API-equivalent value
(per-call difference in resume mode), not a subscription charge. `cost_usd` is computed by `Meter.charge`
only for models listed under `prices`; all tracked configs have `"prices": {}`, so it is 0 and
`unpriced_turns` counts the turns. Subscription consumption is not measured.

**Credentials.** Claude/Codex use their own logins in the user's CLI home; the code never reads them.
`_clean_env()` removes `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, `CODEX_API_KEY` from
the child environment. `AnthropicProvider` reads `ANTHROPIC_API_KEY` from the environment into memory only.
CTFd tokens come from `CTFD_TOKEN` (env) or `lab/ctfd/.env` (0600). Verified by reading every file write in
`ctfsolve/`, `bench.py` and `lab/ctfd/`: no provider key is written. Files that do hold CTFd secrets by
design: `lab/ctfd/.env` (admin token, DB passwords; 0600), `runtime/ctf/participant.json` and
`runtime/ctf/benchmark_account.json` (player `{name, token}`, 0600). `bench.py` writes `env.json` with
`detect()` output: CLI path, version, login state, auth method and plan type (account metadata, no tokens).

## 6. Database structure

**Lab CTFd (MariaDB, owned by CTFd).** The schema is CTFd's and is not reproduced here. The code reaches it
only through the REST API (`adapter.py`, `ctfd_admin.py`, `ctfd_participant.py`, `lab/ctfd/*.py`); the
tables behind the endpoints used are `challenges`, `flags`, `files`, `submissions`, `solves`, `users`,
`tokens` and `config` (setup). `scripts/backup.sh` dumps the whole `ctfd` database.

**Solver SQLite** (`store.py: SCHEMA`; WAL, foreign keys on; per trial `data/bench/<run>/<trial>/state.sqlite`
or `db_path` from config):

| Table | Columns (key ones) |
|---|---|
| `challenge` | `id` PK, `name`, `category`, `status`, `updated` |
| `fact` | `challenge_id` FK, `kind` (finding/dead_end/hypothesis/artifact), `summary` (<=300), `ts` |
| `model_call` | `challenge_id`, `model`, `input`, `output`, `cached`, `cache_write`, `reasoning`, `cost_usd`, `wall_s`, `ts`, `source`, `mode`, `session_id`, `exit_code`, `reported_cost_usd`, `backend_tool_calls` |
| `tool_run` | `challenge_id`, `name`, `sig` (sha256 of call), `out_sha`, `out_bytes`, `exit_code`, `is_repeat`, `ts`; indexes on `(challenge_id, sig)` and `(challenge_id, out_sha)` |
| `submission` | `challenge_id`, `flag_sha256`, `status`, `ts`; unique `(challenge_id, flag_sha256)` (no plaintext flag) |
| `artifact` | `sha256` PK, `size`, `origin` |

**Local files (all git-ignored):**

| Path | Contents |
|---|---|
| `runtime/ctf/manifest.json` | `{schema: 1, summary, records[], skipped[]}`. Record fields (`collection.py: Record` minus `flag`, plus `ctfd_id`): `source, dir, title, category_original, category, category_mapped, points, difficulty, description, event, services, attachments[{name, rel, sha256, size, status}], solutions, archives, dockerfile, per_team_handout, author, flag_source, reasons, key, id, duplicate_of, status`. No flag values. |
| `runtime/ctf/evaluator/flags.json` | `{canonical id: flag}`, mode 0600. Read by `publish` and instance build only. |
| `runtime/ctf/public/<id>/`, `private/<id>/`, `deploy/<id>/` | participant attachments; solutions/writeups (never published); Docker build contexts |
| `runtime/ctf/participant.json`, `benchmark_account.json` | `{name, token}`, mode 0600, parent created 0700 |
| `lab/answers.json` | lab answer key (generated by `lab/make_dataset.py`); read by `seed.py`, digest-only in the freeze manifest |
| `lab/runtime/platform_ids.json` | `{lab id: CTFd id}`, rewritten on each seed |
| `data/bench/<run>/` | `plan.json`, `env.json`, `trials.jsonl` (one row per trial, `TRIAL_FIELDS` + `totals`, `outcome`), `summary.csv`, `trials.csv`, per-trial dirs with `state.sqlite` and `work/<cid>/` (`run.json`, `audit.jsonl`, `candidates.jsonl`, `flags.jsonl`, `workspace/`). Once `runmeta.py` lands: `run.json` with `schema, name, status (active/completed/interrupted/unknown), started_at, finished_at, planned_trials, recorded_trials, config`. |
| `data/blobs/` | content-addressed tool outputs and staged files; `memo/triage/` |

## 7. Execution environment

**Solver sandbox** (`sandbox.py: DockerSandbox.start`): image `ctfsolve-sandbox:kali-2026.1` built from the
pinned Kali digest; `docker run -d --rm --network none --cap-drop ALL --security-opt no-new-privileges
--read-only --tmpfs /tmp:rw,size=256m,mode=1777 --memory <m> --memory-swap <m> --cpus <c> --pids-limit <p>
--user <host uid>:<host gid> -v <workspace>:/challenge:rw -w /challenge <image> sleep infinity`.
Defaults 1g / 1 CPU / 256 pids; bench config 512m / 1 / 128. Networks `host`, `bridge`, `default`,
`container` are refused in code. Each `exec` runs `timeout -s KILL <t> bash -c <cmd> | head -c 2000000`
inside the container. Docker's default seccomp profile applies (no override).

**Challenge instances** (`instances.py: start`): per-challenge bridge network created with
`enable_ip_masquerade=false`, `enable_icc=false` and the `ctfsolve.instance=<id>` label; container run with
`--cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,size=64m,mode=1777
--memory 256m --memory-swap 256m --cpus 0.5 --pids-limit 128 --restart no` and, if a port is given,
`-p 127.0.0.1::<port>` (ephemeral host port on loopback). No `--user` flag: the image's own user applies.
The solver sandbox (`--network none`) is not attached to instance networks, and `wizard.py` refuses other
networks, so the solver cannot currently reach an instance.

**Lab compose** (`lab/ctfd/docker-compose.yml`): `ctfd` (published `127.0.0.1:8000:8000`), `db` (MariaDB),
`cache` (Redis), digests in section 3; `db` and `cache` publish no ports. Secrets from `lab/ctfd/.env`.

**Host binding.** CTFd on 127.0.0.1 only; instances on 127.0.0.1 only; adapters refuse hosts outside
`lab_allowed_hosts` (default `127.0.0.1`, `localhost`). The CLIs reach their vendors' APIs over the
internet from the host, not from the sandbox.

## 8. Trust boundaries and data flow

```
                         Internet (Anthropic / OpenAI)
                                   ^
                 transcript, tool  |  action JSON, usage
                 results, system   |
   ==============[B1: model vendor]=|===========================================
                                   |
  host user                 +------+------------+     third-party SKILL.md
  (~/.claude, ~/.codex      | claude / codex    |<--- description in prompt,
   logins; never read)----->| CLI subprocess    |     full text via read_skill
                            | tools off, env    |     [B4: untrusted guidance]
                            | keys stripped     |
                            +------+------------+
                                   | Turn (one action)
                                   v
 challenge.json + files    +-------------------+   sha, counts   +--------------+
 (lab/, runtime/ctf/       |  runner / solver  |---------------->| SQLite store |
  public)  --stage 0444--> |  ToolBox, Ladder, |---------------->| blobs, audit |
                           |  Meter, Verifier  |  outputs        +--------------+
                           +----+---------+----+
              bash cmd (model,  |         | submit_flag (flag text)
              untrusted)        |         v
   =============[B2: sandbox]===|=====  [B3: platform] =========================
                                v         |
                 +-------------------+    |  POST /api/v1/challenges/attempt
                 | Docker sandbox    |    |  player token only
                 | net none, caps 0, |    v
                 | ro root, host uid |  +-----------------------------+
                 | /challenge rw     |  | CTFd 127.0.0.1:8000         |
                 +-------------------+  |  MariaDB, Redis (no ports)  |
                                        +-----------------------------+
                                           ^ admin token (seed, publish,
                                           | account creation only)
   evaluator side (never read by solver): lab/answers.json,
   runtime/ctf/evaluator/flags.json (0600), lab/ctfd/.env (0600)
     -> seed.py / ctf_import.publish / instance build / scripts/backup.sh only
```

- B1: everything the model sees leaves the machine (challenge text, tool output, skill description).
- B2: model-chosen commands run only inside the sandbox; the host workspace is mounted read-write.
- B3: the solver holds only a player token; the platform is the sole flag oracle.
- B4: skill files are third-party text injected into the system prompt.

## 9. Known limitations

From `IMPLEMENTATION.md` and `FINAL_REPORT.md` (not exhaustive; see those files):

1. No benchmark results: the 43-challenge benchmark has not been run; the harness is validated offline.
   Pilots were n=9, one repetition, one model, encodings and simple ciphers only.
2. Token cost is the CLI's API-equivalent value, not subscription usage; subscription consumption is unknown.
3. Default CLI models are not pinned (`model: ""`); the model is recorded per call after the fact.
4. Repeat-call dedupe can return stale output for time-dependent commands.
5. The meter checks after each turn, so every budget stop can overshoot by one call (reported as `overshoot`).
6. Ladder stall threshold (6) is untuned; no race rung.
7. Sandbox runs as the host uid; if that is 0 the non-root property does not hold.
8. Sandbox reproducibility: base pinned by digest, apt packages unversioned and the Kali mirror not frozen.
9. `apletgpt-at-home` is BLOCKED: its `pwn.red/jail` nsjail wrapper needs privileges the hardened profile drops.
10. An instance container can reach its bridge gateway; a host service bound to 0.0.0.0 is reachable.
11. Static flags live in CTFd and the admin token can read them; evaluator/solver separation is by convention
    and file permissions.
12. The flag scrub covers descriptions only, not `event`, `author`, `services` or `title`.
13. 23 earlier validation submissions remain on the personal `lab-admin` account (deletion needs approval).
14. Backups contain the DB dump and the evaluator flags file unencrypted (0600 in a 0700 dir).
15. Restore and `down.sh` have not been run against the live lab; `clean.sh` retention rule needs confirmation.
16. `lab/config.lab.json` and the frozen bench config keep `compact_after: 6`; the code default is off.
17. Instance-path failures are covered by the classifier and ownership tests, not end to end via `run_challenge`.
18. `ClaudeCLIProvider` scratch directories are never removed.
19. Resume runs persist CLI sessions in the user's Claude/Codex home.
20. A synthetic placeholder token remains in history at `039868149e`; history was not rewritten.
21. 31 loose folders are not imported; 17 per-team handouts validate only against the recorded copy.
22. Earlier trial rows have no `outcome` field; the viewer has no blocked state for apletgpt.
