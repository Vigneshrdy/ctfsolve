"""The frozen lab43 manifest: 43 challenges, no answer or flag values, drift detected on a copied tree."""

import contextlib
import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benchmarks import freeze

ROOT = Path(__file__).resolve().parent.parent
HEX64 = re.compile(r"[0-9a-f]{64}")


def copy_tree(dst: Path) -> None:
    """Copy only what the manifest hashes, so the real lab and runtime are never touched."""
    (dst / "lab").mkdir()
    for d in sorted((ROOT / "lab").glob("lab-*")):
        shutil.copytree(d, dst / "lab" / d.name)
    for name in ("answers.json", "config.bench.json", "config.bench.nocompact.json"):
        shutil.copy2(ROOT / "lab" / name, dst / "lab" / name)
    for rel in freeze.harness_paths(ROOT):
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst / rel)
    (dst / "benchmarks").mkdir()
    shutil.copy2(ROOT / freeze.MANIFEST, dst / freeze.MANIFEST)


def walk(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield path + (k,), v
            yield from walk(v, path + (k,))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, path + (i,))


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((ROOT / freeze.MANIFEST).read_text())

    def test_exactly_43_unique_challenges(self):
        ids = [c["id"] for c in self.manifest["challenges"]]
        self.assertEqual(len(ids), 43)
        self.assertEqual(len(set(ids)), 43)
        self.assertEqual(self.manifest["answer_count"], 43)

    def test_check_passes_on_current_tree(self):
        self.assertEqual(freeze.check(ROOT), [])

    def test_no_answer_or_flag_values_in_manifest(self):
        for path, value in walk(self.manifest):
            key = str(path[-1]).lower()
            if "flag" in key or "answer" in key:
                if isinstance(value, int):  # answer_count is a count of entries, not a value
                    continue
                self.assertIsInstance(value, str, path)
                self.assertRegex(value, HEX64, f"{path} must hold a digest only")

    def test_check_detects_mutated_challenge_file_in_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(Path(tmp))
            self.assertEqual(freeze.check(Path(tmp)), [])
            target = Path(tmp) / "lab" / "lab-01" / "files" / "data.txt"
            target.write_bytes(target.read_bytes() + b"tamper\n")
            problems = freeze.check(Path(tmp))
            self.assertIn("challenges: lab-01 differs", problems)

    def test_changed_harness_file_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(Path(tmp))
            target = Path(tmp) / "ctfsolve" / "solver.py"
            target.write_bytes(target.read_bytes() + b"\n# tamper\n")
            self.assertIn("harness differs", freeze.check(Path(tmp)))

    def test_changed_ctfsolve_module_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(Path(tmp))
            self.assertEqual(freeze.check(Path(tmp)), [])
            target = Path(tmp) / "ctfsolve" / "audit.py"
            target.write_bytes(target.read_bytes() + b"\n# tamper\n")
            self.assertIn("harness differs", freeze.check(Path(tmp)))

    def test_main_check_exits_nonzero_on_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(Path(tmp))
            with mock.patch.object(freeze, "ROOT", Path(tmp)), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(freeze.main(["--check"]), 0)
                (Path(tmp) / "lab" / "answers.json").write_bytes(b"{}")
                self.assertEqual(freeze.main(["--check"]), 1)


if __name__ == "__main__":
    unittest.main()
