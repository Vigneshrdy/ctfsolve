"""Loose-folder inventory: booleans only, no flag text, binaries and escaping symlinks skipped, originals untouched. Synthetic trees."""

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from ctfsolve import loose_inventory as LI

FLAG_BODY = "synthetic_value_9x"


def _snapshot(root: Path) -> list:
    """Sorted (relpath, kind, size, sha256) for every entry; symlinks are recorded, not followed."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                out.append((rel, "link", os.readlink(p), None))
            elif os.path.isdir(p):
                out.append((rel, "dir", None, None))
            else:
                data = Path(p).read_bytes()
                out.append((rel, "file", len(data), hashlib.sha256(data).hexdigest()))
    return sorted(out)


class LooseInventoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "collection"
        self.outside = base / "outside"
        self.out = base / "out"
        self.root.mkdir()
        self.outside.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _file(self, rel: str, content: bytes | str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            content = content.encode()
        p.write_bytes(content)
        return p

    def _inventory(self, *rels: str) -> dict:
        skipped = [{"path": r, "reason": "test"} for r in rels]
        return LI.build(self.root, skipped)

    def _by_path(self, data: dict, rel: str) -> dict:
        return next(f for f in data["folders"] if f["path"] == rel)

    def test_description_and_flag_are_booleans_and_flag_text_never_written(self):
        self._file("web-login-demo/README.md",
                   "# Login\n\nFind the hidden marker in the session cookie and submit it. Good luck.\n")
        self._file("web-login-demo/solve.txt", f"result: CTFX{{{FLAG_BODY}}}\n")
        data = self._inventory("web-login-demo")
        rec = self._by_path(data, "web-login-demo")
        self.assertTrue(rec["description_like"])
        self.assertTrue(rec["flag_shaped"])
        self.assertEqual(rec["text_files"], 2)
        self.assertEqual(rec["recoverable"], "full")
        self.assertEqual(rec["title"]["basis"], "inferred from directory name")
        self.assertEqual(rec["category"], {"value": "web", "basis": "inferred"})

        LI.write(self.out, data)
        raw = (self.out / "loose_inventory.json").read_text()
        self.assertNotIn(FLAG_BODY, raw)
        self.assertNotIn("CTFX{", raw)
        self.assertNotIn("Find the hidden marker", raw)

    def test_binary_file_is_skipped(self):
        blob = b"\x7fELF\x00\x01\x02" + b"CTFX{" + FLAG_BODY.encode() + b"}"
        self._file("pwn-blob/payload.bin", blob)
        rec = self._by_path(self._inventory("pwn-blob"), "pwn-blob")
        self.assertEqual(rec["binary_files"], 1)
        self.assertEqual(rec["text_files"], 0)
        self.assertFalse(rec["flag_shaped"])
        self.assertFalse(rec["description_like"])
        self.assertEqual(rec["files"][0]["size"], len(blob))
        self.assertEqual(rec["files"][0]["sha256"], hashlib.sha256(blob).hexdigest())

    def test_symlink_pointing_outside_is_not_followed(self):
        secret_name = "outside_only.txt"
        (self.outside / secret_name).write_text("Only outside. CTFX{outside_only_1}\n")
        folder = self.root / "rev-loose"
        folder.mkdir()
        os.symlink(self.outside / secret_name, folder / "link.txt")
        os.symlink(self.outside, folder / "linkdir")
        rec = self._by_path(self._inventory("rev-loose"), "rev-loose")
        self.assertFalse(rec["flag_shaped"])
        self.assertEqual(rec["text_files"], 0)
        self.assertEqual(rec["files"], [])
        escapes = {s["name"]: s["escapes"] for s in rec["symlinks"]}
        self.assertEqual(escapes, {"link.txt": True, "linkdir": True})
        raw = json.dumps(LI.build(self.root, [{"path": "rev-loose", "reason": "t"}]))
        self.assertNotIn("outside_only_1", raw)

    def test_original_tree_unchanged_and_output_mode_0600(self):
        self._file("misc-notes/readme.txt", "A plain note. Nothing to see here at all.\n")
        self._file("misc-notes/data.bin", b"\x00\x00\x01")
        os.symlink(self.outside, self.root / "misc-notes" / "out-link")
        before = _snapshot(self.root)
        data = self._inventory("misc-notes", "does-not-exist")
        self.assertEqual(self._by_path(data, "does-not-exist")["recoverable"], "none")
        path = LI.write(self.out, data)
        self.assertEqual(_snapshot(self.root), before)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
