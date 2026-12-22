"""Triage script run locally against temporary files: the fake box maps /work to a temporary directory."""

import base64
import gzip
import io
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from ctfsolve.play import triage as mod
from ctfsolve.play.bus import Bus
from ctfsolve.play.db import DB
from ctfsolve.play.flags import GENERIC, derive_pattern
from ctfsolve.play.gate import has_evidence
from ctfsolve.play.types import Chal, ExecResult

FLAG = "lactf{hidden_in_here_42}"
PATTERN = derive_pattern("lactf{...}")


class FakeBox:
    services = []

    def __init__(self, work, path):
        self.work, self.path = work, path

    async def exec(self, cmd, timeout=60):
        p = subprocess.run(["/bin/bash", "-c", cmd.replace("/work", str(self.work))], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout, env={"PATH": self.path})
        return ExecResult(p.returncode, p.stdout)


class BrokenBox(FakeBox):
    async def exec(self, cmd, timeout=60):
        raise OSError("container is gone")


class TriageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.dir / "w"
        self.work.mkdir()
        self.bin = self.dir / "bin"            # only the basic tools: optional ones are missing unless a test adds them
        self.bin.mkdir()
        for name in ("python3", "file", "strings", "timeout"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.db = DB(self.dir / "state.sqlite")
        self.addCleanup(self.db.close)
        self.chal = Chal("7/x", "c", description="Flag format lactf{...}, e.g. lactf{this_one_is_shown}")
        self.db.put_chal(self.chal)
        self.events = []

    async def triage(self, box=None, pattern=PATTERN):
        bus = Bus()
        bus.subscribe(self.events.append)
        res = await mod.triage(self.chal, box or FakeBox(self.work, str(self.bin)), self.db,
                               evidence_dir=self.dir / "evidence", pattern=pattern, bus=bus)
        self.assertLessEqual(len(res.brief), 1500)
        return res

    def evidence(self):
        return Path(self.db.runs("7/x")[-1]["evidence"])

    async def test_encoded_flag_becomes_gate_evidence(self):
        (self.work / "a.bin").write_bytes(b"\x00\x01" + base64.b64encode(FLAG.encode()) + b"\x00")
        (self.work / "note.txt").write_text("the password is swordfish\nlactf{fake_flag} lactf{this_one_is_shown}\n")
        res = await self.triage()
        self.assertEqual(res.candidates, [FLAG])
        self.assertTrue(res.brief.startswith("Possible flag: " + FLAG))
        self.assertIn("a.bin: 35 bytes", res.brief)
        self.assertIn("swordfish", res.brief)
        self.assertTrue(has_evidence(self.db.runs("7/x"), FLAG, triaged=True))
        self.assertFalse(has_evidence(self.db.runs("7/x"), FLAG))
        self.assertEqual(self.db.runs("7/x")[0]["stage"], 0)
        self.assertEqual(stat.S_IMODE(self.evidence().stat().st_mode), 0o600)
        self.assertNotIn("hidden_in_here", repr(self.events))
        self.assertIn("MISSING", self.evidence().read_text())

    async def test_nested_archives_are_extracted(self):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("deep/flag.txt", FLAG)
        with tarfile.open(self.work / "outer.tar.gz", "w:gz") as t:
            info = tarfile.TarInfo("inner.zip")
            info.size = len(inner.getvalue())
            t.addfile(info, io.BytesIO(inner.getvalue()))
        (self.work / "single.gz").write_bytes(gzip.compress(b"plain text inside"))
        res = await self.triage()
        self.assertEqual(res.candidates, [FLAG])
        self.assertIn("deep/flag.txt", res.brief)
        self.assertEqual((self.work / "extracted/2/single.out").read_bytes(), b"plain text inside")
        self.assertEqual((await self.triage()).candidates, [FLAG], "a second triage starts clean")

    async def test_hostile_archives_stay_inside(self):
        with tarfile.open(self.work / "evil.tar", "w") as t:
            for name, link in (("link", "/etc"), ("up", "../../..")):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = tarfile.SYMTYPE, link
                t.addfile(info)
            for name in ("../escaped", "/abs_escaped", "link/planted", "ok.txt"):
                info = tarfile.TarInfo(name)
                info.size = 4
                t.addfile(info, io.BytesIO(b"data"))
        outside = self.dir / "outside.txt"
        outside.write_text(FLAG)
        (self.work / "z-link").symlink_to(outside)
        res = await self.triage()
        self.assertEqual(res.candidates, [], "links in /work are not followed")
        written = [p for p in (self.work / "extracted").rglob("*") if not p.is_dir()]
        self.assertEqual(sorted(p.name for p in written), ["ok.txt", "planted"])
        self.assertFalse(any(p.is_symlink() for p in (self.work / "extracted").rglob("*")))
        self.assertFalse((self.dir / "escaped").exists() or Path("/abs_escaped").exists())
        self.assertIn("unsafe member path skipped", res.brief)

    async def test_extraction_limits(self):
        with zipfile.ZipFile(self.work / "bomb.zip", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("big", b"\0" * 300_000)
        with zipfile.ZipFile(self.work / "many.zip", "w") as z:
            for i in range(50):
                z.writestr(f"f{i}", "x")
        with mock.patch.object(mod, "MAX_TOTAL", 100_000), mock.patch.object(mod, "MAX_MEMBERS", 20):
            res = await self.triage()
        files = [p for p in (self.work / "extracted").rglob("*") if p.is_file()]
        self.assertLessEqual(len(files), 20)
        self.assertLessEqual(sum(p.stat().st_size for p in files), 100_000)
        self.assertIn("limit reached", res.brief)

    async def test_optional_tools_are_used_when_present(self):
        stub = self.bin / "steghide"
        stub.write_text(f"#!/bin/bash\n[ \"$5\" = '' ] && printf '%s' '{FLAG}' > \"$7\"\n")
        stub.chmod(0o755)
        (self.work / "pic.jpg").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
        res = await self.triage()
        self.assertEqual(res.candidates, [FLAG])
        self.assertIn("empty password works", res.brief)

    async def test_untrusted_names_and_contents_cannot_forge_records(self):
        (self.work / "a\nFLAG\tx\tlactf{forged_by_name}").write_bytes(b"x")
        (self.work / "b.txt").write_text("hint\tFLAG\tx\n" * 5000)
        (self.work / "json.py").write_text("raise SystemExit('planted module was imported')")
        os.mkfifo(self.work / "pipe")
        res = await self.triage()
        self.assertEqual(res.candidates, [])
        self.assertIn("b.txt", res.brief)

    async def test_generic_pattern_reports_only_telling_prefixes(self):
        (self.work / "s.css").write_text("body{color:red} someCTF{abc_def}")
        self.assertEqual((await self.triage(pattern=GENERIC)).candidates, ["someCTF{abc_def}"])

    async def test_source_code_around_a_prefix_is_not_a_candidate(self):
        (self.work / "solve.py").write_text('body = text.lstrip("lactf{").rstrip("}")\n')
        self.assertEqual((await self.triage()).candidates, [])

    async def test_broken_box_and_missing_python_still_give_a_brief(self):
        self.chal.files = [Path("a/chall.bin")]
        self.chal.missing_files = ["big.iso"]
        with self.assertLogs("ctfsolve.play.triage"):
            res = await self.triage(BrokenBox(self.work, ""))
        self.assertEqual(res.candidates, [])
        self.assertIn("chall.bin", res.brief)
        self.assertIn("big.iso", res.brief)
        (self.bin / "python3").unlink()
        self.assertIn("chall.bin", (await self.triage()).brief)
        self.assertEqual(len(self.db.runs("7/x")), 2)

    async def test_evidence_inside_work_is_refused(self):
        with self.assertRaises(ValueError):
            await mod.triage(self.chal, FakeBox(self.work, ""), self.db, evidence_dir=self.work / "e",
                             pattern=PATTERN, bus=Bus())


if __name__ == "__main__":
    unittest.main()
