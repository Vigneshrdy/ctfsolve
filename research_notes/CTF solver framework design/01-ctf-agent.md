# ctf-agent (verialabs/ctf-agent) — Implemented Architecture Teardown

Repo: `/tmp/claude-1000/s/207264341723/scratchpad/repos/ctf-agent`. 37 files, ~4750 LOC Python. Won BSidesSF 2026 (52/52 per README:3-11, unverifiable from code). All file:line refs below are to that repo. **Everything described is IMPLEMENTED unless flagged.**

---

## Entry Points & Control Flow

### Takeaway
Two CLI entry points (`ctf-solve`, `ctf-msg`, `pyproject.toml:20-22`). Real flow: CLI → coordinator LLM (Claude SDK or Codex) → `ChallengeSwarm` per challenge → N parallel solver tasks → `DockerSandbox` per solver → flag verified against CTFd → swarm cancels siblings. `pull_challenges.py` is a standalone offline fetcher, NOT in the live loop.

### Cited Findings
- `pyproject.toml:20-22` scripts: `ctf-solve = backend.cli:main`, `ctf-msg = backend.cli:msg`.
- `backend/cli.py:80-83`: `--challenge` → `_run_single` (one swarm, no coordinator); else `_run_coordinator` (continuous).
- `_run_coordinator` (`cli.py:147-189`) picks backend: `--coordinator codex` → `run_codex_coordinator`, else `run_claude_coordinator` (default claude, `cli.py:40`).
- Coordinator event loop is SHARED (`coordinator_loop.py:run_event_loop:69-208`); only the LLM transport differs (Claude SDK vs Codex JSON-RPC).
- Startup: `configure_semaphore(max_challenges * len(model_specs))` then `cleanup_orphan_containers()` (`cli.py:100-102, 160-162`). Default `max_challenges=10`, 5 models → up to 50 containers.
- `CTFdPoller` polls every 5s (`poller.py:_loop:122-125`, `coordinator_loop.py:85`) emitting `new_challenge`/`challenge_solved` events.
- `pull_challenges.py` is a separate argparse script (uses `aiohttp`+`bs4`, NOT httpx; deps NOT in pyproject — likely run outside uv env). Live pulling is done by `CTFdClient.pull_challenge` (`ctfd.py:195-271`) triggered on-demand inside `do_spawn_swarm` (`coordinator_core.py:58-67`).
- `backend/__init__.py` and `agents/__init__.py` are EMPTY (0 bytes).

### Control flow (coordinator mode, the real path)
1. `build_deps` (`coordinator_loop.py:26-66`) creates CTFd client, cost tracker, `CoordinatorDeps`, pre-loads already-pulled `challenges/*/metadata.yml`.
2. `run_event_loop`: start poller + tiny asyncio HTTP operator-msg server (`coordinator_loop.py:233-279`). Send `initial_msg` listing unsolved → `turn_fn` (one coordinator LLM turn).
3. `_auto_spawn_unsolved` (`:226-230`) — **spawns swarms for ALL unsolved even if the LLM didn't** (belt-and-suspenders; the coordinator LLM is largely redundant for spawning).
4. Infinite `while True`: drain poll events, auto-kill solved swarms, auto-spawn new, drain solver→coordinator inbox + operator inbox, periodic status every 60s, forward all as one concatenated message to `turn_fn`.
5. `do_spawn_swarm` creates `ChallengeSwarm`, `asyncio.create_task(swarm.run())`.

### Inferences
- The coordinator LLM is almost ornamental for the critical path: auto-spawn + auto-kill + solver self-submit happen in plain Python. The LLM's unique value is `read_solver_trace`+`bump_agent`+`broadcast` (guidance), but swarms also self-bump without it.

---

## Agent Architecture — Parallelism & "races multiple models"

### Takeaway
Two-level agentic hierarchy. NOT classic ReAct text-scratchpad — it's native tool-calling agent loops. "Races multiple AI models in parallel" = per-challenge `ChallengeSwarm` runs one `asyncio.Task` per model (default 5), each in its own Docker container; **first confirmed flag wins and cancels the rest**. Parallelism is asyncio tasks (I/O-bound: all heavy compute is in Docker subprocess / remote LLM API), NOT threads/processes.

