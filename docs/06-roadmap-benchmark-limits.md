# Roadmap, Testing, Benchmark, Limits

## 1. Implementation roadmap

Build the smallest useful slice first. Each step has a check that must pass before the next step starts.

| Step | Deliverable | Verify |
|---|---|---|
| 1 | `model.py` dataclasses, `store.py` SQLite schema | Unit test: insert challenge, fact, submission. Unique constraint rejects a duplicate flag hash. |
| 2 | `tools/output.py` head+tail truncation, binary stub | Test: 1 MB input → at most 4 KB output plus a file path. Binary input → stub, no raw bytes. |
| 3 | `tools/registry.py` and `tools/core.py` (bash, read_file, submit_flag, ledger_add) | Test: schema generation produces valid JSON schema. Bash with timeout returns exit code. |
| 4 | `sandbox/docker.py` with hardened defaults | Test: container has no `SYS_ADMIN` unless the tier asks for it. Network policy blocks non-target hosts. |
| 5 | `verify/submit.py` with `FakeAdapter` | Test: dedupe by hash, cooldown escalates, placeholders rejected. |
| 6 | `adapters/ctfd.py` (REST) | Live check against a CTFd test instance: list, download, submit a known wrong flag, receive `incorrect`. |
| 7 | `solve/ladder.py` with a fake solver | Test: stall signal escalates rung 1 → 2 → 3. Budget ceiling reaches review state. |
| 8 | `solve/solver.py` with one LLM backend | Run one known-solution challenge end to end. Verify the flag through the fake adapter. |
| 9 | `triage/` deterministic plus rule routing | Test: known file types route to expected categories. Unknown falls through. |
| 10 | `knowledge/` retrieval (FAISS, capped excerpts) | Test: top-3 retrieval on a small fixed corpus returns the expected neighbor. |
| 11 | Second LLM backend, quota fallback | Test: forced quota error swaps backend and keeps the container. |
| 12 | Benchmark harness (section 3) | Reproducible run on the frozen challenge set. Report generated. |

**MVP = steps 1 to 8.** That is a working, budgeted, verified single-solver with the ladder skeleton. Steps 9 to 12 come after benchmarks show where gains are.

**Advanced (after MVP):** race at rung 3, retrieval, second backend, SSH work host, IDA or Volatility MCP bridge.

## 2. Testing strategy

- **Unit (pytest):** truncation, dedup, cooldown, ladder transitions, budget accounting, flag normalization. Fast, no network, no Docker.
- **Integration:** `FakeAdapter` plus a real Docker container running a known toy challenge (for example, a local Python script that prints a flag from an env file). Run in CI only where Docker is available.
- **Live (manual):** CTFd test instance. Never run against a live competition without explicit authorization.
- **Regression:** the benchmark set (section 3) runs on every change to the solve or ladder code.
- **Safety test:** verify that the sandbox denies host filesystem access and blocks non-target egress. Run on every sandbox change.

No frameworks beyond pytest. No fixtures beyond what a test needs.

## 3. Benchmark design

### 3.1 Challenge set
- Use **authorized, public, known-solution** challenges. Acceptable sources: picoCTF practice archives, your own lab-built challenges, or CTFd instances you run locally.
- Freeze a set of 30 to 50 challenges across categories (crypto, web, pwn, rev, forensics, misc). Record each one's known flag and a difficulty label from the source.
- Pin the set with content hashes so runs are reproducible.
- Keep challenges with live network services inside a local lab network, not on the public internet.

### 3.2 Systems compared
1. **Baseline A:** ctf-agent as published, default config (5-model race). Run only inside the sandbox with the same challenge set. This shows the upper bound of solve rate and cost.
2. **Baseline B:** single ReAct-style agent, one model, no retrieval, no ladder. The conventional baseline the prompt asks for.
3. **Proposed:** the framework, with the MVP configuration.

Each system gets the same model family where possible, so differences come from architecture and not model choice.

