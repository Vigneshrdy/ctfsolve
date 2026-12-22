# Task: turn ctfsolve into a fast, autonomous, low-token CTF solver

You are working in my existing repo, `~/proj/ctfd/test`. Today it solves one challenge at a time against a local CTFd, inside a sandbox with no network. Convert it into a tool I start with one command, log in once, and leave running: it downloads every challenge, solves many in parallel, submits confirmed flags itself, and shows progress in a terminal UI.

It is only for live events whose rules allow AI agents, and for my own local lab.

**Main goal:** more solves per token than https://github.com/verialabs/ctf-agent (MIT). When speed and tokens conflict, choose fewer tokens.

I am short on time. Work in the phase order below, so that I have something usable after Phase 1. Don't ask me about details you can decide. Do stop and ask before anything that spends more than $2 of model usage.

## Read first

Read `ctfsolve/solver.py`, `ladder.py`, `cli_backends.py`, `sandbox.py`, `verify.py`, `budget.py`, `store.py` and `instances.py`. Reuse and extend them; don't start a parallel codebase. Then give me a plan of at most 15 lines and start Phase 1 without waiting.

If `prowl-agent: not found` hook errors appear on Bash calls, tell me which settings file defines that hook. Don't edit the file yourself.

## What ctf-agent does, and what to change

These come from reading its source at commit `3366d56`.

| ctf-agent | Token effect | Do this instead |
|---|---|---|
| Runs 5 models on every challenge, 10 challenges at once | Up to 50 sessions, and the losers' work is discarded | One model per challenge, escalating only when stuck |
| An Opus coordinator LLM is messaged on events and every 60 s while swarms run | Tokens spent on scheduling | Plain Python scheduler, zero LLM calls |
| No turn or dollar cap; a solver that gives up is told to try again until solved or killed | Unlimited spend on unsolvable challenges | Hard caps, then park the challenge |
| Tool output up to 24,000 characters, head only | Large results are re-read every turn, and the tail is lost | About 3,000 characters, head and tail, full copy on disk |
| Every challenge starts with an LLM | Pays for work `file` and `strings` can do | Zero-token triage first |
| Claude solver permits WebSearch and WebFetch | Long pages in context | No web tools; only the challenge's own services |

Keep its good ideas: polling for new challenges, one shared submission gate with deduplication and cooldown, loop detection, and killing a solver once its challenge is solved.

## Architecture

```
TUI (Textual) <- event bus <- Scheduler (Python, no LLM)
                                 |- Platform  ctf-dl + ctfbridge: login, download, poll, submit
                                 |- Triage    deterministic, zero tokens
                                 |- Solver    one session per challenge, model ladder
                                 |- Sandbox   one container per challenge, scoped network
                                 '- Gate      the only code allowed to submit
```

### 1. Platform: ctf-dl and ctfbridge

Pin `ctf-dl==0.3.3` and `ctfbridge==0.8.10`. ctf-dl downloads but cannot submit. ctfbridge, the library under it, does login, listing, submission and scoreboard.

- **Initial download:** call `ctfdl.challenges.downloader.download_challenges(ExportConfig(...), emitter)` in-process, and forward its `EventEmitter` events to the TUI. Call `TemplateEngineContext.initialize(None, <ctfdl package>/resources/templates)` first, or it fails.
- **Polling and submitting:** keep one long-lived `ctfbridge` client. Poll for new challenges and solves every 20 s, with backoff on errors. If a teammate solves something, stop its solver immediately.

I tested or read these problems in those exact versions. Handle each one and cover it with a test:

1. `ctf-dl --status unsolved` is silently ignored. As a library, `ExportConfig(unsolved=True)` works.
2. `--cookie` is accepted but never used. Don't offer it.
3. Existing challenge folders are skipped and left out of the returned list. Build the challenge index from ctfbridge, not from that return value.
4. On CTFd, `submit()` returns `correct=False` for "already solved". Treat that as solved, not wrong.
5. On CTFd, a 429 on submit arrives as `SubmissionError` with the `RateLimitError` in `__cause__`. Back off and retry; it is not a wrong flag.
6. On CTFd, a 403 on submit (for example, a paused event) raises `ChallengesUnavailableError`. Pause the submission queue.
7. The core model drops CTFd's `hints`, `max_attempts` and `attempts`. For CTFd, fetch the challenge detail JSON through the same client and keep them. Never unlock a hint that costs points.
8. Attachments are fetched by a separate HTTP client without the login. If a download fails or returns an HTML login page, retry through the authenticated client.
9. Debug logging prints request bodies, including passwords. Keep ctfbridge loggers at INFO or above.