### Cited Findings
- 5 default models (`models.py:21-27`): `claude-sdk/claude-opus-4-6/medium`, `claude-sdk/claude-opus-4-6/max`, `codex/gpt-5.4`, `codex/gpt-5.4-mini`, `codex/gpt-5.3-codex`.
- `ChallengeSwarm.run` (`swarm.py:295-328`): `asyncio.create_task(self._run_solver(spec))` per model, `asyncio.wait(..., FIRST_COMPLETED)`; on `FLAG_FOUND` sets `cancel_event`, cancels pending tasks, `asyncio.gather(return_exceptions=True)`.
- Winner selection = **first solver to get a CTFd-confirmed flag** (`swarm.py:230-235, 311-316`). Verification is intrinsic: `FLAG_FOUND` status only set after real CTFd `submit_flag` confirmation (or `no_submit` dry-run). No voting/judging.
- Inner per-solver loop `_run_solver_loop` (`swarm.py:208-293`): `start → run_until_done_or_gave_up → (broadcast findings) → on GAVE_UP/ERROR: bump with sibling insights & cooldown → loop`. Solvers "never give up" (README:55) — loop continues until flag or cancel.
- Coordinator is single-agent LLM managing many swarms via 9 MCP tools (`claude_coordinator.py:62-105`).
- Concurrency model: pure `asyncio`, single event loop. No `threading`/`multiprocessing`/`ProcessPool` anywhere. Container start throttled by global `asyncio.Semaphore` (`sandbox.py:22, 29-32, 110-111`).

### Inferences
- "Racing" is genuine but cost-maximalist: 5 full agent runs per challenge, all but one discarded. Coordinator prompt explicitly says "Cost is not a concern" (`claude_coordinator.py:51`).
- Not ReAct in the prompt-pattern sense; relies on provider-native tool calling + structured output.

---

## LLM Integration — Providers, Routing, Prompts, Tool-calling

### Takeaway
3 solver backends selected by spec prefix: `claude-sdk/*` (Claude Agent SDK subprocess), `codex/*` (Codex `app-server` JSON-RPC subprocess), and Pydantic AI (`bedrock/azure/zen/google`) used ONLY as quota fallback. Model spec format `provider/model_id[/effort]`.

### Cited Findings — routing
- `swarm._create_solver` (`swarm.py:70-114`): `claude-sdk`→`ClaudeSolver`, `codex`→`CodexSolver`, else Pydantic `Solver`.
- `resolve_model` (`models.py:50-98`) supports bedrock (boto3/BedrockConverse), azure (OpenAI base_url), zen (`https://opencode.ai/zen/v1`), google (Gemini). `claude-sdk`/`codex` explicitly raise if routed here (`:92-96`).
- Quota fallback map (`swarm.py:34-39`): `claude-sdk/claude-opus-4-6`→`bedrock/us.anthropic.claude-opus-4-6-v1`, `codex/gpt-5.4`→`azure/gpt-5.4`, etc. On `QUOTA_ERROR`, solver's sandbox is **detached and reused** by a new Pydantic solver (`swarm.py:241-254`) — container preserved, agent swapped.
- Effort parsing (`models.py:142-147`): levels `low/medium/high/max`. Claude SDK passes `effort` directly (`claude_solver.py:254-259`). Codex uses `REASONING_EFFORT = {"gpt-5.3-codex": "xhigh"}` (`codex_solver.py:48-50`).
- Google settings force `thinking_level:high, include_thoughts:True` (`models.py:122-125`).

### Cited Findings — EXACT system prompts
**Solver system prompt** built by `build_prompt` (`prompts.py:58-180`). Opening line (`:73`):
> "You are an expert CTF solver. Find the real flag for the challenge below."

If `connection_info` present, injects FIRST-ACTION block (`prompts.py:78-82`):
> "> **FIRST ACTION REQUIRED**: Your very first tool call MUST connect to the service.\n> Run: `{conn}` ...\n> Do NOT explore the sandbox filesystem first. The flag is on the service, not in the container."

