"""Live check against the local CTFd: every published challenge is visible, attachments are byte-identical, flags
validate, and nothing is duplicated.

Runs as a normal player account (ctfsolve/ctfd_participant.py), not the admin. Skipped unless CTFD_TOKEN is set,
the platform answers on 127.0.0.1:8000, and an import manifest exists.
"""

import hashlib
import json
import os
import unittest
import urllib.request
from collections import Counter
from pathlib import Path

from ctfsolve.ctfd_admin import CTFdAdmin
from ctfsolve.ctfd_participant import participant_token

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime" / "ctf"
BASE = "http://127.0.0.1:8000"


def _reachable() -> bool:
    try:
        with urllib.request.urlopen(BASE + "/", timeout=3):
            return True
    except Exception:
        return False


def _published() -> list[dict]:
    if not (RUNTIME / "manifest.json").exists():
        return []
    m = json.loads((RUNTIME / "manifest.json").read_text())
    return [r for r in m["records"] if r["status"] == "importable" and r.get("ctfd_id")]


@unittest.skipUnless(os.environ.get("CTFD_TOKEN") and _reachable() and _published(),
                     "needs CTFD_TOKEN, a reachable local CTFd, and an import manifest with published challenges")
class PublishedPlatformTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.token = participant_token(BASE, os.environ["CTFD_TOKEN"], RUNTIME / "participant.json")
        cls.player = CTFdAdmin(BASE, cls.token)
        cls.flags = json.loads((RUNTIME / "evaluator" / "flags.json").read_text())
        cls.records = _published()

    def detail(self, cid: int) -> dict:
        return self.player._call("GET", f"/api/v1/challenges/{cid}")["data"]

    def test_every_published_challenge_is_visible(self):
        for r in self.records:
            with self.subTest(challenge=r["id"]):
                d = self.detail(r["ctfd_id"])
                self.assertEqual(d["state"], "visible")
                self.assertEqual(d["category"], r["category"])

    def test_no_duplicate_names_on_the_platform(self):
        names = Counter(c["name"] for c in self.player.challenges().values())
        self.assertEqual([n for n, c in names.items() if c > 1], [])

    def test_attachments_download_byte_identical(self):
        for r in self.records:
            want = {a["name"]: a["sha256"] for a in r["attachments"] if a["status"] == "public"}
            if not want:
                continue
            got = {}
            for url in self.detail(r["ctfd_id"]).get("files", []):
                name = url.split("?")[0].rsplit("/", 1)[-1]
                req = urllib.request.Request(BASE + url, headers={"Authorization": f"Token {self.token}"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    got[name] = hashlib.sha256(resp.read()).hexdigest()
            with self.subTest(challenge=r["id"]):
                self.assertEqual(got, want)

    def test_every_published_challenge_accepts_its_flag(self):
        # One accepted submission per challenge. Already-solved on a rerun also counts as validated.
        for r in self.records:
            cid, flag = r["ctfd_id"], self.flags[r["id"]]
            with self.subTest(challenge=r["id"]):
                status = self.player.submit(cid, flag)
                self.assertIn(status, ("correct", "already_solved"))
                self.assertTrue(self.detail(cid).get("solved_by_me"))

    def test_a_flag_sequence_on_fixtures(self):  # "a" sorts first: it must see the unsolved state
        # wrong, right, right-again: exercises incorrect, correct and already_solved on the Phase 5 fixtures
        for r in self.records:
            if r["source"] != "fixtures":
                continue
            cid, flag = r["ctfd_id"], self.flags[r["id"]]
            with self.subTest(fixture=r["id"]):
                if not self.detail(cid).get("solved_by_me"):
                    self.assertEqual(self.player.submit(cid, "CTF{definitely_wrong}"), "incorrect")
                    self.assertEqual(self.player.submit(cid, flag), "correct")
                self.assertEqual(self.player.submit(cid, flag), "already_solved")


if __name__ == "__main__":
    unittest.main()