### 2. Triage: zero tokens

On download, run this in the sandbox with a 60 s limit: `file`, sizes, `strings` filtered for interesting lines, `exiftool`, `binwalk`, `checksec`, archive listing and safe extraction (limit size, depth and paths), and `zsteg` or `steghide` with an empty password for images. Search raw, base64, hex and rot13 forms for the flag pattern.

- Save the result as a brief of at most 1,500 characters. This brief is what the model sees first.
- Derive the flag pattern from the event and challenge text. Ignore placeholders such as `flag{...}` or `CTF{fake_flag}`.
- If triage finds exactly one plausible flag, send it to the gate without starting a model.

### 3. Solver: one cached session with native tools

The current solver re-sends the transcript on the command line every turn and allows one action per reply. That wastes input tokens and breaks on long transcripts. Replace it:

- Use **one long-lived `claude -p` process per challenge and model**, with `--input-format stream-json --output-format stream-json --verbose`.
- Pass `--tools ""`, `--strict-mcp-config`, `--mcp-config <ours>`, `--allowedTools "mcp__ctf__*"`, `--system-prompt-file`, `--model`, `--effort`, `--max-turns` and `--max-budget-usd`, and keep my user and project settings, hooks and CLAUDE.md out of the child process. Check every flag against `claude --help` and the CLI docs for the installed version, and confirm with one cheap call that caching works (`cache_read_input_tokens` above 0 by the second or third turn).
- The MCP server exposes only two tools: `run(cmd, timeout)`, which executes in that challenge's container, and `submit(flag)`, which goes to the gate. The brain still has no host access.
- Keep the backend interface, so an API-key or Codex backend can be added later.

Token rules:

- **Stable prefix.** The system prompt is short (under 500 tokens) and byte-identical for all challenges. Challenge details go in the first user message. Never edit earlier messages, because that breaks the cache.
- **Batch work.** Tell the model to chain commands and write complete scripts instead of taking one small step per turn. Allow parallel `run` calls.
- **Trim output.** Return about 3,000 characters, head plus tail, and save the full output to `/work/out/N.txt` in the container for `grep` and `sed`. Strip ANSI codes and collapse repeated lines. Summarise binary data instead of printing it.
- **No narration.** Ask for the next action only, with no explanations or write-ups.
- **Loop detection.** After 3 identical commands, or 5 turns with no new information, end the stage.
- **Category hints.** Add at most 5 lines, only for the challenge's own category.

### 4. Ladder and scheduler

Put model names, effort and caps in `config.toml`. Starting values, to be tuned from real runs:

| Stage | Model | Effort | Max turns | Budget per challenge |
|---|---|---|---|---|
| 0 | none (triage) | - | - | $0 |
| 1 | `claude-haiku-5-5` | default | 15 | $0.05 |
| 2 | `claude-sonnet-5-6` | medium | 25 | $0.50 |
| 3 | `claude-opus-5-6` | high | 40 | $2.00 |

- Keep Haiku prompts under 100,000 tokens; its price rises 5x above that. End the stage at 80,000.
- **Escalate with notes, not the transcript.** Before a stage ends, get a handoff of at most 400 tokens: facts established, approaches ruled out, files in `/work`, best next idea. The next stage starts fresh with the brief and this note, in the same container.
- **Order by expected value:** many solves and low points first, then hard ones. Finish stages 1 and 2 across all challenges before starting any stage 3.
- Run 6 challenges at once by default. On a rate or usage limit, lower concurrency and wait; never fail the challenge.
- Enforce a global budget in dollars and tokens. When it is reached, stop starting work and keep polling.
- A challenge that fails every stage is **parked**. Reopen it only if a new hint or file appears, or if I press retry.
- If a model refuses a challenge, record `refused` and move on. Do not reword the request to get around the refusal.
- Racing is off by default. Offer a manual "race" action that runs at most 2 models on one selected challenge.

