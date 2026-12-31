# ctfsolve

Two solvers in one package. `ctfsolve play` works through a whole event on its own: it logs in, downloads every challenge, solves several at a time and submits the flags. `ctfsolve run` is the older solver for one challenge on a local lab; it needs only the standard library, and the sections after "Play a whole event" describe it.

It runs a language model against a challenge, keeps every command inside a locked-down Docker container, and submits flags to a CTF platform. The main goal is the fewest tokens per verified solution.

Scope: events whose rules allow AI agents, and local labs. The included lab runs a local CTFd instance on 127.0.0.1.

## Play a whole event

Once per machine (needs `uv`, Docker, and a logged-in `claude`, `codex` or `opencode` CLI; `tmux` for live windows):

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e .
docker build -t ctfsolve-play:2 -f sandbox/play.Dockerfile sandbox/
```

To have the command everywhere: `ln -s "$PWD/.venv/bin/ctfsolve" ~/.local/bin/ctfsolve`.

Then, per event:

```bash
mkdir my-ctf && cd my-ctf && ctfsolve                     # this folder is the event; run it here again to continue (the login is kept in .ctfsolve/.env)
.venv/bin/ctfsolve play                                   # asks for the URL and a login, then needs nothing more
.venv/bin/ctfsolve play --resume --out runs/<event>       # continue after a quit or a crash
CTF_TOKEN=... .venv/bin/ctfsolve play https://ctf.example --rules-allow-ai --headless --until-done
```

Results are in `runs/<event>/`: `flags.json`, and `writeups/<category>/<challenge>.md` for every challenge that was worked on, with
a list in `writeups/README.md`. The state, all command
output and the transcripts are in `runs/<event>/.ctfsolve/` (private to you; it holds candidate flags).

**How a challenge is solved.** A script without a model looks through the files first. Then one model session at a time works
in the challenge's own container: Haiku, Sonnet, Opus by default. Each stage has a turn and context cap (and a dollar cap if you set one), and hands a
short note to the next. Stage 3 starts only when no challenge is left in stages 1 and 2. A challenge that fails every stage
is parked; `r` tries it again.

**Writeups.** When the work on a challenge ends, the second stage's model writes it up from the recorded commands. Solved: summary,
first look, weakness, solution step by step, dead ends, takeaways, full solve script. Not solved: what is known, what was tried and
why it failed, where it is stuck, how to continue. The model sees no flags; the accepted one is only in the header. A file you
edit is not written again. `ctfsolve writeups [folder]` writes the missing ones of any event (`--plain`: without a model). They hold
flags and service addresses, so do not publish them while the event runs.

**What is submitted.** Only a flag that matches the format, is no placeholder, and was printed by a command before a model
typed it. Wrong answers are followed by waits of 0, 30, 120 and 300 s. If attempts are limited, the last one is never used;
the challenge shows `needs you` with the candidate.

**What a solver can reach.** Only the services that the platform lists for its challenge. Not the internet, this machine, the
platform or other challenges. `--local-lab` permits services with private addresses.

**Chat.** `a` opens a chat with Claude that knows the run and can control it: ask why a challenge is stuck, or tell it to send a
hint, retry, skip, pause, check for new challenges, set wave times, change models or limits, or run commands in the sandbox of a
challenge. Each action is shown. It asks before it submits a flag or changes settings (type `yes` or `no`), because it reads text of
hostile challenges. `esc` stops an answer, `ctrl+b` goes back while it works, `/clear`, `/model` and `/help` are commands. The last
messages are kept with the event. `ctfsolve chat` in a terminal, in any folder, can only talk. The chat's tokens are shown there and
are not part of the run's totals.

**Designs.** `d` (or `f2` on any screen) changes the design at any moment. Each arranges the screen in its own way: `control` (the
default) has the solvers as cards above the list; `focus` a slim list, one large log and a prompt for the chat (`/`); `btop` a graph
of the tokens on top and the solvers as rows; `phosphor` a wall with the live output of every solver; `classic` is the first design.
Login, chat, log and settings are arranged differently in each as well. The layouts need a window of 110 columns; smaller ones have one compact layout. `c` has the designs in a list. The event remembers it; "Save, also for new events" makes it the default.

**Look.** The interface is animated (about a fifth of one CPU core). `TEXTUAL_ANIMATIONS=none` turns all motion off.

**Before the event.** Enter the login and the start time (or `ctfsolve --start 10:30`) and leave it open. It checks the login
at once, shows a countdown, and asks for the challenges from about 3 minutes before the start: every 20 s, once right after the
start, then every 5 s for a minute. Most platforms do not hand them out earlier. It waits longer if the platform says so.

**New challenges.** The list is read every 20 s; `n` or the button reads it now. If the event announces its waves, press `t` and
enter the times (`14:00, 18:30, 2026-12-27 10:00`): the list is then read right at each time and every 5 s for up to 2 minutes. New challenges are downloaded and solved, new hints and files reopen parked
ones, and removed ones are stopped.

**Memory.** After each solved or given-up challenge the first model writes a short lesson: signs, method, traps, first step; the
command that printed the flag is kept with it. A new
challenge that looks similar gets up to two of them in its first message. Lessons are kept for all events in
`~/.local/share/ctfsolve/memory.sqlite`, never contain a flag, and are dropped after four uses without a solve.
`ctfsolve lessons` lists them, `ctfsolve lessons --forget N` deletes one, `ctfsolve learn <event folder>` learns from past
events. Model weights do not change. `--no-memory` or the settings turn it off.

**Load.** The number of parallel challenges follows this computer: it rises while less than half of the CPU is busy, and falls
above 65%, or when memory runs low. After 2 minutes without key or mouse (KDE) these are 75% and 90%. There is always at least
one. The CPU limit of the containers follows too. `--concurrency N` or the settings turn this off.

**Views.** `1` everything, `2` solvers, `3` challenges, `4` logs. Drag the line between two sections to resize them,
double-click it to undo. The event folder remembers both.

**Models.** `c` changes them during a run; sessions that are already working keep theirs. "Save, also for new events" makes
them the default (`~/.config/ctfsolve/config.toml`).

**Keys.** `p` pause, `s` skip, `r` retry, `x` race a second model, `h` hint, `f` submit a flag, `o` open the files, `w` live
window of the solver, `l`, Enter or a click: everything done on that challenge (`w` there: its writeup), `c` settings (saved to `config.toml`), `q` quit.

**Limits.** `--concurrency` (automatic), `--budget` (list-price dollars, no limit by default), `--category`, `--only ID`, `--min-points`,
`--max-points`, `--stages`. Dollar figures are list prices for comparison; on a subscription nothing is billed per token.

**Phone dashboard.** `--web <tailnet-ip>:7800`. The key is in `runs/<event>/.ctfsolve/web.key`. It shows progress and allows
hint, retry and skip. It speaks plain HTTP, which a tailnet encrypts; to reach it from anywhere else, put a TLS proxy that keeps the `Host` header in front and name its address: `--web-public https://ctf.example.org`.

