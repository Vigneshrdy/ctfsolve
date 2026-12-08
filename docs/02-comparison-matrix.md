# Comparison Matrix and Best Mechanisms

Legend: ✅ implemented · ◐ partial · ❌ absent · ➖ not applicable. Source: `01-repo-analysis.md`.

## 1. Feature matrix

| Capability | ctf-agent | pentest-copilot | AUTOCTF | ctfdex | ctf-dl | CTFd-Python | auto-ctfd |
|---|---|---|---|---|---|---|---|
| Solves challenges | ✅ | ✅ | ◐ (Codex does it) | ◐ (CLI subprocess) | ➖ | ➖ | ➖ |
| Multi-model racing | ✅ 5 models | ✅ N agents | ❌ | ◐ parallel Codex agents | ➖ | ➖ | ➖ |
| First confirmed flag wins | ✅ | ✅ | ❌ | ◐ | ➖ | ➖ | ➖ |
| Verification by platform | ✅ CTFd-confirmed | ✅ `confirm_flag` | ❌ | ✅ submit | ➖ | ◐ text match | ➖ |
| CTFd ingest | ✅ poller | ✅ axios+cheerio | ◐ paste/JSON | ✅ Playwright | ✅ via ctfbridge | ✅ REST | ➖ |
| CTFd submit | ✅ REST | ✅ | ◐ | ✅ Playwright | ➖ | ✅ REST | ➖ |
| Deterministic classify | ◐ category prompt only | ◐ | ❌ | ✅ keyword regex | ◐ category filter | ❌ | ➖ |
| Category routing to skills | ❌ | ◐ | ❌ | ✅ `ctf-*/SKILL.md` | ❌ | ❌ | ❌ |
| Tool registry | ✅ SDK-agnostic core | ✅ declarative | ❌ (Codex config) | ❌ | ❌ | ❌ | ❌ |
| Sandbox | ✅ Docker, weak | ◐ SSH work host | ❌ `danger-full-access` | ❌ `danger-full-access` | ➖ | ➖ | ➖ |
| Sandbox hardened by default | ❌ | ◐ | ❌ | ❌ | ➖ | ➖ | ➖ |
| Prompt caching | ✅ Bedrock | ◐ | ❌ | ❌ | ➖ | ➖ | ➖ |
| Tool-output truncation | ✅ 24 KB, head-200 | ◐ | ❌ | ◐ | ➖ | ➖ | ➖ |
| Loop / dup-action detection | ✅ | ◐ 25-iter cap | ❌ | ❌ | ➖ | ➖ | ➖ |
| Per-challenge budget cap | ❌ | ❌ | ❌ | ❌ | ➖ | ➖ | ➖ |
| Context summarization | ◐ Codex only | ✅ secret-preserving | ❌ | ❌ | ➖ | ➖ | ➖ |
| Knowledge retrieval (RAG) | ❌ | ❌ | ❌ | ✅ FAISS+MiniLM | ❌ | ❌ | ❌ |
| Submission cooldown / dedup | ✅ | ◐ | ❌ | ◐ | ➖ | ❌ | ➖ |
| Persistent state | ◐ in-memory + JSONL | ✅ Mongo | ✅ Prisma (2 tables) | ✅ SQLite (2 tables) | ◐ files | ❌ | ➖ |
| Dynamic container instancer | ❌ | ❌ | ❌ | ❌ | ➖ | ✅ | ✅ deploy |
| License | MIT | MIT | none (proxy MIT) | none | MIT | unverified | MIT |
| Maturity signal | competition-proven (ADV) | product, shipping | personal tool | experiment (per README) | maintained lib | scripts | template |

## 2. Best mechanisms per component

