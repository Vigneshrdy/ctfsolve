# CTFdex + Ingestion/Submission Prior Art (RAG, scraping, submission layers)

Scope: 4 local repos. REPO A = ctfdex (primary). B=ctf-dl, C=CTFd-Python, D=auto-ctfd.
All paths relative to `/tmp/claude-1000/s/207264341723/scratchpad/repos/`.
Read-only analysis; nothing executed.

## REPO A — ctfdex (Techie-Ernie/ctfdex): RAG retrieval over past writeups

### Takeaway
IMPLEMENTED end-to-end: mine writeup repos → build JSONL dataset → FAISS embeddings →
retrieve top-5 similar solves → inject solve-code into a CLI-agent prompt (Codex OR Claude
CLI subprocess) → extract flag → submit via Playwright (CTFd) or GraphQL (Cyberthon).
No LICENSE file present in the clone (ctfdex/ has no LICENSE*).

### Retrieval pipeline (embeddings / vector store / chunking / injection)
- Embedding model: `sentence-transformers/all-MiniLM-L6-v2` — `retrieval.py:15`, `build_embeddings.py:16`. 384-dim, dim read via `model.get_sentence_embedding_dimension()` `build_embeddings.py:93`.
- Vector store: FAISS `IndexFlatIP` (inner-product, exact flat, no ANN) `build_embeddings.py:95`. Embeddings L2-normalized (`normalize_embeddings=True` `build_embeddings.py:69`, `retrieval.py:104`) so IP == cosine.
- Index artifacts: `embeddings/ctf_index.faiss` + `embeddings/ctf_metadata.json` (parallel list; FAISS row i ↔ metadata[i]) `build_embeddings.py:18-19,114-116`.
- NO chunking: one vector per challenge record (whole writeup+code concatenated). Embedding text = `"{challenge_name} {category} {techniques} {writeup_text}"` `build_embeddings.py:32-43`. Note solve_code is NOT embedded, only name/category/techniques/writeup.
- Retrieval: `retrieve_similar(description, k=5)` `retrieval.py:79` — encodes challenge DESCRIPTION only, `index.search`, maps indices→metadata, returns dict{challenge_name, techniques, solve_code, writeup_text} `retrieval.py:70-76`. Thread-safe lazy singleton load (`_LOAD_LOCK`/`_QUERY_LOCK` `retrieval.py:19-20`). Graceful degrade: if faiss/sentence-transformers missing or index absent → returns `[]` `retrieval.py:38-50,85`.
- Injection into LLM: `main.py:3231` `retrieve_similar(challenge_desc, k=5)` → `build_examples_section()` formats each as `"Example N / Technique: ... / Solve code: <full solve_code>"` joined by `---` (main.py build_examples_section). Embedded into prompt under heading `"Similar solved examples (retrieved from historical writeups):"` `build_prompt()` `main.py:3171-3189`. Token efficiency: injects FULL solve_code of 5 examples (no truncation/summarization) — potentially large; writeup_text retrieved but NOT put in examples section (only techniques+code injected).

### Corpus mining (mine_repos.py = yes, mines GitHub writeup repos)
- `mine_repos.py:9-15` GitHub CODE search queries target solver idioms: `"from pwn import *"`, `"import pwn"`, `"from z3 import *"`, `"from sage.all import"`, `"import angr"`, `"pwntools remote("` (all `language:python`).
- Repo search by CTF event names `mine_repos.py:17-26`: greyctf, cyberthon, sctf, whitehacks, picoctf, ductf, csaw, seetf; query template `'"{t}" writeup in:name,description,readme'` `mine_repos.py:226`.
- Curated seed: `ctfs/write-ups` `mine_repos.py:30-34`. Endpoints: `api.github.com/search/code`, `/search/repositories` `mine_repos.py:37-38`; HTML search fallback `github.com/search` `mine_repos.py:241`. Auth: `GITHUB_TOKEN` env → `Authorization: Bearer` `mine_repos.py:125-127`. Rate-limit aware (retries/sleeps). Clones shallow: `git clone --depth 1 <clone_url> <dataset_dir>` `mine_repos.py:588-618`.

