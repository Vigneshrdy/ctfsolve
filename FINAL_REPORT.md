# ctfsolve — Final report

## Fast solver (`ctfsolve play`), branch `fast-solver`, 2026-12-22

### Old and new solver, fresh sample
Measured on 2026-12-22, before the fixes in `a2f7020` and `b3a5f88` were complete; it was not repeated with them.

Ten imported challenges that no `play` run had worked on, drawn at random with a fixed seed from the 19 that have an attached file. Same model ladder (Haiku 5.5, Sonnet 5.6, Opus 5.6), five in parallel, a fresh player account for each solver, the same text and files, and the same limits per challenge (30 turns, $1, 300,000 tokens). Tokens are input, cache writes, cache reads and output together. Both are priced from recorded tokens with one price list; dollars are list-price equivalents on a subscription, not charges. Per challenge: `benchmarks/compare-2026-12-22.json`, made by `benchmarks/compare.py`.

| solver | solved within the limits | solved at all | tokens | cost | time | per solve within the limits, failures included |
|---|---:|---:|---:|---:|---:|---|
| old | 4 | 4 | 1,375,168 | $0.197 | 283 s | 343,792 tokens, $0.049 |
| new | 5 | 6 | 1,371,829 | $0.713 | 332 s | 274,366 tokens, $0.143 |

How to read it:
- **The new solver is not generally cheaper.** It solved one more challenge within the limits, with as many tokens in total and 3.6 times the cost, because it moves on to Sonnet and Opus where the old one gives up with Haiku.
- On the four challenges that both solved it used 47,238 tokens against 86,384 (55%), at about half the cost ($0.006 against $0.012).
- One of its two extra solves (`the-night-desk`) needs a remote service, which the old solver cannot reach by design. The other (`Magic Star`) took 37 turns and 491,968 tokens, so it is not counted within the limits. The old solver enforces the limits while it runs; for the new one they were applied afterwards.
- Of the four that neither solved, three depend on remote services that did not answer. The fourth (`Salt Shed`) was cut short: the CLI answered with `claude-opus-4-8`, which had no price then, and the solver stops in that case. The price was added after the run, so the result might have been different.
- One run each. The variation between runs of the same solver was not measured, and one solve more or less is within what chance can do. The time of the new solver includes downloading the attachments.

### Earlier comparison, not like for like
On another ten challenges both solvers solved the same four. The old one used 1,907,111 tokens and $0.267; the new one 633,581 and $0.727 in a first run (`89007b6`), and 376,437 and $0.275 in a second (`a68ca89`) after changes made because of the first. An earlier version of this report concluded that the new solver needs a fifth of the tokens. That does not hold in general: the old solver was not shown the descriptions, the second run was tuned on the same sample, most of the gain came from handing challenges with missing files to the operator, and the fresh sample above does not confirm it.

### Models that answered instead of the configured one
Some Sonnet 5.6 and Opus 5.6 requests were answered by `claude-sonnet-5` or `claude-opus-4-8`. The cause was not established. These turns are charged at the price of the model that answered.

### Not measured or not done
- **verialabs/ctf-agent on the same ten:** not run, its cost was not approved. The target of at most 25% of its tokens per solve is unmeasured.
- Platforms other than CTFd, team mode, a public event, and workers on two physical machines.
- The full 43-challenge benchmark.

### Reviews
Every phase was reviewed by Codex; the findings are in `review/`. Rounds up to 2026-12-22 used `gpt-6.2-astra`. The last ones, from 2026-12-24, used `gpt-6-luna`, a smaller model, because the account no longer offered the other. The last review passed, but it covered only the last fix (`b3a5f88`); the earlier fixes were checked in the round before it. The global dollar budget is a threshold for starting requests, not a hard ceiling.

## Phase 10 consolidated status (supersedes the open items below)

**Start:** `3656810`. **Release candidate:** `79a42e0` (pushed to `origin/main`). Archive: `runtime/release/ctfsolve-79a42e0.tar.gz` (297 tracked files, built with `git archive`; no credentials, evaluator answers, runtime databases or audit logs).