### 3.3 Metrics (from the prompt)
- Solve rate (verified flags / challenges), per category and per difficulty.
- Input and output tokens per challenge. Cached vs uncached input reported separately.
- LLM calls per challenge.
- Cost per verified solution (USD, from provider prices recorded at run time).
- Time per verified solution (wall clock).
- Tool executions per challenge.
- Failed and repeated actions (loop detector firings, repeated identical commands).
- Context-window utilization (peak input tokens / window size).
- Peak host resource use (CPU, RAM, container count).
- Human-intervention rate (challenges routed to review).

### 3.4 Ablations
Turn each component off in isolation, keep the rest fixed:
- Ladder off (race at rung 1) vs on.
- Ledger off (full transcript) vs on.
- Head+tail truncation vs head-only.
- Retrieval on vs off, and 3 vs 5 examples.
- Excerpt vs full solve_code.
- Budget ceiling at several levels.
- Routing model cheap vs strong.
- Loop guard on vs off.

### 3.5 Pareto analysis
Plot solve rate against cost per challenge for each configuration. Report the Pareto front, not a single "best." Choose the default from the front, and say what it gives up. Accuracy is never traded silently for tokens.

### 3.6 Reporting rules
- Report counts with n. A solve rate on 30 challenges has a wide interval. Say so.
- Run each configuration at least 3 times where the model is non-deterministic. Report the spread.
- Record model IDs, provider prices, and date of run. Prices and model names change.
- Every efficiency claim in `04-token-optimization.md` is either confirmed here or stays marked as an estimate.

## 4. Known limitations

1. **No measured results yet.** Every savings figure in these docs is an estimate.
2. **ctf-agent's 52/52 result is unverified.** Treat it as a claim until reproduced.
3. **ctfbridge internals are not inspected.** Its adapter list and license are unverified.
4. **Model IDs in ctf-agent and pentest-copilot** (for example `claude-opus-4-6`, `gpt-5.4`, `gpt-5.6-terra`) may not match any published models. Verify each before use.
5. **Commit SHAs were not pinned** in the research. Re-clone and pin before citing.
6. **Sandbox architecture:** the ctf-agent image is ARM64. x86 binary exploitation needs a separate image or remote host.
7. **Retrieval quality is unmeasured.** Whether writeup retrieval helps at all is an open question. The ablation in 3.4 answers it.
8. **Stall detection is heuristic.** Thresholds (K=6, loop 3/5) are starting values, not tuned.
9. **Legal and scope:** only authorized targets. The framework includes a human gate, but the operator is responsible for scope.
10. **Competition rules** differ. Some forbid automated solving or outside-network use. Check the rules of each event.
11. **Single-machine assumption.** Scale-out is not designed.
12. **No UI.** The CLI and JSONL logs are the only interface in the MVP.

## 5. Unresolved research questions

1. Does the ladder keep solve rate close to 5-way racing? This is the central question. Only the benchmark answers it.
2. How much does a ledger lose compared with full transcript, on hard pwn and reversing tasks?
3. Is retrieval over writeups worth its token cost after excerpting? Possibly not for categories with few public writeups.
4. Which stall signals are reliable? The loop detector is well-tested in ctf-agent. The "no new fact in K turns" rule is untested.
5. What is the right budget per category tier? Set by data from the benchmark, not by guess.
6. Does a small local model handle triage and routing well enough to remove that API cost?
7. How often do solver containers need more than 4 GB?

## 6. Next actions

1. Confirm the design direction with the user, especially the ladder change, which departs from ctf-agent's "never give up" policy.
2. Decide whether to build the MVP (steps 1 to 8). Each step is small. Stop after step 8 for a go or no-go review.
3. Assemble the challenge set (section 3.1).
4. Verify model IDs and prices for the backends you have access to.
5. Re-clone the repos at pinned SHAs and update `01-repo-analysis.md`.