### build_dataset.py (clones → dataset_index.jsonl)
- Walks `dataset/<repo>/` dirs; a challenge = dir containing a solver file (`solve.py/exploit.py/solution.py/solver.py/exp.py/pwn.py` `build_dataset.py:7-14`) + optional writeup (`README.md/writeup.md/solution.md` :16).
- Filters: solver must be ≥30 lines (`line_count < 30` skipped :263-266); dedupe by sha256 of writeup+code :275-280.
- Record fields `build_dataset.py:197-212`: challenge_id (sha1 seed), ctf_name, year (regex `20\d{2}` :115), challenge_name, category (keyword infer :84-106 from path: pwn/crypto/rev/web/forensics/misc/osint/unknown), source_repo, writeup_path, writeup_text, solve_script_path, solve_code, techniques (regex dict :20-31: buffer overflow/ret2libc/ret2win/format string/xor/rsa/sqli/ssti/cmdi/path traversal), tools_used (regex :33-42: pwntools/z3/sage/angr/binwalk/hashcat/requests/scapy).
- Flow: `mine_repos.py` → `dataset/`; `build_dataset.py --dataset-dir dataset --output dataset_index.jsonl`; `build_embeddings.py --input dataset_index.jsonl` → `embeddings/*`. (AGENTS.md:104-110)

### Three scrapers: which is LLM-driven vs deterministic
- `scraper.py` = DETERMINISTIC, the real one used by main.py. Class `CTFdScraper` `scraper.py:12`. Two platforms:
  - `ctfd`: Playwright Chromium browser automation. Login fills first-visible user/pass selectors `scraper.py:381-441`; scrape clicks `.challenge-button`, reads `#challenge-window` modal `.challenge-name/.challenge-desc/.challenge-value/.challenge-files a` `scraper.py:443-508`; submit fills `input[name=submission]`+`#challenge-submit` `scraper.py:510-551`.
  - `cyberthon`: GraphQL over `requests` (no browser). Login mutation `authenticateUser(email,password)` → Bearer token `scraper.py:178-193`; scrape `competition(id){challenges{...files{url name}}}` with per-challenge fallback query `scraper.py:233-323`; submit mutation `createSubmissionForChallenge(id,input:{type:SINGLE_FLAG,flag}){status}`, success == status `CORRECT` `scraper.py:355-376`. graphql_url auto-derived `play.` → `api.` host `scraper.py:68-79`.
- `scraper_agent.py` = LLM-driven (scrapegraphai `SmartScraperGraph`), model `openai/gpt-4o-mini` (env `CTFDEX_LLM_MODEL`) `scraper_agent.py:19`. Big NL prompt to extract challenge JSON `scraper_agent.py:41-60`. Explicitly DISABLED for auth flows ("unreliable for stateful login", returns None if login_required `scraper_agent.py:31-38`) → falls back to deterministic `CTFdScraper` `scraper_agent.py:68-83`. Standalone script, NOT imported by main.py.
- `scrapegraph_agent.py` (14KB, not read in depth) = the scrapegraphai experiment variant; same family as scraper_agent, not wired into main orchestration.
- Verdict: production path is deterministic `scraper.py`; LLM scrapers are experimental/standalone fallbacks.

### database.py schema (SQLite db/challenges.db)
- `challenges(id PK, name, description, solved INTEGER default 0)` `database.py:20-26`.
- `solves(id PK, challenge_name, flag, timestamp default CURRENT_TIMESTAMP)` `database.py:30-36`.
- `insert_challenge` upserts by name; `mark_solved` sets solved=1 + inserts solve row `database.py:41-77`. Thread-locked init. Minimal — state tracking only, no embeddings/metadata here.

