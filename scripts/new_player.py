"""Register a fresh player on a local CTFd through its public sign-up form, for a clean benchmark or test run.

Usage: python3 scripts/new_player.py [name-prefix]   -> writes runtime/play/<name>.token (0600) and prints the path.
No admin token is used. Loopback only.
"""

import os
import secrets
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ctfsolve.ctfd_participant import _login_and_issue, _nonce, _opener  # noqa: E402

BASE = "http://127.0.0.1:8000"


def main() -> int:
    name = f"{sys.argv[1] if len(sys.argv) > 1 else 'play'}-{secrets.token_hex(3)}"
    password = secrets.token_urlsafe(24)
    op = _opener()
    nonce = _nonce(op.open(BASE + "/register", timeout=30).read().decode())
    form = urllib.parse.urlencode({"name": name, "email": f"{name}@example.com", "password": password,
                                   "nonce": nonce, "_submit": "Submit"}).encode()
    resp = op.open(urllib.request.Request(BASE + "/register", data=form, method="POST"), timeout=30)
    if resp.geturl().endswith("/register"):
        print("registration was refused", file=sys.stderr)
        return 1
    token = _login_and_issue(BASE, name, password)
    out = ROOT / "runtime" / "play" / f"{name}.token"
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(token)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
