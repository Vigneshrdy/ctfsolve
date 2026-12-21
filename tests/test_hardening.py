"""Regression tests: plaintext flag files are owner-only, and run records redact model text.

Offline. Uses a real Store on a temp SQLite file and a stub adapter.
"""

import json
import re
import stat
import tempfile
import unittest
from pathlib import Path

from ctfsolve.audit import redact
from ctfsolve.store import Store
from ctfsolve.tools import ToolBox
from ctfsolve.verify import Verifier


class _Adapter:
    def submit(self, cid, flag):
        return "correct"


class OwnerOnlyFilesTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.d = Path(self._t.name)

    def tearDown(self):
        self._t.cleanup()

    def test_flags_jsonl_is_created_owner_only(self):
        store = Store(self.d / "s.sqlite")
        v = Verifier(store, _Adapter(), re.compile(r"CTF\{[^}]+\}"), self.d / "out")
        v._record_flag("ch-1", "CTF{x}", "0" * 64, "correct")
        path = self.d / "out" / "flags.jsonl"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text().splitlines()[0])["challenge"], "ch-1")

    def test_existing_wider_mode_flags_file_is_tightened(self):
        out = self.d / "out"
        out.mkdir()
        path = out / "flags.jsonl"
        path.write_text("")
        path.chmod(0o644)
        store = Store(self.d / "s.sqlite")
        v = Verifier(store, _Adapter(), re.compile(r"CTF\{[^}]+\}"), out)
        v._record_flag("ch-1", "CTF{x}", "0" * 64, "correct")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_candidates_jsonl_is_created_owner_only(self):
        cand = self.d / "candidates.jsonl"
        tb = ToolBox.__new__(ToolBox)          # only the candidate logger is under test
        tb.candidates_path = cand
        tb.flag_re = re.compile(r"CTF\{[^}]+\}")
        tb._note_candidates(b"output CTF{maybe}", "cat x")
        self.assertEqual(stat.S_IMODE(cand.stat().st_mode), 0o600)


class RedactionTest(unittest.TestCase):
    def test_flag_shaped_model_text_is_masked(self):
        # solver.py stores up to 300 chars of model text as Outcome.detail; run.json must not carry the flag
        detail = "I think the flag is CTF{guessed_value} but not sure"
        self.assertNotIn("CTF{guessed_value}", redact(detail))
        self.assertIn("<flag-shaped>", redact(detail))


if __name__ == "__main__":
    unittest.main()