### Submission flow + test_cyberthon_submission.py
- `test_cyberthon_submission.py` is a CLI harness (NOT pytest): `--config --challenge --flag --submit --list`. Builds `CTFdScraper(platform=cyberthon)`, scrapes list, finds challenge by name, optional `scraper.submit_flag(name, flag)` `test_cyberthon_submission.py:91-132`. Dry-run by default; `--submit` required to actually POST.
- In main.py: `solve_and_submit()` `main.py:3192` downloads files, retrieves similar, builds skill guidance + prompt, runs solver subprocess, `extract_flag()` `main.py:2091-2103` (regex `flag_format\{[^{}\n]+\}`), submits via scraper, marks solved.

### LLM / model / solver execution
- Provider switch `solver.provider`: `codex` | `claude` `main.py:56`, `config.yaml:17`.
- Codex path `build_codex_exec_cmd` `main.py:2869`: `codex exec - --skip-git-repo-check --model <codex_model> --sandbox <codex_sandbox> --add-dir ...`. Config models seen: `gpt-5.4` (config.yaml:26), `gpt-5.3-codex` (sample:28). Sandbox `danger-full-access`. Optional pinned `npx -y @openai/codex@<ver>` `main.py:2877-2879`.
- Claude path `build_claude_exec_cmd` `main.py:2897`: `claude --print --output-format text --model <opus/sonnet> --permission-mode acceptEdits --max-turns 10 [--dangerously-skip-permissions] [--append-system-prompt] --add-dir ...`.
- Prompt sent via stdin to `subprocess.Popen(... stdin=PIPE, cwd=chall_dir)` `main.py:2965-2973`. Parallel race of N agents (`parallel_codex_agents`, `enable_multiple_codex_agents`).
- Skill routing: `classify_challenge_skill` keyword/extension scoring `main.py:2693-2808` picks a local `ctf-*/SKILL.md` (ctf-skills dir), injected as "CTF skill routing (local repo guidance)" naming primary/secondary/dispatcher skill paths `main.py:2810-2838`, `build_prompt:3164-3169`.

### Core solve prompt (compact quote, main.py:3171-3189)
```
You are an expert Capture The Flag (CTF) player.
...Challenge Name: {name}\nChallenge Description: {desc}
All files required to solve the challenge are in the current working directory.
{skill_guidance}
Similar solved examples (retrieved from historical writeups):
{examples_section}
Task: Determine the correct flag for this challenge.
Output rules:
- Output ONLY the flag
- The flag format is exactly {flag_format}{...}
- If the flag cannot be determined, output {flag_format}{unknown}
- [MAY use network / MAY install packages / MAY inspect outside files — toggled by config]
```
Output contract: emit only the flag (token-efficient output). Retry loop feeds previous
output back as "Previous attempt was incorrect... try a different approach" `main.py:3125-3131`.

### Inferences (A)
- Retrieval is "poor-man's RAG": exact flat FAISS, whole-doc vectors, no reranking, query=description only → recall limited but simple/dependency-light. Good enough as a few-shot example provider, not a precise KB.
- Injecting full solve_code of 5 neighbors is the main token cost; a reranker + code-dedup/summarize would help.

### Gaps (A)
- scrapegraph_agent.py internals not fully read (confirmed experimental, not in main path).
- Actual main.py orchestration/threadpool entrypoint (`main()` ~3449+) only skimmed via grep.

---

