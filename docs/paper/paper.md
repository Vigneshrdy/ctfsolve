# Learning Across Challenges: A Cost-Aware CTF Agent That Reuses Its Own Experience

*Draft, 26 December 2026. Not peer reviewed. Every number comes from a recorded run; section 6 lists what is still missing.*

## Abstract

Language-model agents solve a growing share of Capture-the-Flag (CTF) challenges, but they start every challenge from
nothing: a technique worked out at noon is worked out again, at full price, in the evening. We describe `ctfsolve`, an
agent that plays live events with a cascade of three models of rising price, and add a memory that turns each finished
challenge into a short lesson, retrieves lessons for similar challenges without a model call, and retires those that
never help. On one public event the models solved 24 of 66 challenges, and 58% of the cost went to the strongest model
on challenges it did not solve. In a controlled paired experiment with generated challenge families we measure what the
memory changes when a known type returns. Lessons in prose alone gave no measurable benefit in two
runs (22 vs 21 and 21 vs 20 of 24 solved without and with memory). When each lesson also carried the command that had printed
the flag, a third run on unseen variants solved 23 instead of 19 with 46% fewer turns and 65% fewer tokens. With only eight
families this is promising, not conclusive (p = 0.06 for turns when families are the unit).

## 1. Introduction

A CTF event gives an agent dozens of small, independent problems, a hard success signal (the platform accepts the flag)
and a deadline. Success rate alone says little here. What a team pays for is flags per unit of time and tokens, and both
are lost in two ways: strong models work on hopeless challenges, and all models rediscover the same techniques.

We ask:

- **RQ1.** Where does the cost of a model cascade go in a real event?
- **RQ2.** When a challenge type returns, does a lesson from the agent's own earlier run raise the solve rate or lower the
  turns, tokens and time?
- **RQ3.** Does retrieval stay silent when nothing relevant is known?

Contributions: (1) an open agent for live events in which a flag is submitted only if a command derived and printed it;
(2) a cross-challenge memory that needs one cheap model call per finished challenge and none at retrieval; (3) a
generator of challenge families for paired tests of such memories; (4) a cost breakdown of one real event.

## 2. Related work

**CTF agents and benchmarks.** NYU CTF Bench [1] and Cybench [2] provide tasks and baselines; EnIGMA [3] adds interactive
tools; DeepRed [4] scores partial progress. A recent second look [5] finds a general coding agent on par with engineered
multi-agent designs, which is why we keep the agent itself simple.

**Knowledge for CTF agents.** CRAKEN [6] retrieves from a database of public writeups, CTFAgent [7] adds retrieval of
technical knowledge, and Cyber-Zero [8] uses writeups to synthesise training trajectories. These use what *others* wrote. We
use what the agent itself did, including failures, and need no training. CyberEvolver [9] also learns from the agent's own
failures, by revising its scaffold; we leave the scaffold fixed and carry short texts between challenges.

**Agent memory.** Reflexion [10] reflects on failures of the same task, ExpeL [11] and Agent Workflow Memory [12] extract
rules and workflows, ReasoningBank [13] distils strategies from successes and failures. Our lessons are closest to the last.
Reflections can be confidently wrong and persist [14], and stored experience can carry an attack forward [15]; sections 3.3
and 6 say what we do about both.

**Cascades.** FrugalGPT [16] sends a query to a stronger model only if a cheaper one is not good enough. In a CTF the
platform's answer replaces the learned judge.

## 3. System

### 3.1 Cascade

A challenge passes a scripted triage without a model, then up to three stages (Haiku, Sonnet, Opus) with limits on turns
and context. A stage that ends without a flag leaves a handoff note of at most 250 words. Commands run in one container
per challenge without internet access, which can reach only the services the platform lists for that challenge.

### 3.2 Evidence rule

A flag is accepted only if it appears in the recorded output of a command and was not typed into an earlier one. This keeps
guesses and hallucinated flags away from the platform, and it gives the memory a trustworthy label: a lesson marked
"solved" stems from a run whose flag was derived and confirmed.

### 3.3 Memory