### Commits (Phase 10)
`c875aa9` allowlist one synthetic placeholder finding · `1ba2a5a` record benchmark run status and retain newest completed run · `447fbda` show blocked and unavailable challenge states in report · `386a81b` run integration submissions as the validator player account · `01da50c` keep flag files owner-only, redact run records, pin codex resume model · `f7eb1f4` re-freeze benchmark manifest · `938d3d0` document architecture, dependencies and attribution status · `ed093c7` flush ctfd redis cache on restore; allow disposable-copy overrides · `0c3ae2f` add attribution notice · `8168dd4` record phase 10 results · `79a42e0` fix review findings, re-freeze.

### Decisions executed
- **apletgpt-at-home:** blocked. Config reason lists both unblock options. No modified fixture.
- **lab-admin submissions:** backup first, then the 23 earliest test submissions removed (6 correct, 17 incorrect). Score 800 → 0, as predicted. The 13 later test submissions were kept, per the directive.
- **Gitleaks:** synthetic token confirmed not a credential, allowlisted by fingerprint, history not rewritten. Gitleaks run before the push: history exit 0; tree findings only in git-ignored files.
- **Retention:** explicit `run.json` status. Dry run: 8 existing runs, all kept (no metadata); nothing removed.
- **Viewer:** blocked and unavailable states, state filter, counts.
- **prowl-agent hook:** the `prowl-agent` binary is not installed. Not installed here (upstream code, needs your go-ahead). Global skill not modified.
- **Kali reproducibility:** the mirror snapshot is unreachable from this host, so no immutable pin. A no-cache rebuild reproduced all 111 lock entries today. Not reproducible beyond the mirror's current state.

### Verification (evidence)
- Offline suite: **234 run, 0 failures, 6 skipped** (the skips: the real-collection test, and live tests when the lab token is absent).
- Live: platform and integration tests **8 of 8 pass** with the token.
- Freeze: `python3 -m benchmarks.freeze --check` → manifest matches tree (re-frozen after the last hashed edit).
- Import idempotency: publish → created 0, existing 56, updated 0, not_published 18, errors 0.
- Disposable copy (`ctfd-copy`, port 8001): restore reproduced a stale-cache failure, fixed `restore.sh`, then the restored copy matched live: 99/99 challenges with identical name, category and value; 91/91 submissions; 80/80 attachment references. Shutdown with `down.sh` kept volumes; `down -v` removed the copy's volumes; live stayed up.
- Sonnet independent review: 13 checks. Blockers and majors found: stale freeze (fixed by re-freeze), unredacted trial-error text (fixed), existing wider-mode flag files not tightened (fixed, with test). Remaining PASS items are listed in IMPLEMENTATION.md Phase 10.
- Original `~/ctf`: not scanned or written by this phase.

### Models and attribution of work
- Haiku worker subagents: implementation and fixes. Sonnet subagents: independent verification. One Opus-requested architecture and attribution review (the executing model was not separately confirmed). This session ran as Haiku 5.5 as the orchestrator; Opus was not used for orchestration.
- GPT-6.2 external review: **not performed** (no access here).

### Third-party code
- Compared every upstream Python file (verialabs/ctf-agent, pentest-copilot, ctfdex, CTFd-Python, auto-ctfd, ctf-dl) against the repo and searched the full history: **no third-party code copied.** Two values reused from ctf-agent (24,000-char output cap; cooldown schedule), credited in `NOTICE.md` and in code comments. Runtime category skills come from `ljagiello/ctf-skills` (MIT per frontmatter).
- **No LICENSE file.** Choosing one is your decision. See `NOTICE.md`.

### Changed facts since the earlier sections
- Open item "23 admin submissions" → **done**.
- Open item "synthetic token in history" → **resolved by allowlist**, history not rewritten.
- Open item "retention rule" → **implemented and dry-run tested**, pending your use of `--apply` (no candidates exist today).
- Open item "blocked state in viewer" → **done**.
- Restore/down on the live lab → still **not run against live**; verified on the disposable copy only.