Instructions block (`prompts.py:159-178`), quoted compact:
> "## Instructions / **Use tools immediately. Do not describe — execute.** / 1. Connect to the service now. (or Inspect distfiles now.) / 2. Keep using tools until you have the flag. / 3. **Be creative and thorough** — ... Hidden files, env vars, backup files, HTTP headers, error messages, timing, encoding tricks. ... Crypto: ... use RsaCtfTool, sage ECM, or cado-nfs. ... Pwn: `stty raw -echo` before launching vulnerable binaries over nc. / 4. **Ignore placeholder flags** — `CTF{flag}`, `CTF{placeholder}` are not real flags. / 5. **Verify every candidate with submit_flag** before reporting. / 6. Once CORRECT: output `FLAG: <value>` on its own line. / 7. Do not guess. Do not ask. Cover maximum surface area."

Category-conditional "Binary Analysis" block with pyghidra snippet injected for `reverse/reversing/re/pwn/binary/misc/""` (`prompts.py:135-148`). `connection_info` localhost→`host.docker.internal` rewrite (`prompts.py:49-55`).

`has_named_tools` flag toggles wording: Claude SDK = `False` (bash-only, "use steghide/exiftool/curl") (`claude_solver.py:106-108`); Codex/Pydantic = `True` (named `view_image`/`webhook_create`/`submit_flag` tools) (`codex_solver.py:182-184`, `solver.py:166-170` default True).

Claude SDK + Codex additionally prepend a `sandbox_preamble` (`claude_solver.py:97-104`, `codex_solver.py:205-210`): "IMPORTANT: You are running inside a Docker sandbox. All files are under /challenge/ ... Do NOT use any paths outside /challenge/..."

**Coordinator system prompt** (`claude_coordinator.py:34-54`, identical in `codex_coordinator.py:30-50` except codex adds "while minimizing cost"):
> "You are a CTF competition coordinator running for the ENTIRE duration of a live competition. Your job is to maximize the number of challenges solved. Strategy: Spawn swarms... prioritizing by solve count (easy first); Use read_solver_trace to monitor...; When agents are stuck, read traces, craft targeted bumps...; Use broadcast to share cross-solver insights. CRITICAL RULES: NEVER kill a swarm. Solvers will keep trying indefinitely... The only time a swarm should die is when the flag is confirmed correct... Cost is not a concern. Keep all swarms running."

### Cited Findings — tool-calling mechanism (3 distinct)
- **Claude SDK** (`claude_solver.py`): uses Claude's NATIVE `Bash` tool only; `allowed_tools=["Bash","WebFetch","WebSearch"]` (`:262`). A `PreToolUse` hook rewrites every `Bash` command to `docker exec -i {container_id} bash -c {escaped}` (`:189-205`). Read/Write/Edit/Glob/Grep/Agent all DENIED (`:210-226`). `submit_flag <flag>` and `notify_coordinator <msg>` intercepted via regex and rewritten to `echo` (`:148-187`). `permission_mode="bypassPermissions"`, `env={"CLAUDECODE":""}` to avoid nested-session rejection. Structured output via `output_format={"type":"json_schema",...}` (`:264`).
- **Codex** (`codex_solver.py`): spawns `codex app-server` subprocess, speaks JSON-RPC 2.0 over stdio (`:186-191`), verified against codex-cli 0.116.0 (`:3`). Registers 10 `dynamicTools` on `thread/start` (`SANDBOX_TOOLS`, `:57-116`): bash, read_file, write_file, list_files, submit_flag, web_fetch, webhook_create, webhook_get_requests, view_image, notify_coordinator. Tool calls arrive as `item/tool/call` server-requests; handled in `_handle_tool_call`/`_exec_tool` (`:376-457`). thread params: `personality:"pragmatic", sandbox:"read-only", serviceTier:"flex", approvalPolicy:"on-request"` (`:211-220`).
- **Pydantic AI** (`solver.py`, fallback only): `FunctionToolset(tools=[...], max_retries=4)` (`solver.py:97-103`) wrapped in `TracingToolset` (WrapperToolset). 11 tools incl. `view_image` if vision. `output_type=FlagFound` (`solver.py:188`).
- Coordinator tools: Claude SDK via `create_sdk_mcp_server` in-process MCP, 9 `@tool` decorators (`claude_coordinator.py:62-105`); Codex via `dynamicTools` (`codex_coordinator.py:52-134`). Both delegate to shared `coordinator_core.py` functions.
- Structured output schema (`output_types.py:11-26`): ONLY `{type:"flag_found", flag, method}` allowed — "No gave_up option forces persistent solving behavior" (`:14-15`).