1. **Write.** When a challenge is solved by a model or given up, the cheapest model receives the description, triage, notes
   and up to 14 commands with the start of their output, and writes four lines: SIGNS, METHOD, TRAPS, FIRST. For an unsolved
   challenge METHOD must be "unknown", so that no untested idea is stored as a method. The command that printed the accepted flag
   is found by searching the recorded outputs and stored verbatim, up to 3,000 characters, without a model call.
2. **Clean.** Every submitted flag, and the text inside it, is removed before and after that call.
3. **Retrieve.** TF-IDF cosine similarity between the new challenge (name, description, tags, file types found by triage) and
   the stored ones, plus 0.05 for the same category. Up to two lessons above 0.20 enter the first message, marked as advice
   that may not apply.
4. **Retire.** Each lesson counts how often it was shown and how often a solve followed. After four times without a solve it is
   no longer shown.

No weights change. "Learning" here means a growing, pruned set of texts.

## 4. Method

**Observational (RQ1).** One public jeopardy event in December 2026, played with the cascade before the memory existed. We
report the state of the run's database on 26 December at 19:48 local time, while the event was still being played.

**Controlled (RQ2, RQ3).** `benchmarks/memory.py` generates eight families: RSA with a common modulus and exponents that share a
factor, a signature scheme with short nonces, Mersenne Twister prediction, image and audio steganography, DNS exfiltration,
a small virtual machine, and an LFSR stream cipher. Seeds change parameters, names and stories. One variant per family is
solved first with an empty memory. Three other variants per family (24 challenges) are then solved twice at the same time and
with the same settings: without memory, and with the frozen lessons. To isolate the memory there is one stage only
(`claude-haiku-5-5`, 20 turns). Differences are paired by challenge; p-values come from 20,000 random sign flips, two-sided,
without correction for the number of measures. Variants of one family are not independent, so we also flip whole families
(256 combinations, exact) and rely on that value.

The experiment ran three times, because we changed the memory after looking at the results. Each run trained anew and was
tested on variants not used before (1-3, 4-6, 7-9):

- **A**: prose lessons, first version.
- **B**: prose lessons, after fixing a defect that could cut the decisive command out of the lesson writer's input.
- **C**: as B, plus the verbatim command. This change was motivated by failures in A and B.

## 5. Results

### 5.1 Where the cost goes (RQ1)

| Stage | Challenges that reached it | Flags | Cost on solved | Cost on unsolved |
|---|---:|---:|---:|---:|
| 1 Haiku | 66 | 14 | $0.25 | $0.28 |
| 2 Sonnet | 49 | 6 | $2.95 | $5.22 |
| 3 Opus | 33 | 4 | $3.58 | $17.02 |

Costs are list-price equivalents, $29.30 in total. The first stage found 58% of the flags for 2% of the cost. The last stage,
on challenges that stayed unsolved, took 58% of the cost.

- Of the 23 challenges given up by then, 15 ended with a report that something was missing, often a way to look at a picture. The agent
  had no image tool then; it has one now.
- When both cheaper models reported something missing (10 challenges), no model solved the challenge. The existing rule already
  stops most of these, so only $0.22 of Opus cost was at stake.
- 51 of 1,586 commands failed on a Python module that was not installed. `cv2` was missing in 7 challenges, `scipy` in 5. Both are
  installed now.

### 5.2 Does the memory help when a type returns? (RQ2)

24 challenges per arm and run; "off" is without memory, "on" with it.

| Run | Trained | Solved off / on | Turns off / on | Tokens off / on | Cost off / on | p, turns, by family | p, tokens, by family |
|---|---:|---:|---:|---:|---:|---:|---:|
| A prose | 7 of 8 | 22 / 21 | 181 / 167 | 2.12M / 1.71M | $0.14 / $0.11 | 0.84 | 0.88 |
| B prose, fixed | 6 of 8 | 21 / 20 | 164 / 191 | 1.89M / 2.43M | $0.13 / $0.15 | 0.73 | 0.59 |
| C prose and command | 8 of 8 | 19 / 23 | 213 / 114 | 2.83M / 1.00M | $0.18 / $0.08 | 0.06 | 0.17 |

**Prose alone did not help.** On image steganography it may have hurt: without memory 6 of 6 were solved in A and B, with it 3 of
6. The stored method said that "a non-default combination of order, channel, bit" had worked, without naming it, and
the solver spent its turns on a broad search.