### Outstanding (needs you)
1. **`~/ctf` reorganised on 2026-12-20** (`black/ bsides/ gdg/ iitm/`). The old roots no longer exist and a scan would now yield 0 records and wipe the publish mapping. Do not scan until the importer supports the new layout. Published challenges are unaffected.
2. **LICENSE choice.**
3. **prowl-agent install** (upstream code), if you want the hook to work.
4. **apletgpt-at-home** remains blocked; decision on option (a) or (b).
5. **13 remaining lab-admin test submissions** kept by decision; remove if you want.
6. **GPT-6.2 external review** not performed.
7. **Full 43-challenge benchmark** not run; harness validated offline only, no model-solving result exists.

---

## Phases 7–9 report (earlier state)

## 1. Executive summary

The local CTF platform is complete for its stated scope: the existing local CTFd (127.0.0.1:8000) holds 56 imported challenges from `~/ctf` and the 43-challenge lab; the benchmark is frozen and its evaluator is tested offline; reliability and operations scripts exist; a static local viewer shows the state. The original `~/ctf` collection was not modified.

Two issues found during review were fixed: a flag leaked into two published challenge descriptions (fixed, live-verified: 0 published descriptions contain a known flag), and a half-published challenge could never be repaired (fixed, with regression tests).

Not done, and needing your decision: `apletgpt-at-home` stays blocked; 23 validation submissions on the personal `lab-admin` account are still present; the full 43-challenge benchmark was not run, per instruction.

## 2. Final architecture

- **Platform:** existing local CTFd (Docker compose, `lab/ctfd/`), bound to 127.0.0.1 only. Images pinned by digest. CTFd is the place to browse, download attachments, submit flags and see solves.
- **Import:** `ctfsolve/collection.py` (discovery, metadata, dedupe, scrub), `ctfsolve/ctf_import.py` (scan and idempotent publish), `ctfsolve/ctfd_admin.py` (REST client), `ctfsolve/archives.py` (guarded archive listing and extraction), `ctfsolve/loose_inventory.py` (read-only review of skipped folders).
- **Instances:** `ctfsolve/instances.py` — one container per challenge with a Dockerfile, on a per-challenge bridge network (masquerade and ICC off), loopback publish, dropped capabilities, read-only root, memory/CPU/pid limits, label-based ownership guard.
- **Accounts:** `ctfsolve/ctfd_participant.py` creates player accounts (`ctfsolve-validator` for live tests, `ctfsolve-benchmark` for trials). Stores hold only name and token, mode 0600. The admin token is used for seeding and account creation only.
- **Benchmark:** `bench.py` + `ctfsolve/runner.py` + `ctfsolve/solver.py`; frozen manifest `benchmarks/lab43.manifest.json`; outcome classes in `ctfsolve/outcomes.py`.
- **Reporting:** `ctfsolve/report.py` writes a static offline page (`runtime/report/index.html`).
- **Operations:** `scripts/` (up, down, backup, restore, clean, test).
- **Storage:** runtime artifacts under `runtime/` (git-ignored). Evaluator answers in `runtime/ctf/evaluator/flags.json` (0600). `lab/answers.json` (git-ignored).

## 3. Agent assignments and actual models

Orchestration was done in this session (environment reports Haiku 5.5). Implementation and fix work went to Haiku worker subagents; independent review went to Sonnet subagents. Opus was not used, although the directive named it as orchestrator. GPT-6.2 external review was not performed (no access in this environment; Codex is disabled by standing instruction).

Model identifiers were set via the Agent tool `model` parameter (`haiku`, `sonnet`). The tool accepted these; I did not independently verify the underlying engine beyond that parameter.