---

## Tools Available to Solver & Sandbox Isolation

### Takeaway
Isolation = **Docker container per solver** via `aiodocker` (NOT nsjail/firejail/gVisor). Isolation is weak-by-design: `seccomp=unconfined`, `CAP_SYS_ADMIN`+`CAP_SYS_PTRACE`, `/dev/loop-control` mounted, nested podman — built for capability (pwn/forensics/mounting disk images) not security hardening.

### Cited Findings
- `DockerSandbox` (`sandbox.py:78-294`). `start` config (`:126-141`): `Cmd:["sleep","infinity"]`, `WorkingDir:/challenge`, binds workspace rw + `distfiles:ro` + `metadata.yml:ro`, `ExtraHosts: host.docker.internal:host-gateway`, `CapAdd:["SYS_ADMIN","SYS_PTRACE"]`, `SecurityOpt:["seccomp=unconfined"]`, `Devices:[/dev/loop-control]`, `Memory:16g` default (`config.py:31`), `NanoCpus: 2e9` (2 CPUs).
- `exec` (`sandbox.py:151-208`): wraps command in `timeout --signal=KILL --kill-after=5 {timeout_s} bash -c {quoted}`, default `timeout_s=300` (but `do_bash` default 60s, `core.py:20`). Collect timeout = `timeout_s+30`. Per-sandbox `asyncio.Lock` → **commands within one container are serialized** (`:155`).
- Tools file `sandbox/sandbox-tools.txt` + `Dockerfile.sandbox`: Ubuntu 22.04, radare2, gdb, pwntools, angr, unicorn, capstone, ROPgadget, SageMath, RsaCtfTool, cado-nfs, flatter, fpylll, z3, gmpy2, pycryptodome, volatility3, sleuthkit, foremost, steghide/stegseek/zsteg, exiftool, tesseract, ffmpeg/sox, torch/keras (CPU), pyghidra, podman/buildah (nested containers).
- **NOTE sandbox is ARM64** (`sandbox-tools.txt:104`): "Sandbox runs ARM64. Do NOT execute x86/x86-64 binaries locally. Use Ghidra tools for RE, interact with remote services for dynamic analysis." Major constraint for pwn.
- Solver tool set (named, Codex/Pydantic): bash, read_file, write_file, list_files, submit_flag, web_fetch, webhook_create, webhook_get_requests (webhook.site OOB, `core.py:128-152`), check_findings, notify_coordinator, view_image (vision). SSRF guard `_is_internal_url` blocks localhost/RFC1918 in `web_fetch` (`core.py:90-104`) — but bash curl is unrestricted.
- Vision: `do_view_image` validates magic bytes, 4MB cap, returns `BinaryContent`/base64 data-url (`core.py:195-229`, `codex_solver.py:400-404`). Vision models set `models.py:41-47`.

### Inferences
- A malicious challenge binary could likely escape given unconfined seccomp + SYS_ADMIN. Acceptable for trusted CTF, dangerous as a general framework. This is the biggest "do not reuse blindly" flag.

---

## Context / Memory / State Management

### Takeaway
Conversation history is kept per solver by the underlying SDK (Claude session_id, Codex threadId, Pydantic `message_history` list). Cross-solver sharing via an append-only `ChallengeMessageBus`. No summarization except Codex proactive compaction for small-context models.

