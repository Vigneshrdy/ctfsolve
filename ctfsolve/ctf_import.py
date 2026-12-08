"""Scan a local CTF collection into a runtime store, then publish the importable challenges to CTFd.

Store layout (all under the chosen out dir, git-ignored):
  manifest.json        every record, its status and reasons. No flag values.
  evaluator/flags.json flag per canonical record id. Read only by publish.
  public/<id>/         README-declared attachments, copied byte-for-byte. Participant-visible.
  private/<id>/        solutions, writeups and solve scripts. Never published.
  deploy/<id>/         Dockerfile build context for instances. Never published.

Re-running scan is idempotent: ids are content hashes, and CTFd ids already published are kept.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .collection import Record, discover, finalize, sha256_file
from .ctfd_admin import CTFdAdmin

SCHEMA = 1
HERE = Path(__file__).resolve().parent.parent


def fixture_records(fixtures: Path) -> list[Record]:
    """The Phase 5 offline fixtures, as records. Flags come from the fixtures' own evaluator key."""
    answers_path = fixtures / "evaluator" / "answers.json"
    answers = json.loads(answers_path.read_text()) if answers_path.exists() else {}
    out = []
    for d in sorted((fixtures / "challenges").iterdir()):
        meta = json.loads((d / "challenge.json").read_text())
        rec = Record(source="fixtures", dir=f"challenges/{d.name}", title=meta["name"],
                     category_original=meta["category"], category=meta["category"], category_mapped=True,
                     points=meta.get("points", 100), difficulty=meta.get("difficulty"),
                     description=meta["description"], event="Phase 5 offline fixtures (self-authored)")
        rec.attachments = [{"name": Path(f).name, "rel": f, "sha256": None, "size": None, "status": "pending"}
                           for f in meta["files"]]
        rec.flag = answers.get(d.name)
        rec.flag_source = "fixtures/evaluator" if rec.flag else None
        out.append(rec)
    return out


def scan(collection: Path, out: Path, fixtures: Path | None = None) -> dict:
    recs, skipped, known = discover(collection)
    finalize(recs, collection, known)
    records = list(recs)
    for rec in recs:
        _materialize(rec, collection, out)
    if fixtures is not None:
        fx = fixture_records(fixtures)
        finalize(fx, fixtures, {})            # fixtures have their own tree, so their own root
        for rec in fx:
            _materialize(rec, fixtures, out)
        records += fx
    prior = _load(out / "manifest.json")
    # Duplicates share their canonical record's content id, so only canonical rows may feed the id map.
    ids = {r["id"]: r for r in prior.get("records", []) if r["status"] != "duplicate"}
    rows = []
    for rec in records:
        d = rec.as_manifest()
        d["ctfd_id"] = ids.get(rec.id, {}).get("ctfd_id")
        rows.append(d)
    rows.sort(key=lambda r: (r["status"] == "duplicate", r["id"]))
    summary = _summary(rows, skipped)
    _write_json(out / "manifest.json", {"schema": SCHEMA, "summary": summary, "records": rows,
                                        "skipped": sorted(skipped, key=lambda s: s["path"])})
    flags = {r.id: r.flag for r in records if r.flag and r.duplicate_of is None}
    _write_json(out / "evaluator" / "flags.json", dict(sorted(flags.items())), private=True)
    return summary


def _summary(rows: list[dict], skipped: list[dict]) -> dict:
    canon = [r for r in rows if r["status"] != "duplicate"]
    return {
        "discovered": len(rows) + len(skipped),
        "unique": len(canon),
        "duplicates": sum(1 for r in rows if r["status"] == "duplicate"),
        "importable": sum(1 for r in canon if r["status"] == "importable"),
        "incomplete": sum(1 for r in canon if r["status"] == "incomplete"),
        "deployable": sum(1 for r in canon if r.get("dockerfile")),
        "skipped": len(skipped),
    }


def _materialize(rec: Record, root: Path, out: Path) -> None:
    if rec.duplicate_of:
        return
    _copy_into(rec, root, out)


def _copy_into(rec: Record, root: Path, out: Path) -> None:
    base = root / rec.dir
    for a in rec.attachments:
        if a.get("status") != "public":
            continue
        dst = out / "public" / rec.id / a["rel"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(base / a["rel"], dst)
        if _sha(dst) != a["sha256"]:
            raise RuntimeError(f"copy changed bytes: {rec.dir}/{a['rel']}")
    for rel in rec.solutions:
        src = base / rel
        if src.is_file():
            dst = out / "private" / rec.id / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    if rec.dockerfile:
        dst = out / "deploy" / rec.id
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(root / rec.dockerfile, dst)


def _sha(path: Path) -> str:
    return sha256_file(path)


def _load(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def _write_json(path: Path, obj, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    if private:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def publish(out: Path, admin: CTFdAdmin) -> dict:
    """Create each importable challenge on CTFd once. Already-published ids are left alone."""
    doc = _load(out / "manifest.json")
    flags = _load(out / "evaluator" / "flags.json")
    live = admin.challenges()
    taken = {c["name"] for c in live.values()}
    result = {"created": [], "existing": [], "not_published": [], "errors": []}
    for rec in doc["records"]:
        if rec["status"] == "duplicate":
            continue
        if rec["status"] != "importable":
            result["not_published"].append({"id": rec["id"], "title": rec["title"], "reasons": rec["reasons"]})
            continue
        cid = rec.get("ctfd_id")
        if cid is not None and cid in live:
            result["existing"].append(rec["id"])
            continue
        name = rec["title"]
        if name in taken:
            name = f"{rec['title']} [{rec['source']}]"
        try:
            new_id = admin.create(name=name, category=rec["category"], description=_description(rec),
                                  value=rec["points"] if rec["points"] is not None else 0, visible=True)
            rec["ctfd_id"] = new_id
            _write_json(out / "manifest.json", doc)     # persist before the next call so a crash cannot duplicate
            admin.add_static_flag(new_id, flags[rec["id"]])
            for a in rec["attachments"]:
                if a["status"] == "public":
                    admin.upload(new_id, out / "public" / rec["id"] / a["rel"])
            taken.add(name)
            result["created"].append({"id": rec["id"], "ctfd_id": new_id, "name": name})
        except Exception as e:  # one bad record must not stop the batch
            result["errors"].append({"id": rec["id"], "error": str(e)[:300]})
    return result


def _description(rec: dict) -> str:
    text = rec["description"] or ""
    notes = []
    if rec.get("services"):
        notes.append("Original services (external, not hosted by this lab): " + "; ".join(rec["services"]))
    if rec.get("author"):
        notes.append(f"Author: {rec['author']}")
    if rec.get("event"):
        notes.append(f"Source: {rec['event']}")
    if notes:
        text = (text + "\n\n" if text else "") + "\n".join(notes)
    return text
