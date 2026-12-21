"""Integration with the local lab CTFd (real platform) and the Docker sandbox. Model is scripted.

Skipped unless the lab CTFd is reachable and lab/ctfd/.env holds an API token. The token is read
from the file and never printed.
"""

import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib import request

from ctfsolve.adapter import CTFdAdapter
from ctfsolve.config import Config
from ctfsolve.ctfd_participant import participant_token
from ctfsolve.meta import ChallengeMeta
from ctfsolve.models import ScriptedProvider, ToolCall, Turn, Usage
from ctfsolve.platform_ids import read_map
from ctfsolve.runner import run_challenge

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"
BASE = "http://127.0.0.1:8000"
ENV_FILE = LAB / "ctfd" / ".env"
RUNTIME = LAB / "runtime" / "platform_ids.json"
PARTICIPANT_STORE = ROOT / "runtime" / "ctf" / "participant.json"   # validator player account, never the admin
HOSTS = ("127.0.0.1", "localhost")


def lab_token():
    if not ENV_FILE.exists():
        return None
    for line in ENV_FILE.read_text().splitlines():
        if line.startswith("CTFD_TOKEN="):
            return line.split("=", 1)[1]
    return None


def ctfd_ready() -> bool:
    if not lab_token():
        return False
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=2):
            pass
        req = request.Request(BASE + "/api/v1/challenges", headers={
            "Authorization": f"Token {lab_token()}", "Content-Type": "application/json"})
        return json.loads(request.urlopen(req, timeout=5).read()).get("success") is True
    except (OSError, ValueError):
        return False


@unittest.skipUnless(ctfd_ready(), "lab CTFd not reachable or token missing")
class CTFdIntegrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        t = Path(self._tmp.name)
        cfg = t / "config.json"
        cfg.write_text(json.dumps({
            "work_root": "work", "blob_root": "blobs", "db_path": "state.sqlite",
            "sandbox": {"image": "ctfsolve-sandbox:kali-2026.1", "network": "none", "memory": "512m", "cpus": "1",
                        "pids": 128},
            "rungs": [{"name": "r0", "provider": "scripted", "model": "m-scripted"}],
            "limits": {"max_turns": 10},
            "prices": {},
            "lab_allowed_hosts": ["127.0.0.1", "localhost"],
        }))
        self.cfg = Config.load(cfg)
        admin_token = lab_token()
        try:
            player_token = participant_token(BASE, admin_token, PARTICIPANT_STORE)
        except Exception as e:  # the message is printed; the tokens never are
            self.fail(f"could not create or load the validator player store {PARTICIPANT_STORE}: {type(e).__name__}")
        self.assertTrue(PARTICIPANT_STORE.exists(), f"validator player store was not created at {PARTICIPANT_STORE}")
        self.assertNotEqual(player_token, admin_token,
                            "submitting token must be the validator player token, not the lab admin token")
        self.admin_adapter = CTFdAdapter(BASE, admin_token, HOSTS)    # reads the challenge list only
        self.adapter = CTFdAdapter(BASE, player_token, HOSTS)         # every flag submission

    def tearDown(self):
        self._tmp.cleanup()

    def test_platform_lists_the_lab_challenges(self):
        names = {c["name"] for c in self.admin_adapter.list_challenges()}
        for expected in ("Base64 warmup", "ROT13 shift", "Double encoding"):
            self.assertIn(expected, names)

    def test_wrong_flag_is_incorrect_on_real_platform(self):
        meta = ChallengeMeta.load(LAB / "lab-02" / "challenge.json", platform_ids=read_map(RUNTIME))
        self.assertEqual(self.adapter.submit(meta.platform_id, "CTF{definitely_wrong_0}"), "incorrect")

    def test_solve_verified_by_real_platform(self):
        meta = ChallengeMeta.load(LAB / "lab-01" / "challenge.json", platform_ids=read_map(RUNTIME))
        flag = json.loads((LAB / "answers.json").read_text())[meta.id]
        turns = [
            Turn("", (ToolCall("t1", "bash", {"cmd": "base64 -d /challenge/files/data.txt"}),),
                 Usage(input=300, output=20), "m-scripted"),
            Turn("", (ToolCall("t2", "submit_flag", {"flag": flag}),), Usage(input=320, output=15),
                 "m-scripted"),
        ]
        provider = ScriptedProvider(turns)
        report = run_challenge(meta, self.cfg, self.adapter, provider_for=lambda rung: provider)
        # Accept "solved" on a fresh platform, or "already solved" from an earlier run of this suite.
        self.assertEqual(report["status"], "solved")
        self.assertEqual(report["totals"]["tool_calls"], 2)  # bash + submit_flag: every call is recorded


if __name__ == "__main__":
    unittest.main()