**More machines.** On each worker: `CTFSOLVE_WORKER_KEY=<same secret, 32+ characters> ctfsolve worker --bind <its tailnet
ip>:7799 --concurrency 3`. On the machine that runs `play`, set the same variable and add to `config.toml`:

```toml
[[machines]]
name = "omen"
url = "http://100.64.0.5:7799"
concurrency = 5
```

Every machine uses its own CLI login. If a login reaches its usage limit, only that machine slows down and waits; accounts are
never switched. Flags are always submitted by the machine that runs `play`. Use only machines you control: a worker reports its own command output, and that is what the submission check reads.

## Requirements

- Python 3.12 (no third-party Python packages)
- Docker, able to build `sandbox/` (base `kalilinux/kali-rolling`, pinned by digest)
- Optional, for the model backends: a logged-in local `claude` (Claude Code) or `codex` (Codex CLI). ctfsolve uses each CLI's own login and never reads or copies its credentials.
- Optional, for the lab: Docker Compose

## Installation

```bash
git clone <this repo> ctfsolve && cd ctfsolve
python3 -m unittest discover -s tests -p "test_*.py"   # unit + Docker tests
```

Docker tests need a working Docker daemon. The CTFd integration test runs only when the lab is up and `lab/ctfd/.env` holds a token; otherwise it skips.