| Task | Model requested | Role |
|---|---|---|
| Fix description flag leak | haiku | implementation |
| Read-only loose-folder inventory | haiku | implementation |
| Benchmark freeze, outcome classes, offline evaluator tests | haiku | implementation |
| Operations scripts and README section | haiku | implementation |
| Static report viewer | haiku | implementation |
| Benchmark account separation | haiku | implementation |
| Review fixes, round 1 | haiku | implementation |
| Independent review, round 1 | sonnet | verification (ran tests, read code) |
| Re-verification of fixes | sonnet | verification (ran tests, checked for weakened tests) |
| Review fixes, round 2 | haiku | implementation |
| Orchestration, Phase 7 scoping, direct edits (compaction defaults, image pins, checks) | this session's model (environment reports Haiku 5.5; Opus was NOT used) | orchestration |

Ownership rule: parallel workers were given disjoint file sets. Shared files were assigned to one worker at a time.

## 4. Commit hashes

Phase 6 (pushed):
- `5d2f900` parse local ctf collection with dedupe and archive listing
- `0479f5e` publish imported challenges to local ctfd
- `9f42de0` add local challenge instances and cli
- `6e99cb9` record phase 6 results
- `a97117f` fix commit note in phase 6 record

Phases 7–9 (listed for push):
- `4d9fc18` scrub flags from descriptions and sync descriptions on publish
- `3a6805c` add read-only inventory of loose challenge folders
- `9446370` freeze 43-challenge benchmark and classify trial outcomes
- `b1e3cf0` run benchmark as its own player account, not admin
- `4fe8f30` refuse to remove or reuse unlabelled instance objects
- `9a7b695` disable compaction by default
- `9d362c4` pin lab ctfd, mariadb and redis images by digest
- `fa4a6f8` add up, down, backup, restore, clean and test scripts
- `0398681` add static local report viewer
- `7a38159` record phases 7-9 in implementation notes
- `7fc824d` add final report for phases 7-9
- `9cf4425` use an obvious placeholder for the planted test token (see section 11, item 15)

## 5. Challenge collection statistics (`~/ctf`)

| Measure | Count |
|---|---|
| Discovered (records and skipped) | 117 |
| Unique challenges | 74 |
| Duplicates | 6 |
| Importable and published | 56 (52 collection, 4 fixtures) |
| Incomplete (draft, not published) | 18 |
| Skipped entries | 37 |
| Deployable locally (Dockerfile) | 1 (blocked) |

Skipped entries (37): 31 loose working folders with no descriptor; 3 `.ctf-work` free-text folders; 2 Challenge Index READMEs; 1 Dockerfile without README.

Loose-folder inventory (`runtime/ctf/loose_inventory.json`, read-only): full 4, partial 27, none 6. Hints are noisy (categories inferred from names). Not imported.

Original collection: unchanged. Before/after snapshot of 3,412 entries identical.

## 6. Platform validation results

- Live tests against the local CTFd, run as the validator player account (`tests/test_platform_live.py`): **5 of 5 pass** — visibility, no duplicate names, attachments byte-identical to source (SHA-256), every published challenge accepts its flag, and wrong → correct → already-solved sequence on the four Phase 5 fixtures.
- Live `tests/test_ctfd_integration.py` passes.
- Publish rerun is idempotent: created 0, existing 56, updated 0, not published 18, errors 0.
- Description leak fix: 0 of 56 published descriptions contain a known flag (61 known values checked).
- Viewer leak check: none of the 61 flag values appear in the generated HTML.

## 7. Test counts and skipped tests

- Default run: `env -u CTFD_TOKEN DOCKER_HOST=unix:///var/run/docker.sock python3 -m unittest discover -s tests -p "test_*.py"` → **214 tests, OK, 5 skipped**.
- The 5 skipped are the live platform tests, which need `CTFD_TOKEN` and a reachable lab. With the token they pass (section 6).
- One earlier run showed a single error in `test_ctfd_integration.test_solve_verified_by_real_platform`. It did not reproduce in three subsequent runs and is not fixed; it is recorded as a transient.
- Benchmark freeze: `python3 -m benchmarks.freeze --check` → manifest matches tree.

