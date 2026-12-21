"""Collection import: parsing, flags, dedupe, idempotent scan and publish, archive safety. Offline, synthetic trees."""

import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from ctfsolve import archives, collection as C
from ctfsolve import ctf_import as ci


def write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


README = """# {title}

**Category:** {cat}

**Points:** {pts}

## Description

{desc}

## Attachments

{atts}

## Services

- `nc example.invalid 4000`
"""


class FakeAdmin:
    """Same surface as CTFdAdmin, in memory, so publish can be tested without a platform."""

    def __init__(self):
        self.store: dict[int, dict] = {}
        self.flags: dict[int, str] = {}
        self.files: dict[int, list[str]] = {}
        self.sent: list[str] = []          # every description the publish path sent, created or updated
        self.next = 1000
        self.creates = 0
        self.updates = 0

    def challenges(self):
        return {k: {kk: vv for kk, vv in v.items() if kk != "description"} for k, v in self.store.items()}

    def challenge(self, cid):
        return dict(self.store[cid])

    def create(self, *, name, category, description, value, visible):
        self.next += 1
        self.creates += 1
        self.sent.append(description)
        self.store[self.next] = {"id": self.next, "name": name, "category": category, "value": value,
                                 "description": description}
        return self.next

    def update_challenge(self, cid, **fields):
        self.updates += 1
        self.sent.append(fields.get("description", ""))
        self.store[cid].update(fields)

    def add_static_flag(self, cid, flag):
        self.flags[cid] = flag

    def upload(self, cid, path):
        self.files.setdefault(cid, []).append(path.name)

    def delete(self, cid):
        self.store.pop(cid, None)


class ParsingTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name) / "col"
        self.root.mkdir()

    def tearDown(self):
        self._t.cleanup()

    def readme(self, rel: str, **kw) -> Path:
        base = dict(title="Thing", cat="Cryptography", pts=100, desc="Decode it.", atts="- [a.txt](files/a.txt)")
        base.update(kw)
        p = write(self.root / rel / "README.md", README.format(**base))
        write(p.parent / "files" / "a.txt", "payload\n")
        return p

    def test_category_is_normalised_and_original_kept(self):
        rec = C.parse_readme(self.readme("challenges/crypto/x", cat="Cryptography"), self.root, "challenges")
        self.assertEqual((rec.category, rec.category_original, rec.category_mapped), ("crypto", "Cryptography", True))

    def test_unknown_category_falls_back_to_misc_and_is_marked(self):
        rec = C.parse_readme(self.readme("challenges/x/y", cat="Car"), self.root, "challenges")
        self.assertEqual((rec.category, rec.category_mapped), ("misc", False))
        self.assertEqual(rec.category_original, "Car")

    def test_points_description_services_and_attachments_are_parsed(self):
        rec = C.parse_readme(self.readme("challenges/c/z", pts=250, desc="Line one.\nLine two."),
                             self.root, "challenges")
        self.assertEqual(rec.points, 250)
        self.assertEqual(rec.description, "Line one.\nLine two.")
        self.assertEqual(rec.services, ["`nc example.invalid 4000`"])
        self.assertEqual([a["rel"] for a in rec.attachments], ["files/a.txt"])
        self.assertIsNone(rec.difficulty)           # no source states difficulty: never invented

    def test_readme_without_category_is_not_a_challenge(self):
        p = write(self.root / "index" / "README.md", "# Challenge Index\n\n| a | b |\n")
        with self.assertRaises(ValueError):
            C.parse_readme(p, self.root, "challenges")

    def test_origin_line_becomes_event(self):
        p = self.readme("challenges/o/q", desc="x")
        p.write_text(p.read_text() + "\nOriginally from LA CTF 2024 by someone, MIT license.\n")
        self.assertEqual(C.parse_readme(p, self.root, "challenges").event, "LA CTF 2024 by someone, MIT license")