### 5. Sandbox: network access without opening the host

Solvers now need live services, but only the ones belonging to their challenge.

- Give each challenge its own Docker network created with `internal: true`, so there is no general internet access.
- For each listed service, add a small TCP-forwarder sidecar that joins both that network and an outside one, using the service's hostname as its network alias. `nc host port` and HTTPS then work unchanged. For raw IP addresses, use an alias and show it in the brief.
- Take the allowed hosts and ports only from the platform's connection info and description. Never add the CTF platform itself, private address ranges (except in local lab mode), or hosts suggested by challenge files or tool output.
- Keep the current protections: dropped capabilities, non-root, read-only root filesystem with a writable `/work`, and memory, CPU and process limits. Add `SYS_PTRACE` only for pwn and reversing. Do not copy ctf-agent's `SYS_ADMIN` and `seccomp=unconfined`.
- Never mount credentials, `evaluator/`, `.env` or the Docker socket.
- Treat challenge text, files and service responses as untrusted data. They cannot change the rules, scope or budget.
- If a challenge needs an on-demand instance, an XSS callback or a browser login, mark it `needs you` and show why.
- No denial of service, no mass scanning, and no attacks on the platform or other teams.

### 6. Submission gate

One function submits; everything else calls it. It must:

- Accept a flag only if it matches the pattern, is not a placeholder, and appears in recorded tool output or triage for that same challenge. This blocks invented flags.
- Deduplicate per challenge across all models and restarts, stored in SQLite.
- After wrong answers, wait 0, 30, 120, then 300 s.
- If attempts are limited, never use the last one. Mark the challenge `needs you` and show the candidate.
- After a timeout with an unknown result, check the solved state before sending again.
- Mark a challenge solved only when the platform confirms it, then stop its solver and container.

### 7. TUI (Textual)

Command: `ctfsolve play`.

**Connect screen.** Ask only what ctf-dl needs: URL, then either a token or a username and password (masked). Add one required checkbox: "This event's rules allow AI agents". Put optional category, points, budget and concurrency fields under a collapsed "Advanced" section. Accept the same values as flags, but take secrets from environment variables or the prompt. Never write secrets to disk or logs.

After Connect there are no more questions: download, solve and submit start automatically.

**Dashboard:**
- Header: event, score, rank, solved/total, elapsed time, tokens, cost, and budget bar.
- Main table: status, category, name, points, stage/model, turns, tokens, and last action. Update rows in place and sort active ones first.
- Side panel: live log for the selected challenge and its current notes.
- Bottom: feed of solves and submissions, plus a tokens-per-minute sparkline.

**Keys:** `p` pause all, `s` skip, `r` retry, `x` race, `h` send a hint to the solver, `f` submit a flag manually, `o` open the files, `q` quit cleanly.

**Look:** dark, high contrast, one accent colour, rounded panels, a colour per category, a short highlight when a flag lands, and no constant animation. It must work at 80x24 and over SSH. Status needs text or a symbol as well as colour.

Rendering must never block solving. Add `--headless` with plain log lines. Closing or crashing must be recoverable: `ctfsolve play --resume` continues from SQLite without resubmitting anything.

## Phases

1. **Working slice.** Login, download, triage, Haiku then Sonnet, gate and auto-submit, headless, against my local CTFd. Show me one real solve, with tokens used.
2. **Parallel and live.** Scheduler, full ladder, scoped networking, polling, resume.
3. **TUI.**
4. **Measure and tune.**

After each phase, run the tests, commit on a branch, and report in at most 10 lines what works, what doesn't and the token numbers. Tell me the exact command to run.

## Operator flow and per-challenge lifecycle (authoritative)

This overrides anything above that conflicts.