## REPO B — ctf-dl (bjornmorten/ctf-dl): best ingestion prior art. MIT (c)2025 bjornmorten
### Takeaway
Thin, well-factored CLI downloader. ALL platform-adapter logic is delegated to the external
`ctfbridge` library — ctf-dl itself is orchestration + Jinja2 output templating. Cleanest
adapter design in the cluster (by reference).
### Platform-adapter design
- `ctfdl/challenges/client.py:1-14`: `create_client(url)` from ctfbridge auto-detects platform; `client.auth.login(username/password)` or `login(token=...)`. No per-platform code in ctf-dl.
- Platforms (via ctfbridge, README): CTFd, rCTF, GZCTF, HTB, EPT, Berg, CryptoHack, pwn.college, pwnable.{tw,kr,xyz}.
- `ctfdl/challenges/downloader.py`: async. `client.challenges.iter_all(categories, min_points, max_points, solved=..., detailed=True, enrich=True)` `:51-58`; per-challenge `client.attachments.download_all(chal, save_dir, progress, concurrency)` `:144-149`. asyncio.Semaphore(config.parallel) bounded concurrency `:65,89-91`. Typed exceptions: UnknownPlatformError/UnknownBaseURLError/LoginError/MissingAuthMethodError/NotAuthenticatedError `:5-11,28-49`. Event-emitter decouples UI from logic (`emitter.emit(...)`).
- Models: `ctfbridge.models.challenge.Challenge, ProgressData`; local `ChallengeEntry(data,path,updated)` `core/models.py`.
### Output layout
- Jinja2 templates under `ctfdl/resources/templates/`: challenge variants (default/json/minimal .yaml), folder_structure (default/flat), index (grouped/json). Default layout: `challenges/<category>/<slug>/README.md` + `files/` `README.md` output tree. `--output-format json`, `--zip`, `--categories`, `--update`, `--list-templates` CLI flags.
### Inference (B)
- Adopt the ctfbridge interface shape (`create_client`→`auth.login`→`challenges.iter_all`→`attachments.download_all`) as the ingestion abstraction; it already normalizes 9+ platforms. ctf-dl shows the clean wrapper: async + semaphore + event emitter + Jinja output.
### Gaps (B)
- ctfbridge source not in this clone; its internal adapter/plugin registry (how platforms are detected/registered) is external and not inspectable here.

---

## REPO C — CTFd-Python (azan121468): standalone CTFd REST scripts. (LICENSE header not captured; README present)
### Takeaway
Concrete, copy-pasteable CTFd v1 REST calls for download/submit/solves/instance. Auth is
`Authorization: Token <token>` OR `Cookie: session=<cookie>`. Best reference for exact CTFd
endpoints.
### Endpoints & auth (base `url` + `/api/v1`, config.ini)
- Auth: `Authorization: Token {token}` else `Cookie: session={cookie}` (all scripts). Admin token example in config.ini (`ctfd_...`). CSRF via `Csrf-Token` header for container ops.
- `download.py`: `GET {api}/challenges` list `:66`; `GET {api}/challenges/{id}` detail `:71`; files via `urljoin(base_url, file_path)` download `:127-142`. Also generates helper scripts per challenge (submitter/solves/instancer/hints) + README; classifies into category folders `:224`.
- `submit.py`: `POST {api}/challenges/attempt` json `{challenge_id, submission}` `:40`; success if response text contains `Success`/`Correct` `:50`; then optionally kills instance.
- `solves.py`: `GET {api}/challenges/{id}/solves` → list of {name,date} `:33-40`.
- `instance.py` (CTFd containers plugin): `POST {base}/containers/api/request` `{chal_id}` to start, `POST {base}/containers/api/stop` to stop; needs `Csrf-Token` header; response gives `connect` tcp (`nc host port`) or web URL `:38-...`. (uses pwntools `args`.)
### Inference (C)
- These are the canonical CTFd flag-submission (`/api/v1/challenges/attempt`) and listing endpoints — the exact calls a submission layer needs if NOT going through ctfbridge. Container-instancer endpoints (`/containers/api/{request,stop}`) are a bonus for dynamic pwn/web challenges.

---

