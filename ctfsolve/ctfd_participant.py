"""A non-admin validation account on the local CTFd, so solve tracking is checked the way a player sees it.

Created once with the admin token, logged in through the normal login form, and issued an API token. The password
and token are kept in a git-ignored runtime file with owner-only permissions. Nothing is printed.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

from .adapter import AdapterError

NAME = "ctfsolve-validator"
EMAIL = "ctfsolve-validator@example.com"   # generic placeholder; no mail is sent


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def _nonce(html: str) -> str:
    m = re.search(r'name="nonce"\s+value="([^"]+)"', html) or re.search(r"csrfNonce['\"]?\s*[:=]\s*['\"]([0-9a-f]+)['\"]", html)
    if not m:
        raise AdapterError("could not find a CSRF nonce on the CTFd page")
    return m.group(1)


def participant_token(base: str, admin_token: str, store: Path) -> str:
    """Return an API token for the validation account, creating the account on first use."""
    if store.exists():
        return json.loads(store.read_text())["token"]
    password = secrets.token_urlsafe(24)
    _admin_create(base, admin_token, password)
    token = _login_and_issue(base, password)
    store.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(store, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"name": NAME, "token": token}, f)
    return token


def _admin_create(base: str, admin_token: str, password: str) -> None:
    body = json.dumps({"name": NAME, "email": EMAIL, "password": password, "type": "user",
                       "verified": True, "hidden": False}).encode()
    req = urllib.request.Request(base + "/api/v1/users", data=body, method="POST",
                                 headers={"Authorization": f"Token {admin_token}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if not json.loads(r.read()).get("success"):
                raise AdapterError("validator account creation was refused")
    except urllib.error.HTTPError as e:
        raise AdapterError(f"validator account creation failed: HTTP {e.code}") from e


def _login_and_issue(base: str, password: str) -> str:
    op = _opener()
    nonce = _nonce(op.open(base + "/login", timeout=30).read().decode())
    data = urllib.parse.urlencode({"name": NAME, "password": password, "nonce": nonce}).encode()
    resp = op.open(urllib.request.Request(base + "/login", data=data, method="POST"), timeout=30)
    if "/login" in resp.geturl():
        raise AdapterError("validator login failed")
    csrf = _nonce(op.open(base + "/challenges", timeout=30).read().decode())
    body = json.dumps({"description": "ctfsolve validation"}).encode()
    req = urllib.request.Request(base + "/api/v1/tokens", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "CSRF-Token": csrf})
    with op.open(req, timeout=30) as r:
        value = json.loads(r.read()).get("data", {}).get("value")
    if not value:
        raise AdapterError("token issue returned no value")
    return value
