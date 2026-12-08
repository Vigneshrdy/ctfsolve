"""Instance lifecycle, isolation and cleanup. Uses a tiny local service on the Kali sandbox image (no network pulls).

Skipped when Docker or the sandbox image is unavailable.
"""

import json
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from ctfsolve import instances as I
from tests.test_docker import IMAGE, docker_ok

SERVICE = f"""FROM {IMAGE}
EXPOSE 8000
CMD ["python3", "-m", "http.server", "8000", "--bind", "0.0.0.0"]
"""


class NameValidationTest(unittest.TestCase):
    def test_rejects_ids_that_could_escape_names(self):
        for bad in ("../x", "a b", "x;rm", ""):
            with self.assertRaises(I.InstanceError, msg=bad):
                I.names(bad)

    def test_accepts_collection_ids(self):
        n = I.names("ch-6a5a192b7f")
        self.assertEqual(n["ctr"], "ctfi-ch-6a5a192b7f")
        self.assertEqual(n["net"], "ctfi-ch-6a5a192b7f-net")


class OwnershipGuardTest(unittest.TestCase):
    """No daemon needed: docker is replaced by a fake that answers inspect calls from a table."""
    CID = "t-guard01"

    def setUp(self):
        self.n = I.names(self.CID)
        self.calls: list[tuple] = []
        self.replies: dict[tuple, tuple[int, str]] = {}
        p = mock.patch.object(I, "_docker", side_effect=self.fake)
        p.start()
        self.addCleanup(p.stop)

    def fake(self, *args, check=True, timeout=300):
        self.calls.append(args)
        for key, (rc, out) in self.replies.items():
            if args[:len(key)] == key:
                return subprocess.CompletedProcess(args, rc, out, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def removals(self) -> list[tuple]:
        return [c for c in self.calls if c[0] == "rm" or c[:2] == ("network", "rm")]

    def test_stop_refuses_unlabelled_container(self):
        self.replies[("inspect", "--type", "container", self.n["ctr"])] = (0, "")
        with self.assertRaisesRegex(I.InstanceError, "lacks"):
            I.stop(self.CID)
        self.assertEqual(self.removals(), [])

    def test_stop_removes_labelled_container(self):
        self.replies[("inspect", "--type", "container", self.n["ctr"])] = (0, self.CID)
        I.stop(self.CID)
        self.assertIn(("rm", "-f", self.n["ctr"]), self.calls)

    def test_teardown_refuses_unlabelled_network(self):
        self.replies[("inspect", "--type", "container", self.n["ctr"])] = (1, "")
        self.replies[("inspect", "--type", "network", self.n["net"])] = (0, "")
        with self.assertRaisesRegex(I.InstanceError, "network"):
            I.teardown(self.CID)
        self.assertEqual(self.removals(), [])

    def test_start_refuses_existing_network_without_isolation_options(self):
        self.replies[("inspect", self.n["ctr"])] = (1, "")
        self.replies[("image", "inspect", self.n["image"])] = (0, "")
        net = {"Labels": {I.LABEL: self.CID}, "Options": {}}
        self.replies[("network", "inspect", self.n["net"])] = (0, json.dumps(net))
        with self.assertRaisesRegex(I.InstanceError, "refusing to reuse"):
            I.start(self.CID, None)
        self.assertFalse([c for c in self.calls if c[0] == "run"])

    def test_start_reuses_labelled_isolated_network(self):
        self.replies[("inspect", self.n["ctr"])] = (1, "")
        self.replies[("image", "inspect", self.n["image"])] = (0, "")
        net = {"Labels": {I.LABEL: self.CID},
               "Options": {"com.docker.network.bridge.enable_ip_masquerade": "false",
                           "com.docker.network.bridge.enable_icc": "false"}}
        self.replies[("network", "inspect", self.n["net"])] = (0, json.dumps(net))
        with mock.patch.object(I, "status", return_value={"id": self.CID, "state": "running"}):
            I.start(self.CID, None)
        self.assertFalse([c for c in self.calls if c[:2] == ("network", "create")])
        self.assertTrue([c for c in self.calls if c[0] == "run"])


@unittest.skipUnless(docker_ok(), f"docker daemon or {IMAGE} image not available")
class InstanceLifecycleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cid = "t-" + uuid.uuid4().hex[:10]

    def tearDown(self):
        I.teardown(self.cid)
        self._tmp.cleanup()

    def make_deploy(self, dockerfile: str, extra: dict[str, str] | None = None) -> Path:
        d = self.root / "deploy"
        d.mkdir()
        (d / "Dockerfile").write_text(dockerfile)
        for name, body in (extra or {}).items():
            (d / name).write_text(body)
        return d

    def test_start_health_restart_reset_stop(self):
        deploy = self.make_deploy(SERVICE)
        I.build(self.cid, deploy, None)
        st = I.start(self.cid, 8000)
        self.assertEqual(st["state"], "running")
        self.assertIsNotNone(st["host_port"])
        self.assertTrue(I.health(self.cid)["healthy"])
        st = I.restart(self.cid)
        self.assertEqual(st["state"], "running")
        self.assertTrue(I.health(self.cid)["healthy"])
        st = I.reset(self.cid)
        self.assertEqual(st["state"], "running")
        I.stop(self.cid)
        self.assertEqual(I.status(self.cid)["state"], "absent")

    def test_container_cannot_reach_the_internet(self):
        deploy = self.make_deploy(SERVICE)
        I.build(self.cid, deploy, None)
        I.start(self.cid, None)
        probe = ("import socket\n"
                 "try:\n    socket.create_connection(('1.1.1.1', 443), timeout=3)\n    print('reached')\n"
                 "except OSError:\n    print('blocked')\n")
        r = subprocess.run(["docker", "exec", I.names(self.cid)["ctr"], "python3", "-c", probe],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "blocked", r.stderr[-300:])

    def test_flag_is_injected_into_build_copy_only(self):
        deploy = self.make_deploy('FROM ' + IMAGE + '\nCOPY flag.txt /flag.txt\n')
        I.build(self.cid, deploy, "CTF{test_flag_value}")
        self.assertFalse((deploy / "flag.txt").exists(), "deploy context must not gain a flag file")
        r = subprocess.run(["docker", "run", "--rm", "--entrypoint", "cat", I.names(self.cid)["image"],
                            "/flag.txt"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "CTF{test_flag_value}")

    def test_cleanup_removes_old_instances_and_networks(self):
        deploy = self.make_deploy(SERVICE)
        I.build(self.cid, deploy, None)
        I.start(self.cid, None)
        removed = I.cleanup(max_age_s=0)
        self.assertIn(self.cid, removed)
        self.assertEqual(I.status(self.cid)["state"], "absent")
        net = subprocess.run(["docker", "network", "inspect", I.names(self.cid)["net"]],
                             capture_output=True, timeout=30)
        self.assertNotEqual(net.returncode, 0)


if __name__ == "__main__":
    unittest.main()
