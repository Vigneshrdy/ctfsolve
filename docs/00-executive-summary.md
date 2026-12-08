# CTF Solver Framework: Executive Summary

Goal (from user): solve CTF challenges **fast**, with **least tokens**, locally.
Scope: research of 7 repos, unified design, markdown deliverables. No benchmark has been run yet.

## Bottom line

1. **Only 3 of the 7 repos solve challenges.** `ctf-agent` (MIT, 5.6k LOC Python) is the strongest core. `pentest-copilot` (MIT, 194k LOC product) has a real multi-model swarm and a tool registry. `ctfdex` (no license, RAG + scraper) has the only retrieval layer. `AUTOCTF` is mostly a UI around the Codex CLI. `ctf-dl`, `CTFd-Python`, and `auto-ctfd` handle platform I/O. `auto-ctfd` only deploys challenges to CTFd, so it is not relevant to solving.
2. **Every solver races models and treats the first CTFd-confirmed flag as the winner.** `ctf-agent`, `pentest-copilot`, and `ctfdex` all do this. Verification comes from the platform itself, so no fragile LLM judge is needed. This is the correctness core to keep.
3. **The biggest waste is the race itself.** `ctf-agent` runs 5 full agents per challenge, discards 4, and states "cost is not a concern" (`claude_coordinator.py:51`). It has no per-challenge budget cap. Solving fast and cheap requires escalating, not always racing.
4. **This machine already has a CTF skill stack** (`ctf-triage`, `ctf-orchestrator` with fast/standard/deep budgets, `ctf-tool-selection`, `ctf-flag-verification`, `ctf-batch-solver`, and 22 `ctf-*` category skills). Reuse it for classification and routing instead of rebuilding it. `ctfdex` already injects these skills into its prompts (`main.py:2810-2838`).
5. **Design:** a thin, deterministic composition shell. Conventional code handles ingest, triage, budgets, dedup, submit, and state. The LLM is called only at decision points, starting with one cheap model and escalating to a race only when stalled.

## Recommended design in one paragraph

Ingest via CTFd REST (`/api/v1/challenges`, `/challenges/attempt`) behind one adapter interface, borrowed from ctf-dl and ctfbridge. Triage deterministically (hash, file type, archive contents, category, metadata) and route to a `ctf-*` skill. Attempt solve with **model ladder**: one cheap solver, then a second, then a race of N, with stall detection between rungs. Every LLM turn gets truncated, tail-biased tool output and a structured attempt ledger instead of full history. Each solver runs in a Docker sandbox that is hardened by default, with capability flags opt-in per category. CTFd is the verifier: a flag counts only if CTFd says `correct`. Per-challenge token and dollar budgets stop runaway spend. RAG over historical writeups (ctfdex's FAISS + MiniLM pipeline, improved) supplies at most 3 short few-shot examples.

## Deliverables

| File | Contents |
|---|---|
| `docs/00-executive-summary.md` | This file |
| `docs/01-repo-analysis.md` | Per-repo teardown, implemented vs advertised, with file:line evidence |
| `docs/02-comparison-matrix.md` | Feature matrix, best mechanisms, adopt/adapt/reject per component |
| `docs/03-architecture.md` | Layers, diagrams, data schemas, interfaces, proposed repo structure |
| `docs/04-token-optimization.md` | Optimization strategy with trade-offs and estimate labels |
| `docs/05-tech-stack.md` | Technology choices, build-vs-reuse, resource requirements |
| `docs/06-roadmap-benchmark-limits.md` | MVP order, test strategy, benchmark design, limitations, open questions |

Raw evidence (full teardowns with quoted prompts) lives in `research_notes/CTF solver framework design/`:
- `01-ctf-agent.md`
- `02-autoctf-pentestcopilot.md`
- `03-ctfdex-ingestion.md`

## Research ledger (no repeat analysis)

| Repo | Commit pin | Analyzed | Depth |
|---|---|---|---|
| verialabs/ctf-agent | shallow clone, HEAD at analysis time (not pinned) | all 37 files | full |
| bugbasesecurity/pentest-copilot | shallow clone | CTF-solver path only (`swarm.manager.ts`, `capabilities/registry.ts`, `context.service.ts`, `ctf.service.ts`) | targeted |
| eternaldooly/AUTOCTF | shallow clone | server/index.js + prisma + prompts; React UI skipped | targeted |
| Techie-Ernie/ctfdex | shallow clone | all Python files | full |
| bjornmorten/ctf-dl | shallow clone | downloader + CLI shape | targeted |
| azan121468/CTFd-Python | shallow clone | all 9 scripts | full |
| pl4nty/auto-ctfd | shallow clone | workflows + requirements | confirmed irrelevant |

Commit SHAs were not pinned. Re-clone and record SHAs before citing these in a publication.

## Caveats that change decisions

- **Solve-rate claims are unverified.** ctf-agent's "52/52 at BSidesSF 2026" cannot be checked from code.
- **Licensing:** reuse code only from MIT repos (ctf-agent, pentest-copilot, ctf-dl, auto-ctfd, mcp-proxy subdir). ctfdex and AUTOCTF have no top-level license, so treat them as ideas only, not code to copy.
- **Isolation:** ctf-agent's sandbox runs `seccomp=unconfined`, `CAP_SYS_ADMIN`, and `SYS_PTRACE`. That suits trusted CTF lab use, not general use. Run only on your own lab infrastructure against authorized challenges.
- **Architecture:** ARM64 sandbox in ctf-agent. x86 binaries must run elsewhere or be analyzed statically.
- **Savings are not measured yet.** Every efficiency figure in these docs is an estimate until `docs/06` benchmarks run.
