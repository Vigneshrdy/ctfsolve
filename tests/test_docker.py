"""Real-Docker tests: sandbox isolation and an end-to-end solve on a lab challenge.

Skipped automatically when the Docker daemon is unavailable. Uses ScriptedProvider, so no model is called.
"""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from ctfsolve.adapter import FakeAdapter
from ctfsolve.config import Config
from ctfsolve.meta import ChallengeMeta
from ctfsolve.models import ScriptedProvider, ToolCall, Turn, Usage
from ctfsolve.runner import run_challenge
from ctfsolve.sandbox import DockerSandbox

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"
IMAGE = "ctfsolve-sandbox:kali-2026.1"
# Fixed platform ids for hermetic tests. The real map lives in git-ignored lab/runtime/.
PLATFORM = {"lab-01": "1", "lab-02": "2", "lab-03": "3"}


def docker_ok() -> bool:
    try:
        r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=20)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@unittest.skipUnless(docker_ok(), f"docker daemon or {IMAGE} image not available")
class SandboxIsolationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def sb(self, **kw):
        return DockerSandbox(self.ws, image=IMAGE, **kw)

    def test_exit_code_and_output_preserved(self):
        with self.sb() as s:
            r = s.exec("echo hi; exit 3")
        self.assertEqual(r.exit_code, 3)
        self.assertEqual(r.stdout.strip(), b"hi")

    def test_timeout_kills_command(self):
        with self.sb() as s:
            r = s.exec("sleep 30", timeout_s=2)
        self.assertTrue(r.timed_out)

    def test_workspace_is_writable_and_visible_on_host(self):
        with self.sb() as s:
            r = s.exec("echo made-in-box > /challenge/out.txt && cat /challenge/out.txt")
        self.assertEqual(r.stdout.strip(), b"made-in-box")
        self.assertEqual((self.ws / "out.txt").read_text().strip(), "made-in-box")

    def test_root_filesystem_is_read_only(self):
        with self.sb() as s:
            r = s.exec("touch /usr/should-fail 2>/dev/null; echo $?")
        self.assertEqual(r.stdout.strip(), b"1")

    def test_no_capabilities_granted(self):
        with self.sb() as s:
            r = s.exec("grep CapEff /proc/self/status")
        self.assertRegex(r.stdout.decode(), r"CapEff:\s+0{16}")

    def test_runs_as_host_uid_not_root_by_default(self):
        import os
        with self.sb() as s:
            r = s.exec("id -u")
        self.assertEqual(r.stdout.strip(), str(os.getuid()).encode())

    def test_network_none_blocks_egress(self):
        with self.sb(network="none") as s:
            r = s.exec("timeout 4 bash -c 'echo > /dev/tcp/1.1.1.1/80'")
        self.assertNotEqual(r.exit_code, 0)

    def test_output_is_capped_inside_container(self):
        with self.sb(max_output=1000) as s:
            r = s.exec("head -c 200000 /dev/zero | tr '\\0' a")
        self.assertTrue(r.truncated)
        self.assertLessEqual(len(r.stdout), 1000)

    def test_forbidden_networks_refused(self):
        for net in ("host", "bridge"):
            with self.assertRaises(ValueError):
                DockerSandbox(self.ws, image=IMAGE, network=net)


@unittest.skipUnless(docker_ok(), f"docker daemon or {IMAGE} image not available")
class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        t = Path(self._tmp.name)
        cfg_path = t / "config.json"
        cfg_path.write_text(json.dumps({
            "work_root": "work", "blob_root": "blobs", "db_path": "state.sqlite",
            "sandbox": {"image": IMAGE, "network": "none", "memory": "512m", "cpus": "1", "pids": 128},
            "rungs": [{"name": "r0", "provider": "scripted", "model": "m-scripted"}],
            "limits": {"max_turns": 10},
            "prices": {},
        }))
        self.cfg = Config.load(cfg_path)
        self.tmp = t

    def tearDown(self):
        self._tmp.cleanup()

    def run_with(self, cid, turns, answers):
        meta = ChallengeMeta.load(LAB / cid / "challenge.json", platform_ids=PLATFORM)
        provider = ScriptedProvider(turns)
        # Answers are keyed by the platform id (CTFd numeric id), as the real platform would see it.
        adapter = FakeAdapter({PLATFORM[k]: v for k, v in answers.items()})
        report = run_challenge(meta, self.cfg, adapter, provider_for=lambda rung: provider)
        return report, adapter, provider

    def test_lab_base64_solved_end_to_end(self):
        flag = "CTF{lab_b64_7c1e}"
        turns = [
            Turn("", (ToolCall("t1", "bash", {"cmd": "base64 -d /challenge/files/data.txt"}),),
                 Usage(input=500, output=40), "m-scripted"),
            Turn("", (ToolCall("t2", "submit_flag", {"flag": flag}),), Usage(input=600, output=30), "m-scripted"),
        ]
        report, adapter, _ = self.run_with("lab-01", turns, {"lab-01": flag})
        self.assertEqual(report["status"], "solved")
        self.assertEqual(report["totals"]["model_calls"], 2)
        self.assertEqual(report["totals"]["tool_calls"], 2)  # bash + submit_flag: every call is recorded
        self.assertEqual(adapter.submissions, [(PLATFORM["lab-01"], flag)])
        flags = (self.tmp / "work" / "lab-01" / "flags.jsonl").read_text()
        self.assertIn(flag, flags)
        candidates = (self.tmp / "work" / "lab-01" / "candidates.jsonl").read_text()
        self.assertIn('"UNVERIFIED"', candidates)

    def test_identical_bash_call_is_deduplicated_in_real_run(self):
        cmd = {"cmd": "tr 'A-Za-z' 'N-ZA-Mn-za-m' < /challenge/files/data.txt"}
        turns = [
            Turn("", (ToolCall("t1", "bash", cmd),), Usage(input=100, output=10), "m-scripted"),
            Turn("", (ToolCall("t2", "bash", cmd),), Usage(input=100, output=10), "m-scripted"),
            Turn("GIVE_UP: test", (), Usage(input=100, output=10), "m-scripted"),
        ]
        report, _, _ = self.run_with("lab-02", turns, {"lab-02": "CTF{lab_rot_3d9b}"})
        self.assertEqual(report["status"], "gave_up")
        self.assertEqual(report["totals"]["tool_calls"], 2)
        self.assertEqual(report["totals"]["repeated_tool_calls"], 1)

    def test_turn_budget_stops_the_run(self):
        turns = [Turn("", (ToolCall("t1", "bash", {"cmd": "echo hi"}),), Usage(input=10, output=5), "m-scripted")] * 3
        meta = ChallengeMeta.load(LAB / "lab-03" / "challenge.json", platform_ids=PLATFORM)
        from dataclasses import replace
        from ctfsolve.budget import Limits
        cfg = replace(self.cfg, limits=Limits(max_turns=1))
        report = run_challenge(meta, cfg, FakeAdapter({meta.platform_id: "CTF{x}"}),
                               provider_for=lambda rung: ScriptedProvider(turns))
        self.assertEqual(report["status"], "budget")
        self.assertEqual(report["budget_stop"], "max_turns")


if __name__ == "__main__":
    unittest.main()
