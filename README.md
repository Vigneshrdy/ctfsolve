# ctfsolve

A small, stdlib-only CTF solver framework. It runs a language model against a challenge, keeps every command inside a locked-down Docker container, and submits flags to a CTF platform. The main goal is the fewest tokens per verified solution.

Scope: authorized local lab challenges only. The included lab runs a local CTFd instance on 127.0.0.1.

## Requirements

- Python 3.12 (no third-party Python packages)
- Docker, able to pull `ubuntu:24.04`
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
  "sandbox": {"image": "ubuntu:24.04", "network": "none", "memory": "1g", "cpus": "1", "pids": 256},
  "rungs": [{"name": "r0", "provider": "claude-cli", "model": "", "session": "stateless"}],
  "limits": {"max_tokens": 300000, "max_usd": 1.0, "max_turns": 30, "max_wall_s": 900},
  "lab_allowed_hosts": ["127.0.0.1", "localhost"],
  "stall_turns": 6,
  "compact_after": 6,
  "prompt_cache": true,
  "shape_outputs": true,
  "dedupe_repeats": true
}
```

- `rungs`: model ladder. Each rung picks a provider (`anthropic`, `claude-cli`, `codex-cli`) and a session mode (`stateless` or `resume`). Escalation moves to the next rung after `stall_turns` turns with no progress.
- `limits`: the budget. For subscription CLIs, token and turn limits are the real control. `max_usd` only counts prices you configure yourself.
- `lab_allowed_hosts`: the CTFd client refuses any host not on this list.
- `shape_outputs`, `dedupe_repeats`, `prompt_cache`: ablation switches, used to measure what each optimization saves.

## Usage

Solve one challenge (challenge directory contains `challenge.json`):

```bash
export CTFD_TOKEN=...          # token from lab/ctfd/.env, or your own lab token
python3 -m ctfsolve run lab/lab-01 --config lab/config.lab.json --ctfd-url http://127.0.0.1:8000
```

Exit status is 0 only when the platform reports the flag as correct. The JSON report lists status, budget use, and tool calls.

Benchmark (dry run by default; `--confirm` runs live model calls and spends subscription quota):

```bash
python3 bench.py                                   # show plan only
python3 bench.py --configs claude-stateless --confirm
```

Each trial resets the lab CTFd, uses a fresh work directory and SQLite database, and writes `trials.jsonl` and `summary.csv` under `data/bench/`.

## Lab

```bash
cd lab/ctfd
./setup.sh                 # writes .env (mode 600) and starts CTFd on 127.0.0.1:8000
python3 bootstrap.py       # completes the first-run setup, mints an API token into .env
python3 seed.py            # loads lab challenges; --reset deletes them first
```

`lab/make_lab.py` regenerates the challenge files and writes the answer key to `lab/answers.json`. That file is git-ignored.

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

```bash
python3 -m unittest discover -s tests -p "test_*.py"
```

| File | What it covers |
|---|---|
| `test_core.py` | blobs, output shaping, budget, verifier, ladder, compaction, tool box, triage |
| `test_providers.py` | Anthropic request shape and retries, CTFd auth headers, host allowlist |
| `test_cli_backends.py` | Claude and Codex CLI argument construction, parsing, sessions, key stripping (fake executables) |
| `test_docker.py` | sandbox isolation, end-to-end solve with scripted model |
| `test_ctfd_integration.py` | real CTFd lab (skipped if the lab is down) |

## Limitations

- Lab challenges are toy encodings. Results do not show performance on real CTF categories.
- Sandbox image has no pwn, crypto, or forensics tooling yet.
- The Codex CLI carries about 25k input tokens of fixed overhead per call. This has not been reduced.
- Reported token counts are not subscription usage or billed cost.

See `IMPLEMENTATION.md` for measurements, decisions, and open items.