### Cited Findings
- Claude SDK: stateful via `session_id` (`claude_solver.py:314`); resumes by sending "Continue solving" prompt (`:298`). Codex: persistent `threadId` (`codex_solver.py:227`). Pydantic: `self._messages = result.all_messages()`, replayed as `message_history` (`solver.py:208, 228`).
- `bump` injects sibling insights as a new user message (`solver.py:267-282`; `claude_solver.py:358-362`; `codex_solver.py:523-526`) + `loop_detector.reset()`.
- `ChallengeMessageBus` (`message_bus.py`): append-only `findings` list, per-model read cursors, `MAX_FINDINGS=200` (trims oldest + adjusts cursors). `check(model)` returns unread findings from OTHER models, advances cursor (`:37-43`).
- Findings injected into tool output **every 5th step** (`claude_solver.py:242-250` PostToolUse hook; `codex_solver.py:409-414`; `solver.py:87-92`), capped — broadcast posts truncated to 500 chars (`swarm.py:228`).
- Solver-level `_findings` = last assistant text, capped 2000 chars (`claude_solver.py:311`, truncated in `SolverResult`).
- Coordinator reads solver state via `read_solver_trace` (tail last N JSONL events, `coordinator_core.py:133-171`).

---

## Token-Efficiency Mechanisms (CRITICAL)

### Takeaway
Caching is relied on heavily (Bedrock explicit, OpenAI/Claude-SDK automatic). Hard output truncation everywhere (~24KB). Loop detection prevents duplicate-action token burn. BUT per-challenge budgets are essentially ABSENT and "cost is not a concern" is the stated policy — the framework is deliberately token-wasteful in exchange for solve rate.

### Cited Findings (quote the code)
- **Prompt caching**: Bedrock `BedrockModelSettings(max_tokens=128_000, bedrock_cache_instructions=True, bedrock_cache_tool_definitions=True, bedrock_cache_messages=True)` (`models.py:106-111`). Azure/Zen "server-side prompt caching is automatic" (`models.py:112-118`). Claude SDK/Codex caching handled by their own runtimes; cache_read tokens tracked & reported (`cost_tracker.py:108-113` cache-hit %).
- **Tool-output truncation**: `MAX_OUTPUT=24_000` (`core.py:9`); `_truncate` keeps first 200 lines + `[truncated — N chars, M lines]` (`core.py:12-17`). `web_fetch` caps at 20_000 (`core.py:121-122`). `webhook_get_requests` caps 8000 (`core.py:150`). Trace result strings capped 500-2000.
- **Deterministic preprocessing before LLM**: `do_read_file` detects binary (>5% non-text bytes in first 4KB) and returns a tool-suggestion stub instead of raw bytes (`core.py:39-54`). Image magic-byte validation + 4MB cap before sending to vision (`core.py:216-226`). Connection-info rewrite + arch detection (`uname -m`) injected into prompt deterministically.
- **Duplicate-action prevention / loop detection**: `LoopDetector` (`loop_detect.py`) deque window=12, `warn_threshold=3`, `break_threshold=5` on sig `tool_name:json(args)[:500]`. `warn`→append `LOOP_WARNING_MESSAGE` to result; `break`→deny tool (Claude), or return "Loop detected — try a different approach" (Codex/Pydantic) (`loop_detect.py:22-42`; `claude_solver.py:130-143`; `codex_solver.py:389-397`).
- **Retry bounds**: Pydantic `FunctionToolset(max_retries=4)` (`solver.py:103`). RPC timeout 300s (`codex_solver.py:245`). Coordinator turn timeout 120s (`codex_coordinator.py:191`).
- **Stopping conditions / budgets**: Swarm `_run_solver_loop` stops on 3 consecutive `ERROR` (`swarm.py:266-272`); broken-solver guard (0 steps & $0) → no bump (`swarm.py:259-263`); escalating bump cooldown `min(bump_count*30, 300)`s (`swarm.py:280-282`). **No per-challenge token or dollar cap exists.** Submission cooldowns `[0,30,120,300,600]`s escalate per wrong submit (`swarm.py:153, 167-181`). Exact-flag dedup set (`swarm.py:164-165, 183`).
- **Proactive compaction (Codex only)**: at 70% of context window AND window < 200k tokens (i.e. only `gpt-5.3-codex-spark`/mini-context models) → `thread/compact/start` once (`codex_solver.py:347-358`). Large-context models never compact; context overflow is terminal ERROR, no fallback (`codex_solver.py:494-497`).
- `max_tokens` capped at 128k (not full window) to avoid reserving the whole context (`models.py:108, 117, 128`); Google 64k (`:121`).