class FlagSourceTest(unittest.TestCase):
    def test_known_flags_from_both_table_shapes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "SOLVED_FLAGS.md"
            p.write_text(
                "| ID | Challenge | Flag | Status |\n|---|---|---|---|\n"
                "| 2 | Hash Mismatch | `HVM{abc}` | correct |\n"
                "| Challenge | Category | Pts | Flag |\n|---|---|---|---|\n"
                "| Welcome | Misc | 10 | `TUCTF{w3lc0m3}` |\n"
                "## Unsolved\n| Name | Lead |\n|---|---|\n| Dadnuvo | none |\n")
            flags = C.load_known_flags(p)
        self.assertEqual(flags, {"hashmismatch": "HVM{abc}", "welcome": "TUCTF{w3lc0m3}"})

    def test_writeup_verified_table_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "README.md"
            p.write_text("## Verified flags (full writeups)\n\n| Challenge | Category | Flag | Source | W |\n"
                         "|---|---|---|---|---|\n| Git Leak | Web | `L3m0n{1}` | live | x |\n\n"
                         "## Other\n\n| Challenge | Category | Status |\n|---|---|---|\n| Ghost | Rev | `L3m0n{2}` |\n")
            self.assertEqual(C.load_writeup_flags(p), {"gitleak": "L3m0n{1}"})


class CollectionTreeTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name) / "col"
        self.out = Path(self._t.name) / "store"
        self.root.mkdir()
        # two structured roots with the same challenge content; the one with a known flag must win
        for src in ("challenges", "no-mac/challenges"):
            write(self.root / src / "crypto" / "same" / "README.md",
                  README.format(title="Same", cat="crypto", pts=100, desc="same", atts="- [data.txt](files/data.txt)"))
            write(self.root / src / "crypto" / "same" / "files" / "data.txt", "identical bytes\n")
        write(self.root / "no-mac" / "SOLVED_FLAGS.md",
              "| ID | Challenge | Flag | Status |\n|---|---|---|---|\n| 1 | Same | `HVM{same}` | correct |\n")
        # attachment that escapes the challenge dir, and a solution file beside a real attachment
        write(self.root / "tu" / "challenges" / "web" / "trap" / "README.md",
              README.format(title="Trap", cat="web", pts=50, desc="x",
                            atts="- [secret](../../../../etc/hostname)\n- [a.txt](files/a.txt)"))
        write(self.root / "tu" / "challenges" / "web" / "trap" / "files" / "a.txt", "ok\n")
        write(self.root / "tu" / "challenges" / "web" / "trap" / "WRITEUP.md", "private solution text\n")
        write(self.root / "tu" / "SOLVED_FLAGS.md",
              "| Challenge | Category | Pts | Flag |\n|---|---|---|---|\n| Trap | Web | 50 | `TUCTF{trap}` |\n")
        write(self.root / "challenges" / "index" / "README.md", "# Challenge Index\n")

    def tearDown(self):
        self._t.cleanup()

    def scan(self):
        return ci.scan(self.root, self.out)

    def test_duplicates_collapse_and_the_flagged_copy_is_canonical(self):
        summary = self.scan()
        m = json.loads((self.out / "manifest.json").read_text())
        same = [r for r in m["records"] if r["title"] == "Same"]
        self.assertEqual(len(same), 2)
        canon = [r for r in same if r["status"] != "duplicate"]
        self.assertEqual([r["source"] for r in canon], ["no-mac/challenges"])
        self.assertEqual(summary["duplicates"], 1)

    def test_flag_values_never_reach_the_manifest(self):
        self.scan()
        text = (self.out / "manifest.json").read_text()
        self.assertNotIn("HVM{same}", text)
        self.assertNotIn("TUCTF{trap}", text)
        flags = json.loads((self.out / "evaluator" / "flags.json").read_text())
        self.assertIn("HVM{same}", flags.values())

    def test_evaluator_key_is_private_to_owner(self):
        self.scan()
        mode = stat.S_IMODE(os.stat(self.out / "evaluator" / "flags.json").st_mode)
        self.assertEqual(mode, 0o600)

    def test_traversal_attachment_is_refused_and_not_copied(self):
        self.scan()
        m = json.loads((self.out / "manifest.json").read_text())
        trap = next(r for r in m["records"] if r["title"] == "Trap")
        self.assertEqual(trap["status"], "incomplete")
        self.assertTrue(any("attachment missing" in r for r in trap["reasons"]))
        self.assertFalse(any("hostname" in p.name for p in (self.out / "public").rglob("*")))

    def test_solutions_are_private_and_not_participant_visible(self):
        self.scan()
        m = json.loads((self.out / "manifest.json").read_text())
        trap = next(r for r in m["records"] if r["title"] == "Trap")
        self.assertIn("WRITEUP.md", trap["solutions"])
        self.assertFalse((self.out / "public" / trap["id"] / "WRITEUP.md").exists())
        self.assertTrue((self.out / "private" / trap["id"] / "WRITEUP.md").exists())

    def test_rescan_is_idempotent_and_keeps_platform_ids(self):
        self.scan()
        first = (self.out / "manifest.json").read_text()
        m = json.loads(first)
        canon = next(r for r in m["records"] if r["status"] == "importable")
        m2 = json.loads(first)
        for r in m2["records"]:
            if r["id"] == canon["id"]:
                r["ctfd_id"] = 77                    # as publish would have recorded
        (self.out / "manifest.json").write_text(json.dumps(m2))
        self.scan()
        again = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(len(again["records"]), len(m2["records"]))
        kept = [r for r in again["records"] if r["id"] == canon["id"] and r["status"] != "duplicate"]
        self.assertEqual(kept[0]["ctfd_id"], 77)

    def test_duplicate_row_does_not_overwrite_canonical_platform_id(self):
        # Regression: a duplicate shares the canonical content id; its empty ctfd_id must not win.
        self.scan()
        m = json.loads((self.out / "manifest.json").read_text())
        canon = next(r for r in m["records"] if r["status"] == "importable" and r["title"] == "Same")
        for r in m["records"]:
            if r["id"] == canon["id"] and r["status"] == "importable":
                r["ctfd_id"] = 555
        (self.out / "manifest.json").write_text(json.dumps(m))
        self.scan()
        again = json.loads((self.out / "manifest.json").read_text())
        kept = next(r for r in again["records"] if r["id"] == canon["id"] and r["status"] == "importable")
        self.assertEqual(kept["ctfd_id"], 555)

    def test_loose_folders_and_index_are_reported_not_dropped(self):
        write(self.root / "ch99" / "notes.txt", "free text\n")
        self.scan()
        m = json.loads((self.out / "manifest.json").read_text())
        paths = {s["path"] for s in m["skipped"]}
        self.assertIn("ch99", paths)
        self.assertIn("challenges/index", paths)     # index README: reported, not treated as a challenge


class PublishTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name) / "col"
        self.out = Path(self._t.name) / "store"
        self.root.mkdir()
        write(self.root / "challenges" / "misc" / "ok" / "README.md",
              README.format(title="Okay", cat="misc", pts=75, desc="fine", atts="- [f.bin](files/f.bin)"))
        write(self.root / "challenges" / "misc" / "ok" / "files" / "f.bin", "\x00\x01 binary")
        write(self.root / "challenges" / "misc" / "bad" / "README.md",
              README.format(title="Noflag", cat="misc", pts=10, desc="nope", atts="- [g.bin](files/g.bin)"))
        write(self.root / "challenges" / "misc" / "bad" / "files" / "g.bin", "x")
        write(self.root / "challenges" / "SOLVED_FLAGS.md",
              "| Challenge | Category | Pts | Flag |\n|---|---|---|---|\n| Okay | Misc | 75 | `CTF{pub_ok}` |\n")
        ci.scan(self.root, self.out)

    def tearDown(self):
        self._t.cleanup()

    def test_importable_created_once_and_incomplete_never(self):
        admin = FakeAdmin()
        first = ci.publish(self.out, admin)
        self.assertEqual(len(first["created"]), 1)
        self.assertEqual(first["not_published"][0]["title"], "Noflag")
        second = ci.publish(self.out, admin)
        self.assertEqual(second["created"], [])
        self.assertEqual(admin.creates, 1)           # the rerun created nothing

    def test_flag_is_sent_to_platform_and_uploads_are_public_copies(self):
        admin = FakeAdmin()
        ci.publish(self.out, admin)
        (cid,) = admin.flags
        self.assertEqual(admin.flags[cid], "CTF{pub_ok}")
        self.assertEqual(admin.files[cid], ["f.bin"])

    def test_failed_flag_leaves_no_ctfd_id_and_retry_creates_one(self):
        class FlagFailsOnce(FakeAdmin):
            failed = False

            def add_static_flag(self, cid, flag):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("flag endpoint down")
                super().add_static_flag(cid, flag)

        admin = FlagFailsOnce()
        first = ci.publish(self.out, admin)
        self.assertEqual(len(first["errors"]), 1)
        manifest = json.loads((self.out / "manifest.json").read_text())
        okay = next(r for r in manifest["records"] if r["title"] == "Okay")
        self.assertIsNone(okay.get("ctfd_id"))
        self.assertEqual(len(admin.store), 0)        # the half-made challenge was deleted
        second = ci.publish(self.out, admin)
        self.assertEqual(len(second["created"]), 1)
        self.assertEqual(len(admin.store), 1)
        (cid,) = admin.store
        self.assertEqual(admin.flags[cid], "CTF{pub_ok}")

    def test_failed_delete_reports_orphan_and_rerun_does_not_duplicate(self):
        class FlagAndDeleteFailOnce(FakeAdmin):
            flag_failed = False
            delete_failed = False

            def add_static_flag(self, cid, flag):
                if not self.flag_failed:
                    self.flag_failed = True
                    raise RuntimeError("flag endpoint down")
                super().add_static_flag(cid, flag)

            def delete(self, cid):
                if not self.delete_failed:
                    self.delete_failed = True
                    raise RuntimeError("delete endpoint down")
                super().delete(cid)

        admin = FlagAndDeleteFailOnce()
        first = ci.publish(self.out, admin)
        (orphan_id,) = admin.store
        self.assertTrue(any(str(orphan_id) in e["error"] for e in first["errors"]))
        second = ci.publish(self.out, admin)
        self.assertEqual(second["created"], [])
        self.assertEqual(admin.creates, 1)           # no second copy of "Okay"
        self.assertIn(f"orphan candidate Okay id {orphan_id}", [e["error"] for e in second["errors"]])

    def test_write_failure_restores_ctfd_id_in_memory_and_deletes_challenge(self):
        admin = FakeAdmin()
        seen = []

        def fail_write(path, obj):
            seen.append(obj)
            raise OSError("disk full")

        with mock.patch.object(ci, "_write_json", side_effect=fail_write):
            result = ci.publish(self.out, admin)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(admin.store, {})            # the half-made challenge was deleted
        okay = next(r for r in seen[0]["records"] if r["title"] == "Okay")
        self.assertNotIn("ctfd_id", okay)            # in-memory record restored before the delete

    def test_public_copy_is_byte_identical_to_source(self):
        m = json.loads((self.out / "manifest.json").read_text())
        rec = next(r for r in m["records"] if r["title"] == "Okay")
        copied = (self.out / "public" / rec["id"] / "files" / "f.bin").read_bytes()
        self.assertEqual(copied, (self.root / "challenges/misc/ok/files/f.bin").read_bytes())