## Configuration

Config is JSON. Relative paths resolve against the config file's directory.

```json
{
  "work_root": "work",
  "blob_root": "blobs",
  "db_path": "state.sqlite",
  "sandbox": {"image": "ctfsolve-sandbox:kali-2026.1", "network": "none", "memory": "1g", "cpus": "1", "pids": 256},
  "rungs": [{"name": "r0", "provider": "claude-cli", "model": "", "session": "stateless"}],
  "limits": {"max_tokens": 300000, "max_usd": 1.0, "max_turns": 30, "max_wall_s": 900},
  "lab_allowed_hosts": ["127.0.0.1", "localhost"],
  "stall_turns": 6,
  "compact_after": 0,
  "prompt_cache": true,
  "shape_outputs": true,
  "dedupe_repeats": true
}
```

- `rungs`: model ladder. Each rung picks a provider (`anthropic`, `claude-cli`, `codex-cli`) and a session mode (`stateless` or `resume`). Escalation moves to the next rung after `stall_turns` turns with no progress.
- `limits`: the budget. For subscription CLIs, token and turn limits are the real control. `max_usd` only counts prices you configure yourself.
- `lab_allowed_hosts`: the CTFd client refuses any host not on this list.
- `shape_outputs`, `dedupe_repeats`, `prompt_cache`: ablation switches, used to measure what each optimization saves.
- `compact_after`: the turn count after which old context is trimmed. `0` disables compaction. `lab/config.bench.json` intentionally keeps `6` for the frozen benchmark.

## Usage

Write a run config for one CTFd target. The wizard stores only the **name** of the environment variable that holds the token, never the token. It refuses non-local hosts unless `--allow-remote` is given, and refuses a token-looking value as the variable name:

```bash
python3 -m ctfsolve init --ctfd-url http://127.0.0.1:8000 --provider claude-cli --session stateless --out ctfsolve.json
python3 -m ctfsolve detect                       # installed CLI versions and login state, no account identifiers
```

Solve one challenge (directory contains `challenge.json`):

```bash
export CTFD_TOKEN=...          # from lab/ctfd/.env, or your own lab token
python3 -m ctfsolve run lab/lab-01 --config ctfsolve.json
```

Exit status is 0 only when the platform reports the flag as correct. The JSON report lists status, budget use, and tool calls.

Benchmark. Live runs need `--confirm` because they spend subscription quota:

```bash
python3 bench.py --estimate --challenges lab-01,lab-04          # plan and resource estimate, no calls
python3 bench.py --configs claude-stateless --confirm           # live run, all lab-* challenges
python3 bench.py --resume data/bench/<run> --confirm            # continue after an interruption
python3 bench.py --status data/bench/<run>                      # progress, errors, solved count
```

Each trial resets the lab CTFd and gets its own work directory and SQLite database. A failing trial is recorded as `error` and the run continues. Results go to `trials.jsonl` (one line per trial, written as each finishes) and `summary.csv`.

## Lab

```bash
cd lab/ctfd
./setup.sh                 # writes .env (mode 600) and starts CTFd on 127.0.0.1:8000
python3 bootstrap.py       # completes the first-run setup, mints an API token into .env
python3 seed.py            # loads every challenge in lab/answers.json; --reset deletes the lab first
```

- `lab/make_lab.py` writes the three original challenges (`lab-01`..`lab-03`).
- `lab/make_dataset.py` writes 40 challenges (`lab-04`..`lab-43`) at three difficulties: one encoding layer, a substitution or single-byte XOR with an unknown key, and three stacked layers. Output is deterministic and each chain is round-trip checked.
- Both write answers into `lab/answers.json`, which is git-ignored and must not be published.
- Category-specific isolated environments (pwn, web, forensics images) are not built yet. All current challenges run in the same `ctfsolve-sandbox:kali-2026.1` sandbox.

