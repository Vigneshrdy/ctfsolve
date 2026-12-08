"""Smoke tests: the pinned sandbox image ships the tools challenges depend on.

Skipped when the Docker daemon or the sandbox image is missing (build it from sandbox/).
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from ctfsolve.sandbox import DockerSandbox
from tests.test_docker import IMAGE, docker_ok

# Each probe must exit 0 inside the sandbox. These are the tools that were missing from ubuntu:24.04.
PROBES = {
    "python3": "python3 -c 'print(1+1)' | grep -qx 2",
    "xxd": "printf hi | xxd -p | grep -qx 6869",
    "openssl": "openssl version | grep -q OpenSSL",
    "file": "printf '\\x7fELF' > b && file -b b | grep -q ELF",
    "strings": "printf 'abc\\0defgh' | strings | grep -qx defgh",
    "hexdump": "printf A | hexdump -C | grep -q 41",
    "unzip": "unzip -v | grep -q UnZip",
}


@unittest.skipUnless(docker_ok(), f"docker daemon or {IMAGE} image not available")
class SandboxDependencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.ws = Path(cls._tmp.name) / "ws"
        cls.ws.mkdir()
        cls.sb = DockerSandbox(cls.ws, image=IMAGE, network="none")
        cls.sb.start()

    @classmethod
    def tearDownClass(cls):
        cls.sb.stop()
        cls._tmp.cleanup()

    def test_each_tool_works(self):
        for name, probe in PROBES.items():
            with self.subTest(tool=name):
                r = self.sb.exec(probe, timeout_s=30)
                self.assertEqual(r.exit_code, 0, f"{name} probe failed: {r.stdout[:200]!r}")

    def test_no_command_not_found(self):
        r = self.sb.exec("command -v python3 xxd openssl file strings hexdump unzip >/dev/null", timeout_s=30)
        self.assertNotEqual(r.exit_code, 127)
        self.assertEqual(r.exit_code, 0)


if __name__ == "__main__":
    unittest.main()
