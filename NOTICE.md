# Notice and attribution

This repository has **no license file yet**. Choosing one is the owner's decision; until then all rights are reserved by default.

## Upstream projects

Found by comparing every upstream Python file against this repository (exact-line match, normalised, lines of 30+ characters), and by searching the full git history. Nothing else was copied.

| Upstream | Licence (as stated by upstream) | What this repo takes from it | Where |
|---|---|---|---|
| verialabs/ctf-agent | MIT, Copyright (c) 2026 Veria Labs, Inc. | Output cap value `24_000` chars; cooldown schedule `(0, 30, 120, 300, 600)` and its indexing idiom | `ctfsolve/output.py:11`, `ctfsolve/verify.py:21,62` |
| ljagiello/ctf-skills (source of skills under `~/.agents/skills`) | MIT (per skill frontmatter; no copyright line in the files) | Category skill text, loaded at runtime from `skills_root` and sent to the model | `ctfsolve/triage.py`, `lab/config.*.json` |

Design inputs cited in `docs/` but **not copied** (no code shape in common): pentest-copilot (MIT, BugBase Pte Ltd), ctfdex (no licence), AUTOCTF (no top-level licence), CTFd-Python, auto-ctfd (MIT), ctf-dl (MIT).

Skills `ctf-stego` and `ctf-network` have no licence or source metadata. Their origin is unknown.

## Actions still open

1. Choose and add a LICENSE.
2. Add a source comment at `ctfsolve/verify.py:21` crediting ctf-agent for the cooldown schedule (and at `ctfsolve/output.py:11` for the cap).
3. Establish the origin of `ctf-stego` and `ctf-network`.
