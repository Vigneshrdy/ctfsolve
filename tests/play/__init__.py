"""Tests never read or write the operator's own lessons."""

import atexit
import os
import shutil
import tempfile

_dir = tempfile.mkdtemp(prefix="ctfsolve-test-")
atexit.register(shutil.rmtree, _dir, ignore_errors=True)
os.environ["CTFSOLVE_MEMORY"] = os.path.join(_dir, "memory.sqlite")
