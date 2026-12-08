# Token Optimization Strategy

Primary requirement: **maximize solves per token**. Every number below is either a cited code fact or an estimate. None are measured yet. Measurement plan is in `06-roadmap-benchmark-limits.md`.

Labels: **[fact]** verified in source. **[est]** design estimate, to be benchmarked. **[risk]** possible accuracy cost.

## 1. Where tokens go in the current art

| Sink | Source | Why it is expensive |
|---|---|---|
| Parallel full runs | ctf-agent: 5 models per challenge [fact] | 4 of 5 runs are discarded on solvable challenges |
| Full-history replay | pentest-copilot and ctf-agent keep per-solver history [fact] | Input tokens grow each turn |
| Full `solve_code` few-shot | ctfdex `main.py:3171-3189` [fact] | Five full solver files per prompt |
| 24 KB tool output | ctf-agent `core.py:9` [fact] | Up to about 6k tokens per tool result |
| Repeated findings | ctf-agent findings injected every 5 steps [fact] | Same text re-sent |
| Endless "never give up" | ctf-agent structured output [fact] | No natural stop |

## 2. Strategies

Each entry: mechanism, expected benefit, trade-off, accuracy risk.

### S1. Deterministic triage before any LLM call
- **Mechanism:** hash, `file`, archive listing, metadata, extract strings, detect ELF/PCAP/image/PDF types. Route by rules.
- **Benefit [est]:** a model call is skipped entirely for challenges the rules fully classify. Triage costs no tokens.
- **Trade-off:** rules miss unusual categories. Fallback is a small model classify call.
- **Accuracy risk [risk]:** low if the rule set is conservative and falls through to the model.

### S2. Model ladder instead of race
- **Mechanism:** one cheap solver; escalate on stall signals (`03-architecture.md` section 3).
- **Benefit [est]:** if most solvable challenges fall to rung 1, the spend is about one run instead of five. This is an upper bound on savings for those challenges, assuming equal per-run cost.
- **Trade-off:** more wall-clock time per hard challenge, because the race happens later. Stall detection can misfire and escalate too early or too late.
- **Accuracy risk [risk]:** this is the main accuracy question. ctf-agent's race gives 5 chances at once. The ladder gives them in sequence. The benchmark must measure solve rate at each rung.

### S3. Ledger instead of transcript
- **Mechanism:** store structured facts (`hypothesis`, `tried`, `recovered`, `dead_end`, `artifact`) in SQLite, each at most 300 chars plus an evidence reference. Solvers receive the ledger plus the last few turns.
- **Benefit [est]:** input size stops growing with turn count. It becomes roughly constant after about 10 turns.
- **Trade-off:** the model must write facts well. Bad facts lose information. Mitigate with a fact-writing tool and a turn-end checkpoint.
- **Accuracy risk [risk]:** medium. The task-specific detail that matters (for example, an exact offset) can be dropped. Keep evidence references so it can be reloaded from disk.

### S4. Head+tail output truncation with binary stubs
- **Mechanism:** keep the first 40 and last 40 lines, plus a line count, and write the full output to a file the solver can `grep` or `sed` on demand. Replace binary content with `file` output and a hexdump head.
- **Benefit [est]:** caps each tool result at about 2 to 4 KB instead of 24 KB. ctf-agent's head-200 cut has no tail, so it often drops the end of a hexdump or the error at the end of a log. Head+tail plus on-demand reads keeps those.
- **Trade-off:** the solver makes one extra call to read more. That costs a turn.
- **Accuracy risk [risk]:** low with the on-demand file path. High if the output file is not reachable.

### S5. Output-only-the-flag contract
- **Mechanism:** final answer is the flag only, enforced by a structured `submit_flag` tool, not free text. ctfdex already does this (`main.py`, "Output ONLY the flag").
- **Benefit [est]:** answer tokens are negligible. More importantly, the output is machine-checkable, so parsing errors do not trigger retries.
- **Trade-off:** none significant.
- **Accuracy risk:** none.

### S6. Capped few-shot retrieval
- **Mechanism:** retrieve top 3 (not 5) from the writeup index. Inject a capped excerpt of `solve_code` (first 60 lines, or the part containing the core technique), not the full file. Embed `solve_code` as well, which ctfdex omits (`build_embeddings.py:43`).
- **Benefit [est]:** injected examples drop from roughly 5 full files to 3 excerpts. The prompt shrinks by a large share (order of magnitude to be measured).
- **Trade-off:** excerpts can cut the critical part. Pick excerpts by technique tag, not by line count alone.
- **Accuracy risk [risk]:** medium. Measure retrieval hit quality with and without it (ablation in `06`).

### S7. Prompt caching with a stable prefix
- **Mechanism:** keep system prompt, tool schemas, and category skill text in a fixed prefix. Put per-challenge text after it. Use the provider's cache (Bedrock explicit, Anthropic automatic, OpenAI automatic) as ctf-agent does (`models.py:106-111`).
- **Benefit [est]:** cached input is billed at a fraction of normal rate on most providers. Needs measuring against the provider's cache price, which I have not verified.
- **Trade-off:** cache lifetime is short. Long idle gaps lose the cache.
- **Accuracy risk:** none.