### Token/time bottlenecks visible in code
- **5× redundant full agent runs per challenge** (all-but-winner wasted) — the dominant token cost. `ChallengeSwarm` runs every model to completion unless a sibling wins.
- **No global/per-challenge budget cap** → a hard challenge with "never give up" + infinite bumps can burn unbounded tokens. Coordinator prompt reinforces "never kill a swarm."
- Findings re-injected every 5 steps add recurring tokens; capped but repeated.
- Per-sandbox `asyncio.Lock` serializes bash within a container — time bottleneck for a solver issuing many commands, but prevents race corruption.
- 24KB tool outputs × many steps dominate input growth; first-200-lines truncation is crude (can drop the relevant tail, e.g. end of a hexdump).

---

## Flag Verification / Solution Validation

### Takeaway
Single source of truth = real CTFd `POST /api/v1/challenges/attempt`. A flag is only "found" when CTFd returns `correct`/`already_solved`. Swarm-level dedup + cooldown gate submissions.

### Cited Findings
- `CTFdClient.submit_flag` (`ctfd.py:142-161`) → `SubmitResult(status in correct/already_solved/incorrect/unknown)`. `do_submit_flag` maps to `is_confirmed = status in ("correct","already_solved")` (`core.py:76-87`).
- Swarm `try_submit_flag` (`swarm.py:155-192`): `_flag_lock`, short-circuit if `confirmed_flag` set, dedup `_submitted_flags`, escalating cooldown, then real submit; sets `confirmed_flag` on success else increments wrong count.
- `CORRECT_MARKERS=("CORRECT","ALREADY SOLVED")` (`solver_base.py:16`). Placeholder flags `CTF{flag}` told to be ignored in prompt (`prompts.py:175`) — not enforced in code.
- `no_submit` dry-run: structured output alone counts as confirmed (`claude_solver.py:335-336`, `solver.py:248-249`).

---

## Challenge Classification & Per-Category Handling

### Takeaway
No ML/LLM classifier and no per-category routing of models/tools. Category is just metadata used to (a) conditionally add a pyghidra/binary-analysis prompt block and (b) tweak image-tool wording. All 5 models attack every challenge identically. Coordinator prioritizes "easy first" by solve count via prompt, not code.

### Cited Findings
- Category only affects prompt: binary-analysis block for `reverse/reversing/re/pwn/binary/misc/""` (`prompts.py:135-136`); connection-info web-vs-nc hint (`prompts.py:97-109`); image tool hints (`prompts.py:150-157`).
- Coordinator "prioritizing by solve count (easy first)" is prompt-only guidance (`claude_coordinator.py:39`); actual spawn order is `sorted(unsolved)` alphabetical in `_auto_spawn_unsolved` (`coordinator_loop.py:229`).
- `ChallengeMeta` (`prompts.py:15-39`) carries category/tags/hints/connection_info/solves; tags passed to prompt but not routed on.

---

## Dependencies & External Services

### Cited Findings
- `pyproject.toml:6-18`: `pydantic-ai[bedrock,openai,google]`, `pydantic-settings`, `genai-prices`, `boto3`, `aiodocker`, `claude-agent-sdk`, `httpx`, `pyyaml`, `rich`, `click`, `markdownify`. Python >=3.14. Dev: pytest, pytest-asyncio, ruff, ty.
- `pull_challenges.py` imports `aiohttp` + `bs4` (NOT declared in pyproject — standalone).
- External binaries required: `codex` CLI (Codex backend), `claude` CLI (bundled w/ claude-agent-sdk), Docker daemon (README:142-148).
- External services: CTFd API; Anthropic/OpenAI/Google (direct or Bedrock/Azure/`opencode.ai/zen`); webhook.site (OOB); pricing via `genai-prices` with hardcoded fallback table (`cost_tracker.py:25-61`).
- Config (`config.py`, pydantic-settings from `.env`): ctfd_url/token/user/pass, ANTHROPIC/OPENAI/GEMINI keys, aws_region/bearer, azure endpoint/key, opencode_zen key, sandbox_image=ctf-sandbox, max_concurrent_challenges=10, max_attempts_per_challenge=3 (**defined but unused — grep: only in config.py**), container_memory_limit=16g.

---

