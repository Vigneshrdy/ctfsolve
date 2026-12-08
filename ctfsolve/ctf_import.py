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

from .collection import SCRUB_TEXT, Record, discover, finalize, sha256_file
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
    """Create each importable challenge on CTFd once. Already-published ids are kept; only a stale description is PATCHed."""
    doc = _load(out / "manifest.json")
    flags = _load(out / "evaluator" / "flags.json")
    live = admin.challenges()
    taken = {c["name"] for c in live.values()}
    by_name = {c["name"]: cid for cid, c in live.items()}
    owned = {r["ctfd_id"] for r in doc["records"] if r.get("ctfd_id") is not None}
    result = {"created": [], "existing": [], "updated": [], "not_published": [], "errors": []}
    for rec in doc["records"]:
        if rec["status"] == "duplicate":
            continue
        if rec["status"] != "importable":
            result["not_published"].append({"id": rec["id"], "title": rec["title"], "reasons": rec["reasons"]})
            continue
        cid = rec.get("ctfd_id")
        if cid is not None and cid in live:
            result["existing"].append(rec["id"])
            try:
                want = _description(rec, flags)
                if admin.challenge(cid).get("description") != want:
                    admin.update_challenge(cid, description=want)
                    result["updated"].append({"id": rec["id"], "ctfd_id": cid})
            except Exception as e:  # one bad record must not stop the batch
                result["errors"].append({"id": rec["id"], "error": str(e)[:300]})
            continue
        suffixed = f"{rec['title']} [{rec['source']}]"
        orphans = [(n, by_name[n]) for n in (rec["title"], suffixed) if n in by_name and by_name[n] not in owned]
        if orphans:                                     # a half-made challenge from an earlier run: a human decides
            n, oid = orphans[0]
            result["errors"].append({"id": rec["id"], "error": f"orphan candidate {n} id {oid}"})
            continue
        name = rec["title"]
        if name in taken:
            name = suffixed
        new_id = None
        prev = rec.get("ctfd_id")
        try:
            new_id = admin.create(name=name, category=rec["category"], description=_description(rec, flags),
                                  value=rec["points"] if rec["points"] is not None else 0, visible=True)
            admin.add_static_flag(new_id, flags[rec["id"]])
            for a in rec["attachments"]:
                if a["status"] == "public":
                    admin.upload(new_id, out / "public" / rec["id"] / a["rel"])
            rec["ctfd_id"] = new_id                     # persisted only once the record is complete
            _write_json(out / "manifest.json", doc)
            taken.add(name)
            owned.add(new_id)
            result["created"].append({"id": rec["id"], "ctfd_id": new_id, "name": name})
        except Exception as e:  # one bad record must not stop the batch
            if new_id is not None:                      # half-made challenge: remove it so the next run recreates it
                if prev is None:
                    rec.pop("ctfd_id", None)            # the id was never persisted; do not leave it in memory
                else:
                    rec["ctfd_id"] = prev
                try:
                    admin.delete(new_id)
                except Exception as de:
                    result["errors"].append({"id": rec["id"],
                                             "error": f"could not delete half-made challenge id {new_id}: {str(de)[:200]}"})
            result["errors"].append({"id": rec["id"], "error": str(e)[:300]})
    return result


def _description(rec: dict, flags: dict) -> str:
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
    for flag in sorted(set(flags.values()), key=len, reverse=True):  # longest first, so no flag is cut inside another
        if flag:
            text = text.replace(flag, SCRUB_TEXT)
    return text