## REPO D — auto-ctfd (pl4nty): DEPLOY-only. MIT (c)2023 Tom Plant
### Takeaway
IRRELEVANT to solving/ingestion. It is a GitHub-template repo that DEPLOYS author-submitted
challenges TO CTFd via GitHub Actions + `ctfcli` (CTFd's official CLI). Opposite direction.
### Confirmation / reusable bits
- requirements.txt = only `ctfcli @ git+https://github.com/CTFd/ctfcli`. Workflows (`.github/workflows/*`) run `ctf challenge deploy`/pages/containers to CTFd; issue-form → Jinja `challenge.jinja2` → PR (`create.yml`). Auth = `.ctf/config` with `access_token = CTFD_TOKEN`, `site_password`. Container deploy to Managed CTFd / k8s / Azure / kCTF.
- Reusable-for-solving: essentially nothing. Only tangential: confirms `ctfcli` exists (admin-side CTFd API wrapper) and the CTFd challenge schema (name/author/category/description/flags/value/type, dynamic scoring) in `.github/schema.yml` + `challenge.jinja2` — useful only if the framework ever ingests challenge.yml specs rather than scraping a live site.

---

## Cluster synthesis

### Takeaway
For INGESTION adopt ctf-dl/ctfbridge's adapter interface; for SUBMISSION the cleanest is
also ctfbridge (`client.submit`), with CTFd-Python's raw `/api/v1/challenges/attempt` as the
no-dependency fallback. For the KNOWLEDGE layer, ctfdex's mine→dataset→FAISS pipeline is the
only RAG implementation present and is worth stealing wholesale (then upgrading).

### Cited findings / recommendations
- Cleanest CTFd adapter: ctfbridge's `create_client(url)`+`auth.login`+`challenges.iter_all`+`attachments.download_all`, wrapped async-with-semaphore like `ctf-dl/ctfdl/challenges/downloader.py:51-149`. Multi-platform (9+) for free, typed errors, event emitter decoupling.
- Reusable ingestion: ctf-dl's Jinja2 output variants + category/points/solved filters; ctfdex's `build_dataset.py` normalization (solver-file heuristics, ≥30-line filter, sha256 dedupe, technique/tool regex tagging) for turning any writeup corpus into records.
- Reusable submission: ctfdex `scraper.py` gives both a CTFd Playwright submitter AND a Cyberthon GraphQL submitter (`createSubmissionForChallenge`). CTFd-Python gives the raw REST submit (`POST /api/v1/challenges/attempt {challenge_id,submission}`, `Authorization: Token`). Prefer ctfbridge; keep CTFd-Python calls as dependency-free fallback + container-instancer (`/containers/api/request|stop`).
- Embeddings/retrieval worth stealing: ctfdex all-MiniLM-L6-v2 + FAISS IndexFlatIP + metadata-list sidecar (`retrieval.py`, `build_embeddings.py`) — minimal, graceful-degrading, thread-safe. Inject as few-shot "similar solved examples" in solver prompt (`main.py:3171-3189`).

### Inferences
- Upgrades over ctfdex RAG if adopted: embed solve_code too (currently excluded `build_embeddings.py:43`), add chunking + a cross-encoder reranker, query with full challenge context (name+files+category) not just description, and summarize/truncate injected solve_code to cut tokens.
- Submission abstraction should mirror ctfbridge even if backend is raw REST, so CTFd/rCTF/Cyberthon/GraphQL all hide behind one `submit_flag(challenge, flag)->status`.

### Licenses
- ctfdex: NO LICENSE file in clone (unlicensed/all-rights-reserved by default — caution reusing code directly).
- ctf-dl: MIT © 2025 bjornmorten (LICENSE present). ctfbridge: external, license unverified here.
- CTFd-Python: LICENSE header not captured in listing (README present); verify before reuse.
- auto-ctfd: MIT © 2023 Tom Plant (LICENSE.txt).

### Gaps
- ctfbridge internal adapter/plugin registry not in any clone (external dep) — cannot confirm how platforms are registered/detected.
- ctfdex has no LICENSE; reuse of its code may be legally restricted despite being the richest reference.