### S8. Stall detection and loop guard
- **Mechanism:** ctf-agent's deque loop detector (warn at 3 identical tool signatures in a window of 12, break at 5) (`loop_detect.py:22-42`), plus a "no new fact in K turns" rule.
- **Benefit [est]:** cuts wasted repeated calls. Also drives the ladder.
- **Trade-off:** false positives on legitimately repeated commands (for example, retrying a flaky connection). Allow a retry count for network calls.
- **Accuracy risk [risk]:** low with the retry allowance.

### S9. Per-challenge budget ceiling
- **Mechanism:** each challenge has a token and dollar budget tied to its category tier (`ctf-orchestrator` has fast, standard, and deep tiers). On exhaustion, the challenge goes to human review instead of continuing.
- **Benefit [est]:** bounds the worst case. None of the seven repos has this.
- **Trade-off:** hard challenges may be cut off. Set the ceiling by tier and review cut-offs.
- **Accuracy risk [risk]:** real, but it is a conscious trade. The benchmark reports the solve rate at each ceiling (Pareto curve).

### S10. Submission dedup and cooldown
- **Mechanism:** SHA-256 of each candidate flag stored in `submission`. Escalating cooldown after wrong submissions (ctf-agent `swarm.py:153`).
- **Benefit [est]:** avoids duplicate network calls and CTFd lockouts.
- **Trade-off:** none significant.
- **Accuracy risk:** none.

### S11. Model routing by task, not by default
- **Mechanism:** the cheap model does triage and classify. The stronger model is used only in rung 2 and above. Vision models only when an image is present (ctf-agent `models.py:41-47` already tags vision models).
- **Benefit [est]:** depends on price ratio between tiers. Expect the largest saving here.
- **Trade-off:** a weak model may mis-route. Routing errors show up as stalls, which then escalate, so the ladder absorbs them.
- **Accuracy risk [risk]:** medium on hard categories. Measure per-category.

### S12. Skip the coordinator LLM
- **Mechanism:** scheduling, spawning, killing, and submission are plain Python. The LLM only runs inside solvers.
- **Benefit [est]:** removes an always-on session. ctf-agent's own code shows that spawn and kill already happen without it (`coordinator_loop.py:226-230`).
- **Trade-off:** no cross-challenge strategy from an LLM. The framework does simple priority by points instead.
- **Accuracy risk:** low. The coordinator's guidance value is unmeasured.

### S13. Reuse existing skills rather than re-prompting
- **Mechanism:** category knowledge lives in the `ctf-*` skill files on this machine, loaded only for the routed category. Do not paste them into every prompt. Pass the path, and let the solver read only what it needs.
- **Benefit [est]:** avoids sending large static guidance on every turn.
- **Trade-off:** the solver spends a tool call to read the skill. Worth it for long skills, not for short ones.
- **Accuracy risk:** none if the path is correct.

## 3. Summary of expected effects (all estimates)

| Strategy | Token effect | Time effect | Accuracy effect |
|---|---|---|---|
| S1 triage | saves a whole call on classified challenges | faster start | neutral |
| S2 ladder | biggest saving on solvable challenges | slower on hard ones | **measure** |
| S3 ledger | input stops growing | neutral | medium risk |
| S4 head+tail | 24 KB → 2 to 4 KB per result | neutral | low risk |
| S5 flag-only | negligible answer tokens | neutral | none |
| S6 capped few-shot | large prompt cut | neutral | medium risk |
| S7 caching | cheaper cached input | neutral | none |
| S8 loop guard | removes repeats | neutral | low risk |
| S9 budget ceiling | bounds worst case | can stop hard ones | conscious trade |
| S10 dedup | fewer submits | neutral | none |
| S11 routing | depends on price ratio | neutral | medium risk |
| S12 no coordinator | removes idle LLM session | neutral | low risk |
| S13 skill by path | avoids repeated static text | neutral | none |

## 4. What the savings are NOT

- Not a claimed percentage. The ctf-agent race is 5× by construction, so the ladder's savings ceiling is about 5× on solvable challenges, assuming equal per-run costs. Real savings depend on solve distribution across rungs and on relative model prices. Both are unknown until benchmarked.
- Not free of accuracy cost. S2, S3, S6, and S11 each carry risk, and the benchmark must show their Pareto trade-off, not assume it.

## 5. Explicit anti-patterns (do not add)

- Sending whole files to the model. Use the file path, read on demand.
- Re-sending the same findings. Send only the diff since last turn.
- Retrying an identical failed command. The loop guard catches it.
- Racing by default. Racing is rung 3.
- Letting an agent run without a budget ceiling.
- Using an expensive model for triage or routing.
