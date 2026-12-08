# Technology Stack

Selection rule: prefer what the existing repos already use and what this machine already has. Add a dependency only when it pays for itself.

## 1. Choices

| Subsystem | Choice | Alternatives considered | Reason |
|---|---|---|---|
| Language | Python 3.12+ | Go, TypeScript | Every solver repo is Python. Pwn, crypto, and forensics tooling is Python. ctf-agent pins 3.14, which is unnecessarily new. Target 3.12 for wider compatibility. |
| Concurrency | `asyncio` | threads, processes | ctf-agent proves I/O-bound work fits `asyncio`. Subprocess and Docker calls release the loop. |
| Orchestration framework | None (own loop) | LangGraph, Pydantic AI workflows, CrewAI | The ladder is about 200 lines. A framework adds more than it saves. Pydantic AI is viable for the LLM call only if its typed tool calling is needed. |
| LLM backend, primary | Claude Agent SDK (`claude-sdk`) | Codex CLI, direct API | ctf-agent's hook-based sandbox redirect works with it. Keep a second backend to avoid lock-in. |
| LLM backend, secondary | Codex CLI `app-server` | Pydantic AI for direct API | Second independent provider. Proven in ctf-agent. |
| LLM backend, cheap triage | Small local model or cheapest API model | none | Only for ambiguous classification (rung 0, rare). Local reduces cost to zero. |
| Model IDs | Config-driven, not hard-coded | hard-coded | Model names change. ctf-agent hard-codes names that may not exist. Put them in `config/default.yaml`. |
| Sandbox | Docker via `aiodocker` | nsjail, firejail, gVisor, Firecracker | ctf-agent proved it. Docker is the most common and easiest. gVisor is the upgrade path if untrusted binaries are common. |
| Remote execution | SSH work host (`asyncssh`) | none | pentest-copilot's `local` or `ssh` abstraction. Useful when a stronger box is available. |
| Platform I/O | `httpx` + CTFd REST | ctfbridge (external), Playwright | REST is smaller and faster than browser automation. ctfbridge is the option if you need 9+ platforms. Verify its license. |
| Storage | SQLite (WAL) | Postgres, Mongo | Single machine, small volume, no server to run. pentest-copilot's Mongo is overkill for this. |
| Vector index | FAISS `IndexFlatIP` | Chroma, LanceDB, sqlite-vec | ctfdex's choice. Exact search over at most tens of thousands of writeups is fast enough. sqlite-vec would keep everything in one file, which is worth it if the corpus stays small. |
| Embeddings | `all-MiniLM-L6-v2` (CPU) | larger models, API embeddings | ctfdex's choice. Runs on CPU in milliseconds. No API cost. |
| Reranker | none for MVP | cross-encoder | Add only if retrieval ablation shows gain. |
| Config | YAML + pydantic-settings | TOML, env only | ctf-agent and pentest-copilot both use settings files. |
| CLI | `click` or `typer` | argparse | ctf-agent uses `click`. Keep consistent. |
| Logging | JSONL + `rich` for console | OpenTelemetry | JSONL is grep-able and cheap. Add OpenTelemetry only if running a shared service. |
| Tests | `pytest` | none | Standard. |
| Lint and types | `ruff`, `mypy` or `ty` | none | ctf-agent uses `ruff` and `ty`. |
| Skill routing | Local `ctf-*/SKILL.md` | new taxonomy | Already built and in use on this machine. |
| MCP bridge | vendored `mcp-proxy` (MIT) | none | Only if IDA or Volatility MCP servers are used. Optional. |

## 2. Build vs reuse

| Component | Decision | Reason |
|---|---|---|
| Docker sandbox | Rewrite with hardened defaults | ctf-agent's code is MIT and usable, but its defaults are unsafe. Copy the structure, change the defaults. |
| Claude SDK hook redirect | Adapt | Clever and small. Copy the idea, write it fresh. |
| Tool registry | Rewrite | pentest-copilot's pattern is TypeScript. Re-express in Python, about 100 lines. |
| Loop detector | Adapt | Small. Keep the thresholds configurable. |
| Retrieval pipeline | Rewrite | ctfdex has no license. Use the same libraries, write the code fresh, and add solve_code embedding and capping. |
| CTFd adapter | Rewrite | Small, about 150 lines over REST. Confirm the endpoints against a live CTFd instance. |
| ctfbridge | Optional dependency | Only if multi-platform support is needed. Verify license first. |
| Ladder, ledger, budget, verification | Build | These are the novel parts. No repo has them. |

## 3. Resource requirements

All estimates, for planning. Measure before committing hardware.

| Resource | MVP (1 to 3 challenges at a time) | Full (10 challenges, ladder) | Notes |
|---|---|---|---|
| CPU | 4 cores | 8 to 16 cores | Docker containers use 2 CPUs each by default (ctf-agent). Set per tier. |
| RAM (host) | 16 GB | 32 to 64 GB | Container memory limit is the dominant term. ctf-agent's 16 GB per container is generous. Start at 4 GB. |
| RAM (per solver container) | 4 GB | 4 to 8 GB | Raise only for pwn or forensics tiers. |
| GPU | none | none for MVP | Only for ML-category challenges or local LLM triage. |
| Storage | 50 GB | 200 GB | Docker images are large. ctf-agent's sandbox image pulls many tools (SageMath, torch). Build a slim image per category. |
| Network | outbound to target only | same | Enforce by sandbox policy. |
| Architecture | x86-64 host preferred | same | ctf-agent's sandbox is ARM64. x86 pwn targets need an x86 sandbox or static analysis. Decide per target. |
| LLM API cost | Unknown until benchmarked | Unknown | Budget ceilings (S9) make it bounded. |
| Local embedding | < 1 GB model, CPU | same | MiniLM is small. |

## 4. Deployment

- **Single machine, Docker Compose optional.** The framework runs as one process. Solver containers are child resources. No server needed.
- **Config** in `config/default.yaml`. Secrets from environment variables only. Never commit `.env`.
- **Images** built from `sandbox/images/Dockerfile`, split into a base image and category images (pwn, crypto, forensics, web). Base image is kept small.
- **Persistence** in `data/` (SQLite, FAISS index, workspaces). Back up `data/` after each event.
- **Updates:** pin the sandbox image digest. Re-pin deliberately.

## 5. Explicitly rejected

| Technology | Why not |
|---|---|
| LangChain, LlamaIndex | Heavy abstraction for a small loop. Hard to measure token cost through them. |
| Kubernetes | Overkill for one machine. Kubernetes is the upgrade path if the work moves to many nodes. |
| A vector database server | FAISS in-process covers the scale. |
| Mongo, Postgres for MVP | SQLite is enough. |
| A web UI for MVP | The CLI and JSONL logs are enough. Add a UI later if a team needs it. |
| Running unreviewed repo code | All repo code is read-only reference. Reimplement in-tree. |