## 8. Benchmark harness validation results

- Harness validated offline only. No benchmark was run, and no model or CLI call was made in this phase.
- Evaluator behaviours exercised through `run_challenge` with a fake sandbox and scripted agent: correct, incorrect, duplicate correct submission, missing attachment, wall-clock timeout, turn-cap timeout, token budget (BUDGET_CUTOFF), platform 429 and other adapter errors (PLATFORM_ERROR). Unavailable instance is exercised through the real `DockerSandbox.start` with subprocess mocked.
- Not exercised through `run_challenge`: the `ctfsolve/instances.py` unavailable path (covered by `classify()` and the ownership-guard tests only).
- Outcome classes: SOLVED, INCORRECT, PLATFORM_ERROR, ENVIRONMENT_ERROR, BUDGET_CUTOFF, TIMEOUT. Existing trial rows have no `outcome` field; the viewer shows "not recorded".
- Account separation: bench trials use `ctfsolve-benchmark` (player). The trial reset does not delete users.
- Freeze covers all `ctfsolve/*.py`, `bench.py`, the sandbox Dockerfile and package lock, and the bench config. Answers are digested only.

## 9. Cost accounting limitations

- All cost figures are API-equivalent values computed from CLI usage fields. They are not subscription consumption and must not be read as such.
- The report labels every cost figure "API-equivalent cost, not subscription consumption".
- Fields missing in older runs show "not recorded". No value is invented.
- Budget cutoff is enforced per trial and pilot-wide from measured usage. Overshoot is the final call's excess (the meter checks after each turn).

## 10. Independent verification findings

Two Sonnet review rounds ran the tests and read the code.

Round 1 (no blockers; no secret leaks):
- Major: a half-published challenge could never be repaired. **Fixed**: `ctfd_id` is persisted only after flag and uploads succeed; failed challenges are deleted.
- Major: a restored or wiped lab left a dead benchmark token, with silent platform errors. **Fixed**: the stored token is validated on use and the account recreated if invalid.
- Minor: DB password visible in container argv during backup and restore. **Fixed**: passed via `MYSQL_PWD` inside the container.
- Minor: instance stop and teardown did not verify ownership. **Fixed**: label checks before removal; reuse requires isolation options.
- Minor: stale `compact_after: 6` in README. **Fixed**.
- Minor: freeze covered too little. **Fixed in round 2**.
- Design risk (not fixed): the backup contains the evaluator flags file and the DB dump, unencrypted. Mode 0600 in a 0700 directory. Do not place it in a synced folder.

Round 2 (re-verification): PASS on the round 1 fixes, with these follow-ups, all addressed:
- Freeze digests incomplete (MEDIUM). **Fixed**: covers all `ctfsolve/*.py`, bench, sandbox and config files, with a test.
- Failed delete swallowed (MEDIUM). **Fixed**: recorded in errors; a live orphan is reported and skipped rather than duplicated, with a test.
- Minor: in-memory `ctfd_id` not restored on write failure; name lookup missing `field=name`; name-taken detection too loose; unstable scrub order; docker inspect without `--type`. **All fixed**, each with a test or noted.

Open review item, verified not present in current data: a flag could leak via non-description fields (`event`, `author`, `services`, `title`). Current manifest checked: 0 known flags in any of these. The scrub covers the composed description; other fields are not scrubbed in code.

## 11. Outstanding limitations