| Component | Best implementation | Why | Reuse mode |
|---|---|---|---|
| Solver core | **ctf-agent** | Only one with a full loop, sandbox, verification, and loop detection | Adapt the tool core and hook redirect; rewrite the orchestration |
| Race-to-confirmed-flag | **ctf-agent** and **pentest-copilot** (tie) | Both rely on platform verification. ctf-agent has the cleaner cancel path (`swarm.py:295-328`) | Adopt the pattern, but gate it behind the ladder (see below) |
| Tool registry | **pentest-copilot** `capabilities/registry.ts` | Declarative, schema-generated, one place to add a tool | Re-implement as a Python dict or YAML, same idea |
| Tool core, backend-neutral | **ctf-agent** `tools/core.py` | Pure async functions, adapters per SDK | Adopt |
| Sandbox redirect | **ctf-agent** Claude hook (`claude_solver.py:189-205`) | Reuses native Bash, no new tool surface | Adopt, with a hardened image |
| Quota fallback keeping container | **ctf-agent** (`swarm.py:241-254`) | Avoids losing solver state on provider error | Adopt |
| Context summarization | **pentest-copilot** `context.service.ts` | Secret-preserving and handles orphaned tool results | Re-implement. Replace chars/3.5 with a real tokenizer |
| Work-host abstraction | **pentest-copilot** `work-host.service.ts` | `local` or `ssh` behind one interface | Adopt |
| Loop detector | **ctf-agent** `loop_detect.py` | Small deque, warn and break thresholds | Adopt |
| Submission discipline | **ctf-agent** cooldowns + exact dedup | Stops CTFd lockouts and wasted calls | Adopt |
| Ingestion adapter | **ctf-dl** shape + **ctfbridge** (external) | Multi-platform, typed errors, async semaphore | Adopt the interface, verify ctfbridge's license |
| Raw CTFd REST | **CTFd-Python** | Exact endpoints | Use as fallback, JSON status not text |
| Retrieval | **ctfdex** pipeline | Only RAG implementation. Simple and dependency-light | Re-implement with fixes (see `03`) |
| Skill routing | **ctfdex** `classify_challenge_skill` + this machine's `ctf-*` skills | Already maps challenges to specialist guidance | Adopt. Reuse the local skills |
| MCP transport bridge | **AUTOCTF** vendored `mcp-proxy` | Generic stdio↔SSE/HTTP, MIT | Adopt the subdirectory |
| PTY-over-WebSocket broker | **AUTOCTF** `server/index.js:2389-2660` | Multi-socket fan-out, idle GC | Adopt only if a browser UI is needed |
| Output-only-the-flag contract | **ctfdex** `main.py:3171-3189` | Cuts answer tokens; easy to verify | Adopt |

## 3. Redundant, over-complicated, or weak

| Item | Where | Why reject or fix |
|---|---|---|
| Always race 5 full agents | ctf-agent `models.py:21-27`, `swarm.py` | Wastes about 4 of 5 runs on solvable challenges. Replace with ladder |
| Always-on coordinator LLM | ctf-agent `claude_coordinator.py` | Spawn, kill, and submit are plain Python already. Keep the LLM only for stuck-state guidance, or drop it |
| "Cost is not a concern" | ctf-agent `claude_coordinator.py:51` | Opposite of the goal. Remove |
| Never-give-up structured output | ctf-agent `output_types.py:11-26` | Forces endless spend. Add `gave_up` with a budget |
| First-200-lines truncation | ctf-agent `core.py:12-17` | Drops the tail, where hexdumps and errors often are. Use head+tail |
| Full `solve_code` injected | ctfdex `main.py:3171-3189` | Largest token cost in the repo. Inject a capped excerpt |
| Text-matched CTFd success | CTFd-Python `submit.py:50` | Fragile. Use JSON `status` |
| Terminal-scraped writeups | AUTOCTF `App.tsx:209-211` | Lossy. Write structured artifacts instead |
| `danger-full-access` default | AUTOCTF `server/index.js:148` | No isolation. Use a hardened sandbox |
| cheerio CTFd scraping | pentest-copilot `ctf.service.ts` | Breaks on theme changes. Use REST |
| Dead `max_attempts_per_challenge` | ctf-agent `config.py` | Config that does nothing. Wire it into the budget or delete |
| chars/3.5 token estimate | pentest-copilot `context.service.ts` | Crude. Use a tokenizer |

## 4. Architectural weaknesses found across the set

1. **No repo has a per-challenge budget.** Every solver can spend without limit. This is the largest gap.
2. **No repo has a stall detector that triggers escalation.** ctf-agent's loop detector stops repeated tool calls but does not change strategy. Escalation should be driven by stall signals.
3. **Verification is only by platform flag confirmation.** Partial progress (for example, a recovered key that is not yet the flag) is never recorded as a structured fact, so it gets rediscovered.
4. **Isolation is weak or absent in every solver.** ctf-agent is the best of them, and it is capability-first.
5. **Nothing reuses this machine's `ctf-*` skill stack**, which encodes exactly the category knowledge the repos hard-code in prompts.
6. **Retrieval ignores the code.** ctfdex embeds writeups but not the solver code it injects.

## 5. Licensing and compatibility

| Repo | License | Code reuse | Idea reuse |
|---|---|---|---|
| ctf-agent | MIT | ✅ | ✅ |
| pentest-copilot | MIT | ✅ | ✅ |
| ctf-dl | MIT | ✅ | ✅ |
| auto-ctfd | MIT | ✅ | ✅ |
| mcp-proxy (inside AUTOCTF) | MIT | ✅ | ✅ |
| AUTOCTF (rest) | none | ❌ | ✅ |
| ctfdex | none | ❌ | ✅ |
| CTFd-Python | unverified | verify first | ✅ |
| ctfbridge | external, unverified | verify first | ✅ |

Default: write new code, and cite these repos as design inputs. Copy MIT code only when it saves real time.
