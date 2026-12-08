# Repository Analysis

Compressed from `research_notes/CTF solver framework design/`. Status labels:
**IMPL** implemented and read in code. **ADV** advertised (README/prompt) but not verified in code. **EXT** depends on external code not in the clone.

---

## 1. verialabs/ctf-agent (MIT). Primary solver core

**Purpose:** autonomous solver that races several models per challenge in parallel. Its README claims 52/52 at BSidesSF 2026 (ADV). Python, about 4.7k LOC in 37 files (IMPL).

### Control flow (IMPL)
- Entry: `ctf-solve = backend.cli:main` (`pyproject.toml:20-22`). `--challenge` runs one swarm. Default runs the coordinator loop (`cli.py:80-83`).
- Coordinator loop `coordinator_loop.py:69-208` polls CTFd every 5s (`poller.py:122-125`), auto-spawns swarms for all unsolved challenges (`:226-230`), auto-kills solved ones, and forwards events to a coordinator LLM turn.
- The coordinator LLM is largely redundant. Spawn, kill, and submit all run in plain Python. Its unique value is trace reading and guidance (`read_solver_trace`, `bump_agent`, `broadcast`).

### Parallelism / racing (IMPL)
- One `ChallengeSwarm` per challenge. Default 5 models: `claude-opus-4-6` medium and max, `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.3-codex` (`models.py:21-27`).
- `asyncio.wait(FIRST_COMPLETED)` (`swarm.py:295-328`). On `FLAG_FOUND`, the swarm cancels siblings. Pure asyncio, no threads or processes.
- Winner = first CTFd-confirmed flag (`swarm.py:230-235, 311-316`). Verification is intrinsic.

### LLM integration (IMPL)
- Three backends, selected by spec prefix (`swarm.py:70-114`): `claude-sdk/*` (Claude Agent SDK), `codex/*` (Codex `app-server` JSON-RPC), and Pydantic AI for Bedrock/Azure/Google/Zen, used only as quota fallback.
- Quota fallback swaps the agent but **reuses the live container** (`swarm.py:241-254`).
- Structured output allows only `{flag_found}`, with no `gave_up` option (`output_types.py:11-26`). This forces persistence, which costs tokens.
- Solver prompt (`prompts.py:58-180`) opens with "You are an expert CTF solver. Find the real flag for the challenge below." It has a first-action rule for network services and an "ignore placeholder flags" rule. It is not enforced in code (`prompts.py:175`).

### Tools and sandbox (IMPL)
- Claude backend uses native `Bash` only, redirected by a `PreToolUse` hook into `docker exec` (`claude_solver.py:189-205`). Host-FS tools are denied (`:210-226`).
- Codex backend registers 10 dynamic tools (`codex_solver.py:57-116`).
- Core tool logic is SDK-agnostic in `backend/tools/core.py`.
- Docker via `aiodocker` (`sandbox.py:78-294`). `seccomp=unconfined`, `CAP_SYS_ADMIN`, `CAP_SYS_PTRACE`, `/dev/loop-control`, nested podman, 16 GB memory (`config.py:31`), 2 CPUs.
- Per-sandbox lock serializes commands (`sandbox.py:155`).
- Sandbox image is ARM64 (`sandbox-tools.txt:104`).

### Token efficiency (IMPL, mixed)
- Present: Bedrock prompt caching (`models.py:106-111`), 24 KB output cap (`core.py:9`) with first-200-lines truncation (`core.py:12-17`), binary-file stub instead of raw bytes (`core.py:39-54`), loop detector warn at 3, break at 5 (`loop_detect.py:22-42`), escalating wrong-submit cooldown `[0,30,120,300,600]`s (`swarm.py:153`), exact-flag dedup.
- **Absent:** per-challenge token or dollar cap. `max_attempts_per_challenge` is defined but never read (`config.py`, dead code). "NEVER kill a swarm" (`claude_coordinator.py:34-54`).
- Findings are re-injected every 5 steps (`claude_solver.py:242-250`). Capped, but repeated.

### Verdict
- **Steal:** SDK-agnostic tool core, Claude-SDK hook redirect into the container, container-preserving quota fallback, race-to-confirmed-flag swarm, loop detector, submission cooldown.
- **Discard or redesign:** always-race-5, no budget, always-on coordinator LLM, first-200-lines truncation, unhardened default sandbox.
- Also noted: `pull_challenges.py` uses undeclared deps (`aiohttp`, `bs4`).

---

## 2. bugbasesecurity/pentest-copilot (MIT). Tool registry and swarm reference

**Purpose:** product-grade pentest web app with a CTF-solver module. Real code, not a wiki (IMPL). 194k LOC total. Only the CTF path was read.

- **Swarm:** `SwarmManager` (`services/swarm.manager.ts`, 1555 LOC). N agents race one goal. First `report_finding(is_success=true)` cancels siblings (prompt at `:555-556`). Tools `check_findings` and `spawn_subagent` (`:558-563`). Iteration cap 25 (`:39`).
- **Flag submission:** agent calls `update_engagement_state` with `action=confirm_flag`, which triggers CTFd submission (`:566-571`).
- **Tool registry:** declarative catalogue of CLI tools (`capabilities/registry.ts`, 1904 LOC), converted to OpenAI tool schemas. This is the reusable pattern.
- **Execution:** `local` or `ssh` work host (`services/work-host.service.ts:85-97`). Isolation is the SSH host, not containers.
- **Context:** `context.service.ts` estimates tokens as chars/3.5, summarizes while preserving secrets, and repairs orphaned tool results.
- **Providers:** OpenAI-schema lingua franca. Subscription-auth Codex and Claude via local CLI auth (`subscription-inference.service.ts`). Kimi.
- **CTFd:** sync via axios + cheerio (brittle to theme changes), concurrency 8/4 (`ctf.service.ts:4-5`), `solve-all-queue.ts` worker pool.