1. **apletgpt-at-home remains BLOCKED.** Its nsjail wrapper needs cgroup and namespace privileges that the hardened profile drops. Options: (a) relax isolation for this one container, or (b) build a clearly labelled modified fixture. Not treated as the original challenge. Decision needed.
2. **Validation submissions on the personal account.** `lab-admin` (user 1) holds 23 submissions from earlier validation runs (6 correct, 17 incorrect). Not deleted: destructive, needs approval. Earlier benchmark solves on the admin token also remain on that account.
3. **Blocked state not in the viewer.** The manifest has no field for it, so the viewer shows apletgpt as published.
4. **Retention rule.** `scripts/clean.sh --apply` keeps the newest benchmark run by directory mtime. Needs your confirmation before use.
5. **Restore and down not run against the live lab.** Restore was verified only on tampered copies; backup was verified on a copy.
6. **Reproducibility.** The sandbox rebuild matches all 111 lock entries today. Apt installs are unversioned, and the Kali mirror is not frozen; reproduction is only as good as the mirror.
7. **Container network.** A challenge container can reach the bridge gateway; a host service bound to 0.0.0.0 is reachable.
8. **Compaction in lab config.** `lab/config.lab.json` still sets `compact_after: 6`. Left unchanged because it is a lab setting; the code default is off. Frozen benchmark config keeps 6 deliberately.
9. **Benchmark not run.** Per instruction. Harness validated offline only.
10. **Instance-path coverage.** Unavailable-instance behaviour is tested through the classifier and ownership guards, not end to end through `run_challenge`.
11. **Loose folders.** 31 not imported. Recovery needs per-folder decisions.
12. **Per-team handouts.** 17 records' flags are tied to the recorded copy; another team's download will not validate.
13. **Earlier trial rows** lack an `outcome` field.
15. **Gitleaks finding in history.** Commit `039868149e` (report module) contains a planted, synthetic test token (`ctfd_tok_planted_987654`). It matches no real credential: checked against the lab admin token and the stored player tokens. It was pushed to origin before the scan result gated the push (my mistake: the scan ran after the push in the same command chain). Replaced in `9cf4425`. The history was NOT rewritten; doing so needs your approval because it force-pushes.
14. **Benchmark account** not created on the live lab (it is created on the first `--confirm` run). Reset does not remove it; a DB wipe makes the stored token stale, and the code now recreates it.

## 12. Installation, startup and usage

```bash
# setup (once): creates lab/ctfd/.env with generated secrets
lab/ctfd/setup.sh

# start / stop the local CTFd (127.0.0.1:8000)
scripts/up.sh
scripts/down.sh          # keeps volumes

# import the collection (read-only on ~/ctf)
python3 -m ctfsolve collection scan --root ~/ctf --out runtime/ctf
CTFD_TOKEN="$(grep '^CTFD_TOKEN=' lab/ctfd/.env | cut -d= -f2-)" \
  python3 -m ctfsolve collection publish --out runtime/ctf
python3 -m ctfsolve collection inventory --root ~/ctf --out runtime/ctf   # loose folders, read-only

# local instances (only for challenges with a Dockerfile)
python3 -m ctfsolve instance build|start|stop|restart|reset|status|health <id>
python3 -m ctfsolve instance cleanup --max-age 3600

# local report (static, offline)
python3 -m ctfsolve report --out runtime/report
xdg-open runtime/report/index.html

# tests
scripts/test.sh          # unit tests; live tests run only with CTFD_TOKEN and the lab up

# benchmark (plan only without --confirm; live run spends subscription quota)
python3 bench.py --estimate
python3 -m benchmarks.freeze --check

# backup / restore / clean
scripts/backup.sh <dest-dir>
scripts/restore.sh <backup-dir> --yes     # overwrites the lab database
scripts/clean.sh                          # dry run
scripts/clean.sh --apply --older-than-days 30
```

Note: when your shell sets `DOCKER_HOST` to a stale socket, pass `DOCKER_HOST=unix:///var/run/docker.sock` explicitly.

## 13. Release readiness assessment

Ready for local use: the import, lab platform, live validation, offline test suite, freeze, report and scripts are verified as described above.

Not ready to call complete:
- apletgpt-at-home (blocked, decision needed).
- Validation-submission cleanup on the personal account (approval needed).
- Retention rule (confirmation needed).
- Benchmark results (none produced; harness only validated offline).
- Restore and down against the live lab (untested there).
- Blocked state in the viewer.

Recommendation: release as a local-only lab tool after the four decisions above are made. Do not present benchmark numbers from this phase; none exist.