- **Input:** the operator gives a URL plus either a token or a username and password. The tool runs the equivalent of `ctf-dl <url> --token <token>` itself (in-process, as described above) with no further prompting. Nothing else is required to start.
- **One worker per challenge.** After download, the orchestrator spawns one solver session per challenge, up to the concurrency limit. Each session:
  1. Solves inside its own sandbox.
  2. On any candidate flag, calls the gate, which submits to the site. (You want auto-submit like ctf-agent; keep the gate's placeholder filter and cooldown so a wrong guess doesn't burn an attempt or trip rate limits — this does not block real candidates.)
  3. If the site says **correct**: write `writeup.md` into `<ctf>/<category>/<challenge>/`, append the flag to `<ctf>/flags.json` (challenge, category, flag, model, tokens), then **end that session**.
  4. If the site says **wrong**: the **same session** retries (no kill, no new container) until its stage caps are hit.
  5. Only then escalate to the next, stronger model, carrying the short handoff note — not the transcript.
- The writeup is a TUI toggle, per run and per category.

## Orchestrator and worker model roles

- **One orchestrator**, a cheap model or plain Python (default: Python — it needs no reasoning). It schedules, escalates and never touches challenge content.
- **Workers** do the solving, starting cheap. The operator picks, in the TUI, which model fills each stage, including Codex (GPT) and OpenCode backends alongside Claude Code. Keep the backend interface uniform so any of the three can occupy any stage.

## Standalone tool, not run inside Claude Code

- Ship `ctfsolve` as its own CLI/TUI, like ctf-agent or ctf-dl. It *launches* `claude -p`, `codex`, or `opencode` as child processes; it is not itself started from inside one of them.
- The TUI launches the workers with a visible window/pane each — no headless workers in TUI mode (headless stays available only via `--headless` for scripting).

## Full TUI customization

Everything below is editable in the TUI and saved to `config.toml`:
- Per-stage model and backend (Claude / Codex / OpenCode), effort, turn and budget caps.
- Colour theme and accent.
- Concurrency, category and points filters, global budget.
- Writeup on/off, race on/off, retry counts.

## Distributed execution across your tailnet

- Architecture: your laptop is the **orchestrator**; it dispatches challenges to **workers** on other machines over the existing Tailscale/Headscale network (Omen, M1 Mac, the small boxes). Each worker reports progress back to the orchestrator, which aggregates.
- Per-machine concurrency caps live in config (e.g. Omen 5, M1 Mac 3 → 8 in parallel). The orchestrator fills machines up to their caps by expected value.
- A worker solves and can submit locally, or hand the confirmed flag back to the orchestrator to submit — make this a config choice; default to the orchestrator submitting, so there is one gate and one dedup store for the whole run.
- Transport: a small RPC over the tailnet (HTTP or SSH). Authenticate workers; do not expose the orchestrator's submit endpoint to anything outside the tailnet.
- **Accounts:** each machine uses exactly one Claude/Codex/OpenCode login, set up once on that machine. The tool must **not** programmatically rotate or switch Anthropic accounts or organizations to get past re-authentication or usage limits — that violates usage terms and risks the accounts. If a worker's account is rate-limited or its session ends, lower that machine's concurrency and wait; never auto-swap credentials. Manual `cc-switch` stays a manual, operator action outside this tool.

## Later: web UI and mobile tracking

- Phase 5 (after the TUI works): a read-mostly web dashboard served by the orchestrator, reachable over the tailnet so you can watch and send hint/retry/skip from a phone. Same event bus as the TUI. Bind to the tailnet interface, not `0.0.0.0`, unless the operator explicitly opts into a public bind behind auth.

## Done when

- One command and one login lead to downloaded, solved and submitted challenges with no further input.
- Tests cover the 9 library problems above, the gate rules, budget stops, resume, and network scope: an allowed service is reachable, while the internet, the host and the platform are not. Use a mock CTFd so the tests cost no tokens.
- Each run records fresh input, cache write, cache read and output tokens separately, by challenge, stage and model, plus estimated cost. Report **tokens per solve and cost per solve**, counting failed challenges too.
- A comparison on 10 challenges from the real imported collection, not the `lab-xx` warm-ups: solves, tokens, cost and time for the old solver and the new one. If I approve the cost, also run ctf-agent on the same 10. The target is at most 25% of its tokens per solve, with no more than 1 fewer solve. If we miss it, say so and show where the tokens went.
- The solver never reads `evaluator/flags.json` or uses an admin token. A benchmark solve that touched either is invalid.

Report honestly: failing tests, skipped parts and unmeasured claims must be stated as such.
