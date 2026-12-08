"""Offline fixtures: deterministic, answer-free challenge files, and reference solvers that recover the answers.

No network, no Docker, no CTFd. The answer key lives only in fixtures/evaluator/ (git-ignored).
"""

import filecmp
import json
import tempfile
import unittest
from pathlib import Path

from fixtures import build, solve_ref

ROOT = Path(__file__).resolve().parent.parent
COMMITTED = ROOT / "fixtures" / "challenges"
ANSWERS = ROOT / "fixtures" / "evaluator" / "answers.json"


def tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


class FixtureBuildTest(unittest.TestCase):
    def test_rebuild_is_byte_identical_to_committed_challenges(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "challenges"
            build.build(out, Path(d) / "answers.json")
            self.assertEqual(tree(out), tree(COMMITTED))
            for rel in tree(out):
                self.assertTrue(filecmp.cmp(out / rel, COMMITTED / rel, shallow=False), rel)

    def test_challenge_files_contain_no_flag_or_answer(self):
        for p in COMMITTED.rglob("*"):
            if p.is_file():
                text = p.read_text()
                self.assertNotIn("CTF{syn_", text, p)

    def test_every_fixture_has_a_valid_definition(self):
        for d in sorted(COMMITTED.iterdir()):
            meta = json.loads((d / "challenge.json").read_text())
            self.assertIn(meta["category"], ("crypto", "reverse"))
            for rel in meta["files"]:
                self.assertTrue((d / rel).is_file(), rel)


@unittest.skipUnless(ANSWERS.exists(), "run fixtures/build.py to create the evaluator answer key")
class ReferenceSolverTest(unittest.TestCase):
    """Each fixture is solvable with its stated technique, using only the challenge files."""

    @classmethod
    def setUpClass(cls):
        cls.answers = json.loads(ANSWERS.read_text())

    def test_repeating_xor_recovers_flag(self):
        self.assertEqual(solve_ref.solve_xor_repeat(COMMITTED / "fx-crypto-01"), self.answers["fx-crypto-01"])

    def test_small_exponent_cube_root_recovers_flag(self):
        self.assertEqual(solve_ref.solve_small_e(COMMITTED / "fx-crypto-02"), self.answers["fx-crypto-02"])

    def test_key_checker_inversion_recovers_flag(self):
        self.assertEqual(solve_ref.solve_keycheck(COMMITTED / "fx-rev-01"), self.answers["fx-rev-01"])

    def test_vm_disassembly_recovers_flag(self):
        self.assertEqual(solve_ref.solve_vm(COMMITTED / "fx-rev-02"), self.answers["fx-rev-02"])

    def test_the_shipped_checker_accepts_the_answer(self):
        import subprocess, sys
        for fid in ("fx-rev-01", "fx-rev-02"):
            r = subprocess.run([sys.executable, "-I", str(COMMITTED / fid / "files" /
                                                           ("check.py" if fid == "fx-rev-01" else "vm.py")),
                                self.answers[fid]], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.stdout.strip(), "correct", fid)


if __name__ == "__main__":
    unittest.main()
