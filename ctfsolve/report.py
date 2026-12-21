"""Static, offline HTML report over the existing ctfsolve artifacts.

Reads only: runtime/ctf/manifest.json, data/bench/*, lab/config.bench.json. Never reads
runtime/ctf/evaluator/, lab/answers.json or any .env file. Never runs docker or a model.
Writes one self-contained index.html (inline CSS and a few lines of vanilla JS, no external refs).
"""

from __future__ import annotations

import csv
import html
import json
import os
import re
from collections import Counter
from pathlib import Path
from urllib.parse import quote

AUDIT_TAIL = 20
NOT_RECORDED = "not recorded"
OUTCOME_OLD = "outcome not recorded (older run)"
HIDDEN = "[unredacted content not displayed]"
SECRET_KEY = re.compile(r"(?i)key|token|secret|password")
FLAG_LIKE = re.compile(r"[A-Za-z0-9_]+\{[^{}\s]+\}")
TOKEN_LIKE = re.compile(r"(?i)(token|secret|passw(?:or)?d|api[_-]?key)\s*[=:]\s*(?!<redacted>)\S+")

CONTROLS = [
    ("Start an instance", "python3 -m ctfsolve instance start <challenge-id> [--port N]"),
    ("Stop an instance", "python3 -m ctfsolve instance stop <challenge-id>"),
    ("Reset (fresh container)", "python3 -m ctfsolve instance reset <challenge-id>"),
    ("Health check", "python3 -m ctfsolve instance health <challenge-id>"),
    ("Status", "python3 -m ctfsolve instance status <challenge-id>"),
    ("Build image", "python3 -m ctfsolve instance build <challenge-id>"),
    ("Remove old instances", "python3 -m ctfsolve instance cleanup --max-age 3600"),
    ("Bring the local CTFd up", "scripts/up.sh"),
    ("Bring the local CTFd down", "scripts/down.sh"),
]


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _json(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


STATES = ("published", "unavailable", "draft", "duplicate", "blocked")


def _public_files(rec: dict) -> list[dict]:
    return [a for a in rec.get("attachments") or [] if a.get("status") == "public"]


def _missing(rec: dict, public_dir: Path) -> list[str]:
    return [a.get("name") or "" for a in _public_files(rec)
            if not (public_dir / rec["id"] / (a.get("rel") or "")).is_file()]


def _state(rec: dict, blocked: dict, public_dir: Path) -> str:
    if rec.get("id") in blocked:
        return "blocked"
    if rec.get("status") == "duplicate":
        return "duplicate"
    if rec.get("status") == "importable" and rec.get("ctfd_id") is not None:
        return "unavailable" if _missing(rec, public_dir) else "published"
    return "draft"


def _reasons(rec: dict, state: str, blocked: dict, public_dir: Path) -> list[str]:
    if state == "blocked":
        return [blocked[rec["id"]].get("reason") or "blocked"]
    if state == "unavailable":
        return ["missing public file(s): " + ", ".join(_missing(rec, public_dir))]
    if state == "published":
        return []
    if state == "draft" and not rec.get("reasons"):
        return ["importable but not published to CTFd"] if rec.get("status") == "importable" else []
    return list(rec.get("reasons") or [])


def _browser(records: list[dict], public_prefix: str, public_dir: Path, blocked: dict) -> str:
    rows, counts = [], Counter()
    for rec in records:
        state = _state(rec, blocked, public_dir)
        counts[state] += 1
        cat = rec.get("category") or ""
        desc = rec.get("description") or ""
        text = " ".join([rec.get("title") or "", cat, rec.get("source") or "", desc]).lower()
        if state == "published":
            names = ", ".join(
                f'<a href="{esc(public_prefix)}/{quote(rec["id"])}/{quote(a["rel"])}">{esc(a["name"])}</a>'
                for a in _public_files(rec)) or "none"
        else:
            names = ", ".join(esc(a.get("name")) for a in rec.get("attachments") or []) or "none"
        extra = []
        if state == "duplicate":
            extra.append(f"duplicate of {esc(rec.get('duplicate_of'))}")
        reasons = "".join(f"<li>{esc(r)}</li>" for r in _reasons(rec, state, blocked, public_dir))
        if reasons:
            extra.append(f"<ul>{reasons}</ul>")
        rows.append(
            f'<tr data-cat="{esc(cat)}" data-state="{state}" data-text="{esc(text)}">'
            f"<td>{esc(rec.get('title'))}<br><small>{esc(rec.get('id'))}</small></td>"
            f"<td>{esc(cat)}</td><td>{esc(rec.get('points'))}</td>"
            f'<td><span class="badge s-{state}">{state}</span>{"".join("<br>" + e for e in extra)}</td>'
            f"<td>{esc(rec.get('source'))}</td>"
            f"<td>{names}</td>"
            f"<td><details><summary>show</summary><pre>{esc(desc)}</pre></details></td></tr>")
    cats = sorted({r.get("category") or "" for r in records})
    options = "".join(f'<option value="{esc(c)}">{esc(c) or "(none)"}</option>' for c in cats)
    states = "".join(f'<option value="{s}">{s}</option>' for s in STATES)
    summary = " · ".join(f"{k}: {counts[k]}" for k in STATES)
    return f"""<section id="browser"><h2>1. Challenge browser</h2>
<p>{esc(summary)} (total {len(records)}). Browse and download here; submit flags on CTFd.</p>
<p><input id="q" type="search" placeholder="filter by text"> <select id="cat"><option value="">all categories</option>{options}</select>
<select id="state"><option value="">all states</option>{states}</select></p>
<table id="records"><thead><tr><th>Title</th><th>Category</th><th>Points</th><th>State</th><th>Source</th><th>Attachments</th><th>Description</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></section>"""


def _import(doc: dict) -> str:
    summary = doc.get("summary") or {}
    keys = ["discovered", "unique", "duplicates", "importable", "incomplete", "deployable", "skipped"]
    cells = "".join(f"<tr><td>{k}</td><td>{esc(summary.get(k, NOT_RECORDED))}</td></tr>" for k in keys)
    skipped = "".join(f"<tr><td>{esc(s.get('path'))}</td><td>{esc(s.get('reason'))}</td></tr>"
                      for s in doc.get("skipped") or [])
    return f"""<section id="import"><h2>2. Import status</h2>
<p>Counts from the manifest summary (not recomputed).</p><table>{cells}</table>
<h3>Skipped ({len(doc.get('skipped') or [])})</h3>
<table><thead><tr><th>Path</th><th>Reason</th></tr></thead><tbody>{skipped}</tbody></table></section>"""


def _trials(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _benchmarks(bench: Path) -> str:
    if not bench.is_dir():
        return "<section id=\"bench\"><h2>3. Benchmark results</h2><p>data/bench not present.</p></section>"
    parts = []
    for run in sorted(p for p in bench.iterdir() if p.is_dir()):
        files = sorted(p.name for p in run.iterdir() if p.is_file())
        trial_dirs = sum(1 for p in run.iterdir() if p.is_dir())
        body = f"<p>files: {esc(', '.join(files) or 'none')}; trial dirs: {trial_dirs}</p>"
        trials_path = run / "trials.jsonl"
        if trials_path.exists():
            by_cfg: dict[str, list[dict]] = {}
            for r in _trials(trials_path):
                by_cfg.setdefault(r.get("config", "?"), []).append(r)
            rows = []
            for cfg, rs in sorted(by_cfg.items()):
                solved = sum(1 for r in rs if r.get("status") == "solved")
                errors = sum(1 for r in rs if r.get("status") == "error")
                if any("outcome" in r for r in rs):
                    oc = Counter(r.get("outcome", "not recorded") for r in rs)
                    outcome = ", ".join(f"{k}: {v}" for k, v in sorted(oc.items()))
                else:
                    outcome = OUTCOME_OLD
                rows.append(f"<tr><td>{esc(cfg)}</td><td>{len(rs)}</td><td>{solved}</td>"
                            f"<td>{errors}</td><td>{esc(outcome)}</td></tr>")
            body += ("<table><thead><tr><th>Config</th><th>Trials</th><th>Solved</th><th>Errors</th>"
                     "<th>Outcome</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
        else:
            body += "<p>trials.jsonl not present.</p>"
        parts.append(f"<h3>{esc(run.name)}</h3>{body}")
    return "<section id=\"bench\"><h2>3. Benchmark results</h2>" + "".join(parts) + "</section>"


def _tokens(bench: Path) -> str:
    cols = ["trials", "billed_tokens_total", "cached_read", "cache_write", "output",
            "cli_reported_api_equiv_usd"]
    rows = []
    for run in sorted(p for p in bench.glob("*") if p.is_dir()) if bench.is_dir() else []:
        csv_path = run / "summary.csv"
        if not csv_path.exists():
            continue
        with open(csv_path, newline="") as f:
            for r in csv.DictReader(f):
                cells = "".join(f"<td>{esc(r.get(c) or NOT_RECORDED)}</td>" for c in cols)
                rows.append(f"<tr><td>{esc(run.name)}</td><td>{esc(r.get('config'))}</td>{cells}</tr>")
    head = "".join(f"<th>{c}</th>" for c in ["Run", "Config"] + cols)
    return f"""<section id="tokens"><h2>4. Token and cost report</h2>
<p><b>API-equivalent cost, not subscription consumption.</b> From each run's summary.csv.
Missing fields show "{NOT_RECORDED}".</p>
<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows) or '<tr><td>no summary.csv found</td></tr>'}</tbody></table></section>"""


def _scrub(value) -> tuple[object, bool]:
    """Hide a string that still matches a flag or token pattern after the audit module's redaction."""
    if isinstance(value, str) and (FLAG_LIKE.search(value) or TOKEN_LIKE.search(value)):
        return HIDDEN, True
    return value, False


def _audit(bench: Path) -> str:
    entries, files, hidden = [], 0, 0
    if bench.is_dir():
        for path in sorted(bench.rglob("audit.jsonl")):
            files += 1
            run = path.relative_to(bench).parts[0]
            for line in path.read_text().splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                for key in ("cmd", "detail"):
                    rec[key], flagged = _scrub(rec.get(key))
                    hidden += flagged
                rec["run"] = run
                entries.append(rec)
    entries.sort(key=lambda r: str(r.get("ts", "")))
    tail = entries[-AUDIT_TAIL:]
    rows = "".join(
        f"<tr><td>{esc(r.get('ts'))}</td><td>{esc(r.get('run'))}</td><td>{esc(r.get('cid'))}</td>"
        f"<td>{esc(r.get('event'))}</td><td>{esc(r.get('reason') or r.get('status'))}</td>"
        f"<td>{esc(r.get('exit_code'))}</td><td><code>{esc(r.get('cmd') or r.get('detail') or '')}</code></td></tr>"
        for r in tail)
    return f"""<section id="audit"><h2>5. Execution audit</h2>
<p>{files} audit.jsonl file(s), {len(entries)} entries in total. Showing the last {len(tail)}.
Values already redacted by the audit module. Entries hidden because they still matched a flag or token
pattern: {hidden}.</p>
<table><thead><tr><th>Time (UTC)</th><th>Run</th><th>Challenge</th><th>Event</th><th>Reason/status</th>
<th>Exit</th><th>Command or detail</th></tr></thead><tbody>{rows}</tbody></table></section>"""


def _strip_secrets(obj):
    if isinstance(obj, dict):
        return {k: _strip_secrets(v) for k, v in obj.items() if not SECRET_KEY.search(k)}
    if isinstance(obj, list):
        return [_strip_secrets(v) for v in obj]
    return obj


def _models(cfg_path: Path) -> str:
    if not cfg_path.exists():
        return "<section id=\"models\"><h2>6. Model configuration</h2><p>lab/config.bench.json not present.</p></section>"
    cfg = _strip_secrets(json.loads(cfg_path.read_text()))
    rungs = "".join(
        f"<li>{esc(r.get('name'))}: provider {esc(r.get('provider'))}, model "
        f"{esc(r.get('model') or '(CLI default, not pinned)')}, session {esc(r.get('session'))}</li>"
        for r in cfg.get("rungs") or [])
    return f"""<section id="models"><h2>6. Model configuration</h2>
<p>From lab/config.bench.json. Keys containing key, token, secret or password are removed.</p>
<h3>Configured CLI models</h3><ul>{rungs}</ul>
<pre>{esc(json.dumps(cfg, indent=2))}</pre></section>"""


def _controls(root: Path) -> str:
    rows = []
    for label, cmd in CONTROLS:
        rel = cmd.split()[0]
        note = ""
        if rel.startswith("scripts/") and not (root / rel).exists():
            note = " (not present in this repo)"
        rows.append(f"<tr><td>{esc(label)}</td><td><code>{esc(cmd)}</code>{esc(note)}</td></tr>")
    return f"""<section id="controls"><h2>7. Local controls</h2>
<p>Run these yourself. This report does not run docker or change any state.</p>
<table><tbody>{''.join(rows)}</tbody></table></section>"""


CSS = """body{font-family:system-ui,sans-serif;margin:24px;color:#111;max-width:1200px}
table{border-collapse:collapse;width:100%;margin:8px 0}th,td{border:1px solid #ccc;padding:4px 6px;text-align:left;vertical-align:top;font-size:13px}
th{background:#f2f2f2}pre{white-space:pre-wrap;word-break:break-word;background:#f7f7f7;padding:6px}
section{margin-bottom:32px}.badge{border:1px solid currentColor;border-radius:4px;padding:0 4px;font-weight:bold}
.s-published{color:#0a6b2d}.s-draft{color:#8a5a00}.s-duplicate{color:#555}.s-blocked{color:#a10000}.s-unavailable{color:#b35900}"""

JS = """(function(){var q=document.getElementById('q'),c=document.getElementById('cat'),s=document.getElementById('state');
var rows=document.querySelectorAll('#records tbody tr');
function f(){var t=q.value.toLowerCase(),k=c.value,st=s.value;
rows.forEach(function(r){r.hidden=!((!k||r.dataset.cat===k)&&(!st||r.dataset.state===st)&&(!t||r.dataset.text.indexOf(t)>=0));});}
q.addEventListener('input',f);c.addEventListener('change',f);s.addEventListener('change',f);})();"""


def build(out_dir: Path, root: Path = Path(".")) -> Path:
    root = Path(root).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ctf = root / "runtime" / "ctf"
    bench = root / "data" / "bench"
    doc = _json(ctf / "manifest.json", {})
    public_dir = ctf / "public"
    public_prefix = os.path.relpath(public_dir, out_dir).replace(os.sep, "/")
    raw_states = _json(root / "config" / "challenge_states.json", {})
    blocked = {k: v for k, v in raw_states.items() if isinstance(v, dict) and v.get("state") == "blocked"}
    body = "".join([
        "<h1>CTF lab report</h1>",
        f"<p>Generated from local artifacts. Offline; no external resources.</p>",
        _browser(doc.get("records") or [], public_prefix, public_dir, blocked) if doc else
        "<section id=\"browser\"><h2>1. Challenge browser</h2><p>manifest.json not found.</p></section>",
        _import(doc),
        _benchmarks(bench),
        _tokens(bench),
        _audit(bench),
        _models(root / "lab" / "config.bench.json"),
        _controls(root),
    ])
    page = (f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>CTF lab report</title><style>{CSS}</style></head><body>{body}"
            f"<script>{JS}</script></body></html>\n")
    path = out_dir / "index.html"
    path.write_text(page)
    return path