## Operations

Run from the repo root. Scripts use `DOCKER_HOST` if it is set, otherwise `unix:///var/run/docker.sock`.

- Set up: `lab/ctfd/setup.sh` (writes `lab/ctfd/.env`, mode 600), then `python3 lab/ctfd/bootstrap.py`.
- Start: `scripts/up.sh` (waits until http://127.0.0.1:8000/ answers).
- Import (first time only; see Limitations before rescanning `~/ctf`): `python3 -m ctfsolve collection scan --root ~/ctf --out runtime/ctf`, then `export CTFD_TOKEN=$(sed -n 's/^CTFD_TOKEN=//p' lab/ctfd/.env)` and `python3 -m ctfsolve collection publish --out runtime/ctf`.
- Test: `scripts/test.sh`.
- Backup: `scripts/backup.sh <dest-dir>` writes a timestamped directory with a DB dump, uploads, manifest and evaluator copies, and `SHA256SUMS`.
- Restore: `scripts/restore.sh <backup-dir> --yes` verifies checksums, then overwrites the lab database and uploads. Destructive. It flushes CTFd's Redis cache after the restore; without that the site serves a stale "not set up" redirect.
- Clean: `scripts/clean.sh [--older-than-days N] [--apply]` lists stale bench work dirs and instances; dry run by default. Benchmark runs are deleted only when their `run.json` says `completed`, they are older than N days, and they are not the newest completed run. Runs without `run.json` (all runs before Phase 10) are kept.
- Stop: `scripts/down.sh` (keeps volumes).
- Report: `python3 -m ctfsolve report --out runtime/report`, then open `runtime/report/index.html`. Static and offline. Shows published, draft, duplicate, blocked and unavailable challenges, import status, benchmark results, cost (labelled API-equivalent), audit entries and config. It never reads evaluator answers or `.env`.
- Blocked challenge: `config/challenge_states.json` marks `apletgpt-at-home` as blocked, with the reason. The original challenge is not deployable under the hardened profile. No modified fixture exists.

Disposable copy (for testing backup, restore, startup and shutdown without touching the live lab): the scripts accept `CTFSOLVE_LAB_DIR` (a directory containing a `docker-compose.yml` and `.env`) and `CTFSOLVE_URL` (for `up.sh`). Use a copy of the compose file with different host ports and a directory name that is not `ctfd`, so its compose project and volumes stay separate. The Phase 10 check used `ctfd-copy` on port 8001 and removed it afterwards.

Docker: the scripts use `DOCKER_HOST` if it is set. If your shell sets it to a socket that does not exist, every script fails. Run `unset DOCKER_HOST` or set `DOCKER_HOST=unix:///var/run/docker.sock`.

## Architecture

```
ctfsolve/
  solver.py     loop: model turn -> tool -> observation, budget and stop checks
  tools.py      bash, read_output, add_fact, submit_flag, read_skill (sandboxed)
  sandbox.py    Docker container: no network, read-only root, dropped caps, limits
  verify.py     flag format, dedupe, cooldown, flags.jsonl written only on platform accept
  adapter.py    CTFd REST client with host allowlist
  models.py     provider interface, Anthropic API provider, usage accounting
  cli_backends.py  Claude Code and Codex CLI providers (one-shot JSON actions, tools disabled)
  output.py     content-addressed output store, head+tail shaping, binary detection
  blobs.py      content-addressed blob storage
  store.py      SQLite state: challenges, facts, model calls, tool runs, submissions
  budget.py     token, USD, turn, and wall-clock meter
  ladder.py     model rung escalation
  triage.py     file type identification and skill routing
  config.py / meta.py / runner.py   wiring
```

Design rules:
- The framework owns state, context, caching, and budgets. Model backends only produce one action per call.
- Model CLIs run with built-in tools disabled. Commands only run in the Docker sandbox.
- API keys in the environment are removed from the CLI child process, so the subscription login is used and metered API billing is not.
- Token numbers come from usage fields the provider reports. They are not estimates, and they are not subscription usage.

## Tests

`scripts/test-play.sh [module ...]` runs the tests of `play`, a few processes at a time. They use a mock CTFd, scripted models and
real Docker, and cost no tokens. The rest of this section is about the older solver.

```bash
python3 -m unittest discover -s tests -p "test_*.py"
```

| File | What it covers |
|---|---|
| `test_core.py` | blobs, output shaping, budget, verifier, ladder, compaction, tool box, triage |
| `test_providers.py` | Anthropic request shape and retries, CTFd auth headers, host allowlist |
| `test_cli_backends.py` | Claude and Codex CLI argument construction, parsing, sessions, key stripping (fake executables) |
| `test_docker.py` | sandbox isolation, end-to-end solve with scripted model |
| `test_ctfd_integration.py` | real CTFd lab, submissions as the validator player account (skipped if the lab is down) |
| `test_platform_live.py` | published challenges on the live lab: visibility, attachment hashes, flag acceptance |
| `test_ctf_import.py` | collection parsing, flag scrub, dedupe, idempotent publish, archive guards |
| `test_loose_inventory.py` | read-only inventory, no flag text in output, original tree unchanged |
| `test_instances.py` | instance names, lifecycle, egress block, label ownership guard |
| `test_benchmark_freeze.py` / `test_benchmark_eval.py` | frozen manifest drift detection; evaluator outcomes offline |
| `test_benchmark_account.py` / `test_ctfd_participant.py` | player-account store: mode, no admin token, recovery |
| `test_runmeta.py` | run status and retention rules |
| `test_report.py` | viewer states, planted flag and token absent, no external references |
| `test_hardening.py` | flag files owner-only; flag text redacted from run records |

Live tests skip unless `CTFD_TOKEN` is set and the lab is up. `scripts/test.sh` sets the token when the lab answers.

## Limitations

`play`:

- Tested end to end against CTFd only. Other platforms go through ctfbridge and have not been tried.
- Workers were tried as separate processes on one machine, not across two machines.
- Instances that must be started on the platform, browser bots and callbacks are not supported; such challenges show `needs you`.
- A model that sets out to fake evidence can do so: where a flag came from cannot be proven from commands and output alone.
- Codex reports tokens only at the end of a message, so within a stage only its turn cap applies.

The older solver:


- Lab challenges are toy encodings. Results do not show performance on real CTF categories.
- Sandbox image has no pwn, crypto, or forensics tooling yet.
- The Codex CLI carries about 25k input tokens of fixed overhead per call. This has not been reduced.
- Reported token counts are not subscription usage or billed cost.
- Prompts are passed to the Claude and Codex CLIs as command-line arguments. A very long transcript can exceed the Linux argument limit (about 128 KiB) and fail as an environment error. Compaction is off by default, which makes this more likely on long runs. Passing prompts on stdin would fix it. Not done.
- `codex exec resume` takes no sandbox flag. Resumed calls inherit the read-only mode of the first call. This is documented from the CLI help, not verified by a live test.
- The `~/ctf` collection was reorganised on 2026-12-20 into `black/`, `bsides/`, `gdg/` and `iitm/`. The old `challenges/`, `no-mac/` and `tu/` roots no longer exist. Do not run `collection scan` against it: a scan now finds no records and would replace the mapping that publish relies on. The published challenges and `runtime/ctf/public` copies are unaffected.
- Kali package versions are pinned in `sandbox/packages.lock.txt`, but apt installs are unversioned and the mirror is not a frozen snapshot. A rebuild reproduces the lock today. It is not guaranteed later.
- No `LICENSE` file yet. See `NOTICE.md`.

See `IMPLEMENTATION.md` for measurements, decisions, and open items.