**With the command, the known type was solved in far fewer turns.** In C, turns fell in five families, rose slightly in two and
stayed equal in one. Two families carry most of the effect: DNS exfiltration (0 of 3 solved in 64 turns, against 3 of 3 in 9) and
image steganography (48 against 16 turns). The gain in solves (19 to 23) is within chance (p = 0.50 by family), and so
is the time (1,075 s against 789 s, p = 0.51). On the 19 challenges that both arms solved, time did not fall at all (571 s against 662 s).
Families that the model already solves in about three turns gain nothing.

Writing the eight lessons cost about $0.01 per run, next to $0.04 to $0.06 for solving the training challenges.

**What C does not show.** C differs from B in the memory, the test variants and the training outcome (8 of 8 solved, against 6), so
the difference between B and C cannot be credited to the command alone. The off arm alone varied between 164 and 213
turns across runs.

### 5.3 Retrieval (RQ3)

Lessons were found for 21 to 24 of the 24 returning challenges. In a leave-one-out check on the 43 lessons of the real event, related
challenges scored 0.30 to 0.45 and most unrelated ones below the threshold of 0.20. We did not measure whether a wrongly
retrieved lesson hurts.

## 6. Limitations

- **One event, observed, not sampled.** The cost table describes one run on one event and has no control.
- **The favourable case.** The controlled experiment assumes that a known type returns. How often that happens in real events is not
  measured here.
- **Self-made challenges.** We built the families ourselves, and their hidden quirks (bit order, direction) reward knowing the type.
- **Few families, one model, one training run per version.** Eight families are eight independent units; only large effects show.
- **The design was changed between runs.** C is the third attempt. It used fresh variants of families we had already seen fail.
- **Credit is loose.** A solve after a lesson counts for the lesson even if it was not needed.
- **Poisoning.** A hostile challenge could try to plant a lesson. Lessons are cleaned, capped and marked as advice, and the solver
  is sandboxed, but we did not test an attack.
- **Contamination.** Lessons leak solutions when the same challenge is run twice. Comparisons of solvers must use `--no-memory`.

## 7. Ethics

The agent is meant for events whose rules allow AI agents, and asks the operator to confirm this. It reaches only the services
that the platform lists, and does not scan or flood. Before publication, organisers should be asked for consent to name their
event and to release transcripts.

## References

1. M. Shao et al. *NYU CTF Bench.* arXiv:2406.05590
2. A. K. Zhang et al. *Cybench.* arXiv:2408.08926
3. T. Abramovich et al. *EnIGMA.* arXiv:2409.16165
4. A. Al-Kaswan et al. *Do Agents Dream of Root Shells? (DeepRed).* arXiv:2604.19354
5. Y. Bouchari et al. *Autonomous LLM Agents & CTFs: A Second Look.* arXiv:2605.21497
6. M. Shao et al. *CRAKEN.* arXiv:2505.17107
7. Z. Ji et al. *Measuring and Augmenting Large Language Models for Solving Capture-the-Flag Challenges.* arXiv:2506.17644
8. T. Y. Zhuo et al. *Cyber-Zero.* arXiv:2508.00910
9. Y. Fan et al. *CyberEvolver.* arXiv:2605.26195
10. N. Shinn et al. *Reflexion.* arXiv:2303.11366
11. A. Zhao et al. *ExpeL.* arXiv:2308.10144
12. Z. Z. Wang et al. *Agent Workflow Memory.* arXiv:2409.07429
13. S. Ouyang et al. *ReasoningBank.* arXiv:2509.25140
14. P. Dixit et al. *Honest Lying.* arXiv:2605.29463
15. R. Lin et al. *Safety in Self-Evolving LLM Agent Systems.* arXiv:2606.23075
16. L. Chen et al. *FrugalGPT.* arXiv:2305.05176

## Next experiments, in order of value

1. Freeze the code. Compare off, prose, command, and both on the same variants, with at least 20 families and 5 repeats.
2. Replace the generated families with public challenges: learn from one year of an event, test on the next.
3. Give deliberately wrong lessons, and lessons planted by a hostile challenge, and measure the harm.
4. Repeat with the full cascade and a second vendor's models.

Raw results: `results-a.json`, `results-b.json`, `results-c.json` in this folder. Reproduce with `python -m benchmarks.memory runs/x 10`.