## Error Recovery / Retries / Termination

### Cited Findings
- Statuses (`solver_base.py:9-13`): FLAG_FOUND, GAVE_UP, CANCELLED, ERROR, QUOTA_ERROR.
- Quota classification by substring match on error text ("quota"/"rate"/"overloaded"/"capacity"/"usage") (`claude_solver.py:354`, `codex_solver.py:497-499`) → triggers Pydantic API fallback reusing the container.
- Context-overflow = terminal ERROR, no fallback (`codex_solver.py:494-496`).
- Swarm: 3 consecutive ERRORs → give up that model (`swarm.py:266-272`); broken (0-step/$0) → stop; otherwise infinite bump loop with escalating cooldown.
- Poller sanity guards: skip poll if challenge count halves or solved count regresses to 0 (`poller.py:92-98`).
- CTFd CSRF stale → single 403 retry (`ctfd.py:113-121`).
- `cleanup_orphan_containers` on startup kills leftover labeled containers (`sandbox.py:49-68`). Sandbox `exec` returns graceful `Container gone` if a sibling deleted it (`sandbox.py:158-160`).
- Shutdown (`coordinator_loop.py:187-202`): kill swarms, cancel tasks, gather, log cost summary, close ctfd.

---

## License
MIT, Copyright (c) 2026 Veria Labs, Inc. (`LICENSE:1-3`). Fully permissive — reuse unrestricted.

---

## VERDICT

### 3 strongest mechanisms worth stealing
1. **SDK-agnostic tool core + 3 interchangeable agent backends.** `backend/tools/core.py` holds pure async tool logic; thin adapters wrap it for Pydantic AI, Claude SDK (PreToolUse hook rewriting `Bash`→`docker exec`), and Codex JSON-RPC. The Claude-SDK hook trick (`claude_solver.py:189-205`) — reuse Claude's native Bash but transparently redirect into a sandbox, deny host-FS tools — is a clean, low-friction isolation pattern. The quota-fallback that **swaps the agent while keeping the live container** (`swarm.py:241-254`) is genuinely clever.
2. **Race-to-first-confirmed-flag swarm with intrinsic verification.** `ChallengeSwarm` (`swarm.py:295-328`) + CTFd-confirmation-gated `FLAG_FOUND`. Winner is objectively correct (CTFd says so), so no fragile LLM judge. Sibling insight-sharing via append-only cursored message bus (`message_bus.py`) + every-5-step injection is simple and effective.
3. **Submission discipline + loop detection.** Escalating wrong-submission cooldowns `[0,30,120,300,600]`, exact-flag dedup set, and the deque-based `LoopDetector` (warn→nudge, break→deny) are small, reusable, and directly cut wasted calls / CTFd lockouts.

### 2 weakest / most wasteful
1. **5× brute-force model racing with no budget ceiling + "cost is not a concern."** Every model runs every challenge to completion; 4/5 runs are discarded. No per-challenge token/$ cap, "NEVER kill a swarm," infinite bumps. Great for a funded weekend sprint, financially reckless as a reusable framework. Add a per-challenge budget + category-aware model selection before reuse.
2. **The coordinator LLM is largely redundant overhead.** Spawning, auto-kill-on-solve, and self-submission all happen in plain Python (`coordinator_loop.py` auto_spawn/auto_kill; solver `submit_fn`). The LLM's only non-duplicated value is trace-reading + crafting bumps — and swarms already self-bump with sibling insights. A whole extra always-on Opus/GPT-5.4 session for marginal benefit. Also crude: first-200-lines output truncation can discard the relevant tail; no classifier means no specialization.

### Other notable caveats
- Isolation is capability-first, security-last: `seccomp=unconfined` + `CAP_SYS_ADMIN`/`SYS_PTRACE` + nested podman. Do not run untrusted binaries on shared infra.
- Sandbox is ARM64; x86 pwn relies on remote service interaction + static RE only.
- `max_attempts_per_challenge` config is dead code. `pull_challenges.py` deps undeclared.
- Models referenced (claude-opus-4-6, gpt-5.4/mini, gpt-5.3-codex, gemini-3-flash-preview) are near-future/speculative IDs as written in the repo — relevant if dating the codebase.