**Verdict:** adopt the tool-registry pattern, the summarizer's secret-preservation rule, and the work-host abstraction. Reject the 25-iteration cap as the only guard, and reject parallel full-model runs as default.

---

## 3. eternaldooly/AUTOCTF (no top-level license). Mostly UI glue

- **No custom agent.** The server spawns the **Codex CLI** in a PTY (`node-pty`, `server/index.js:2550`) and streams it over WebSocket. Codex is the agent (IMPL).
- Default Codex flags: `--ask-for-approval never --sandbox danger-full-access` (`:148-149`), with auto-approve (`:2590-2608`). No isolation.
- The solve prompt is Korean and injected as terminal input (`ProblemDetail.tsx:283-363`). Per-category prompt overrides via env (`:295-311`).
- IDA MCP is the only server it launches, on Windows, via `wslpath` path conversion (`server/index.js:2673-2772`). Single global process, owner-locked.
- MCP tools are configured in Codex's own `~/.codex` config, not in this repo. There is no tool registry here.
- `mcp-proxy/` is a vendored `sparfenyuk/mcp-proxy` v0.10.0, MIT. It bridges stdio to SSE and HTTP.
- Prisma holds 2 entities: `Competition` and `Problem` (`prisma/schema.prisma`). No transcripts.
- Writeup capture scrapes terminal output on idle timers (1800 ms idle, 20 s max). Fragile.

**Verdict:** keep the vendored `mcp-proxy` (MIT) and the PTY-over-WebSocket broker if you need a browser front end. Throw away the UI and the prompts. Do not copy code: no top-level license.

---

## 4. Techie-Ernie/ctfdex (no license file). Retrieval reference

- **RAG (IMPL):** `all-MiniLM-L6-v2` (`retrieval.py:15`), FAISS `IndexFlatIP` (`build_embeddings.py:95`), normalized vectors so inner product equals cosine. One vector per challenge, no chunking. Embedded text is name, category, techniques, and writeup. **`solve_code` is not embedded** (`build_embeddings.py:32-43`).
- **Query:** challenge description only, top 5 (`retrieval.py:79`). Injected as full `solve_code` into the prompt (`main.py:3171-3189`). This is the largest token cost in the repo.
- **Corpus mining:** GitHub code search for solver idioms (`mine_repos.py:9-15`) and CTF-name repo search (`:17-26`). Shallow-clones into `dataset/`.
- **Dataset:** `build_dataset.py` finds solver files, drops solvers under 30 lines, dedupes by sha256, tags techniques and tools by regex.
- **Scrapers:** `scraper.py` is deterministic and used in production. Playwright for CTFd, GraphQL for Cyberthon. `scraper_agent.py` and `scrapegraph_agent.py` are LLM-based and experimental, not wired in.
- **Solver:** Codex or Claude CLI subprocess (`main.py:2869`, `:2897`). Prompt via stdin. Output contract: only the flag. Parallel agents with a retry loop. Local skill routing (`main.py:2693-2838`).
- **DB:** SQLite with `challenges` and `solves` only (`database.py:20-36`).

**Verdict:** the best retrieval reference, and the only one. Reimplement the idea (FAISS + MiniLM + sidecar metadata) with the fixes listed in `03-architecture.md`. Do not copy code. The output-only-the-flag contract and skill routing are worth keeping.

---

## 5. bjornmorten/ctf-dl (MIT). Ingestion shape

- Thin CLI. All platform logic lives in external `ctfbridge` (**EXT**, not in clone): `create_client` → `auth.login` → `challenges.iter_all` → `attachments.download_all`. Covers CTFd, rCTF, GZCTF, HTB, and others.
- Async with `asyncio.Semaphore(config.parallel)` (`downloader.py:65,89-91`). Typed errors. Event emitter decouples UI. Jinja2 output templates.

**Verdict:** copy the adapter interface shape. Confirm ctfbridge's license and internals before depending on it.

---

## 6. azan121468/CTFd-Python (license not captured). Raw CTFd REST reference

- Auth: `Authorization: Token <t>` or `Cookie: session=<c>`. Base `{url}/api/v1`.
- Submit: `POST /api/v1/challenges/attempt` with `{challenge_id, submission}` (`submit.py:40`). Success is a text match on `Success` or `Correct` (`:50`). Fragile. Prefer the JSON `status` field.
- List and detail: `GET /challenges`, `GET /challenges/{id}` (`download.py:66,71`). Files via `urljoin` (`:127-142`).
- Solves: `GET /challenges/{id}/solves` (`solves.py:33-40`).
- Container instancer: `POST /containers/api/request` and `/containers/api/stop`, with `Csrf-Token` header (`instance.py`).

**Verdict:** the canonical CTFd API reference and the dependency-free fallback. Use the JSON status, not text matching. Confirm the license before copying code.

---

## 7. pl4nty/auto-ctfd (MIT). Not relevant to solving

Deploys author-submitted challenges **to** CTFd via GitHub Actions and `ctfcli`. Opposite direction. Only useful as an example of the `challenge.yml` schema if you ever ingest specs instead of scraping.