class FlagInDescriptionTest(unittest.TestCase):
    """Descriptions that carry a known flag (own or another record's) are scrubbed before they reach the platform."""
    OWN = "CTF{cruise_own}"
    OTHER = "CTF{other_own}"

    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name) / "col"
        self.out = Path(self._t.name) / "store"
        self.root.mkdir()
        write(self.root / "challenges" / "misc" / "cruise" / "README.md",
              README.format(title="Cruise Night", cat="misc", pts=10, desc=f"Find it. {self.OWN}", atts=""))
        write(self.root / "challenges" / "misc" / "other" / "README.md",
              README.format(title="Other", cat="misc", pts=10, desc=f"Not {self.OWN} and not {self.OTHER}.", atts=""))
        write(self.root / "challenges" / "SOLVED_FLAGS.md",
              "| Challenge | Category | Pts | Flag |\n|---|---|---|---|\n"
              f"| Cruise Night | Misc | 10 | `{self.OWN}` |\n| Other | Misc | 10 | `{self.OTHER}` |\n")

    def tearDown(self):
        self._t.cleanup()

    def manifest(self) -> dict:
        return json.loads((self.out / "manifest.json").read_text())

    def test_own_flag_is_scrubbed_from_manifest(self):
        ci.scan(self.root, self.out)
        self.assertNotIn(self.OWN, (self.out / "manifest.json").read_text())
        self.assertNotIn(self.OTHER, (self.out / "manifest.json").read_text())
        rec = next(r for r in self.manifest()["records"] if r["title"] == "Cruise Night")
        self.assertEqual(rec["description"], "Find it. [flag removed at import]")
        self.assertIn(C.SCRUB_REASON, rec["reasons"])
        self.assertEqual(rec["status"], "importable")    # the scrub note alone does not block publishing

    def test_stale_description_is_updated_once_and_rerun_updates_nothing(self):
        ci.scan(self.root, self.out)
        admin = FakeAdmin()
        ci.publish(self.out, admin)
        cid = next(k for k, v in admin.store.items() if v["name"] == "Cruise Night")
        admin.store[cid]["description"] = "stale text from an earlier import"
        second = ci.publish(self.out, admin)
        self.assertEqual([u["ctfd_id"] for u in second["updated"]], [cid])
        self.assertEqual(second["created"], [])
        self.assertTrue(admin.store[cid]["description"].startswith("Find it. [flag removed at import]"))
        creates, updates = admin.creates, admin.updates
        third = ci.publish(self.out, admin)
        self.assertEqual(third["updated"], [])
        self.assertEqual(third["created"], [])
        self.assertEqual((admin.creates, admin.updates), (creates, updates))

    def test_no_flag_string_is_ever_sent_in_a_description(self):
        ci.scan(self.root, self.out)
        admin = FakeAdmin()
        ci.publish(self.out, admin)
        admin.store[next(iter(admin.store))]["description"] = "stale"
        ci.publish(self.out, admin)
        self.assertTrue(admin.sent)
        for text in admin.sent:
            self.assertNotIn(self.OWN, text)
            self.assertNotIn(self.OTHER, text)


class EventFlagScrubTest(unittest.TestCase):
    FLAG = "CTF{event_leak}"

    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name) / "col"
        self.out = Path(self._t.name) / "store"
        self.root.mkdir()
        p = write(self.root / "challenges" / "misc" / "evt" / "README.md",
                  README.format(title="Evt", cat="misc", pts=10, desc="Plain text.", atts=""))
        p.write_text(p.read_text() + f"\nOriginally from Some CTF {self.FLAG} by someone.\n")
        write(self.root / "challenges" / "SOLVED_FLAGS.md",
              f"| Challenge | Category | Pts | Flag |\n|---|---|---|---|\n| Evt | Misc | 10 | `{self.FLAG}` |\n")
        ci.scan(self.root, self.out)

    def tearDown(self):
        self._t.cleanup()

    def test_known_flag_in_event_line_is_not_published(self):
        admin = FakeAdmin()
        result = ci.publish(self.out, admin)
        self.assertEqual(len(result["created"]), 1)
        self.assertTrue(admin.sent)
        for text in admin.sent:
            self.assertNotIn(self.FLAG, text)
            self.assertIn("Source: Some CTF [flag removed at import]", text.replace(" by someone", ""))
        (cid,) = admin.flags
        self.assertEqual(admin.flags[cid], self.FLAG)     # the flag itself still goes to the flag endpoint


class ArchiveSafetyTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.d = Path(self._t.name)

    def tearDown(self):
        self._t.cleanup()

    def zip_with(self, name: str, members: dict[str, bytes]) -> Path:
        p = self.d / name
        with zipfile.ZipFile(p, "w") as z:
            for n, b in members.items():
                z.writestr(n, b)
        return p

    def test_lists_members_of_zip_and_tar(self):
        z = self.zip_with("a.zip", {"x/one.txt": b"1", "two.txt": b"22"})
        self.assertEqual({m["name"] for m in archives.list_members(z)}, {"x/one.txt", "two.txt"})
        t = self.d / "b.tar.gz"
        with tarfile.open(t, "w:gz") as tf:
            info = tarfile.TarInfo("inner/f.txt")
            info.size = 3
            tf.addfile(info, io.BytesIO(b"abc"))
        self.assertEqual([m["name"] for m in archives.list_members(t)], ["inner/f.txt"])

    def test_traversal_member_refused_before_anything_is_written(self):
        z = self.zip_with("evil.zip", {"../escape.txt": b"no"})
        dest = self.d / "dest"
        with self.assertRaises(archives.ArchiveError):
            archives.extract(z, dest)
        self.assertFalse((self.d / "escape.txt").exists())

    def test_absolute_path_refused(self):
        z = self.zip_with("abs.zip", {"/etc/passwd-copy": b"no"})
        with self.assertRaises(archives.ArchiveError):
            archives.list_members(z)

    def test_tar_symlink_refused(self):
        t = self.d / "link.tar"
        with tarfile.open(t, "w") as tf:
            info = tarfile.TarInfo("l")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/hostname"
            tf.addfile(info)
        with self.assertRaises(archives.ArchiveError):
            archives.list_members(t)

    def test_extracts_safe_zip_into_empty_destination(self):
        z = self.zip_with("ok.zip", {"d/a.txt": b"hello"})
        dest = self.d / "out"
        self.assertEqual(archives.extract(z, dest), ["d/a.txt"])
        self.assertEqual((dest / "d" / "a.txt").read_bytes(), b"hello")
        with self.assertRaises(archives.ArchiveError):
            archives.extract(z, dest)              # destination not empty


_REAL_ROOT = Path(os.path.expanduser("~/ctf"))


class RealCollectionTest(unittest.TestCase):
    ROOT = _REAL_ROOT

    # The collection was reorganised on 2026-12-20 (black/bsides/gdg/iitm). The layout this test checks
    # (challenges/, no-mac/challenges/, tu/challenges/) is absent, so the test skips rather than fail.
    @unittest.skipUnless(any((_REAL_ROOT / r).is_dir() for r in C.STRUCTURED_ROOTS),
                         "~/ctf no longer has the structured layout (challenges/, no-mac/, tu/)")
    def test_real_collection_discovery_is_stable_and_within_root(self):
        recs, skipped, known = C.discover(self.ROOT)
        C.finalize(recs, self.ROOT, known)
        self.assertGreaterEqual(len(recs), 70)
        for r in recs:
            if r.source != "writeups":
                self.assertTrue((self.ROOT / r.dir).resolve().is_relative_to(self.ROOT.resolve()), r.dir)
        self.assertEqual(sum(1 for r in recs if r.dockerfile), 1)


if __name__ == "__main__":
    unittest.main()
