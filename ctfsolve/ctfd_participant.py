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

NAME = "ctfsolve-validator"   # default account; bench.py passes its own name (ctfsolve-benchmark)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def _nonce(html: str) -> str:
    m = re.search(r'name="nonce"\s+value="([^"]+)"', html) or re.search(r"csrfNonce['\"]?\s*[:=]\s*['\"]([0-9a-f]+)['\"]", html)
    if not m:
        raise AdapterError("could not find a CSRF nonce on the CTFd page")
    return m.group(1)


def participant_token(base: str, admin_token: str, store: Path, name: str = NAME,
                      email: str | None = None) -> str:
    """Return an API token for a player account, creating the account on first use.

    The admin token is used only to create the account; it is never written to `store`.
    """
    if store.exists():
        token = _stored_token(store)
        if token and _token_valid(base, token):
            return token
        store.unlink()      # dead after a DB restore, or unreadable: recreate below
    password = secrets.token_urlsafe(24)
    try:
        _admin_create(base, admin_token, name, email or f"{name}@example.com", password)
    except NameTaken:       # an earlier run created the account but lost its password
        _admin_reset_password(base, admin_token, name, password)
    token = _login_and_issue(base, name, password)
    if not store.parent.exists():
        os.makedirs(store.parent, mode=0o700)
    fd = os.open(store, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"name": name, "token": token}, f)
    return token


class NameTaken(AdapterError):
    """The account name is already registered on the platform."""


def _stored_token(store: Path) -> str | None:
    try:
        return json.loads(store.read_text())["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _token_valid(base: str, token: str) -> bool:
    req = urllib.request.Request(base + "/api/v1/users/me",
                                 headers={"Authorization": f"Token {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return bool(json.loads(r.read()).get("data"))
    except Exception:       # a 401 or any other failure: the stored token cannot be used
        return False


def _admin_json(base: str, admin_token: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Authorization": f"Token {admin_token}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise AdapterError(f"{method} {path} failed: HTTP {e.code}") from e


def _admin_reset_password(base: str, admin_token: str, name: str, password: str) -> None:
    found = _admin_json(base, admin_token, "GET", f"/api/v1/users?view=admin&field=name&q={urllib.parse.quote(name)}")
    ids = [u["id"] for u in found.get("data", []) if u.get("name") == name]
    if not ids:
        raise AdapterError(f"account {name} is registered but could not be found to reset its password")
    _admin_json(base, admin_token, "PATCH", f"/api/v1/users/{ids[0]}", {"password": password})


NAME_TAKEN_TEXT = "User name has already been taken"


def _name_taken(text: str) -> bool:
    """True only for CTFd's name-taken error: an errors object keyed by name, or that exact message."""
    try:
        body = json.loads(text)
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    errors = body.get("errors")
    return (isinstance(errors, dict) and "name" in errors) or body.get("message") == NAME_TAKEN_TEXT


def _admin_create(base: str, admin_token: str, name: str, email: str, password: str) -> None:
    body = json.dumps({"name": name, "email": email, "password": password, "type": "user",
                       "verified": True, "hidden": False}).encode()
    req = urllib.request.Request(base + "/api/v1/users", data=body, method="POST",
                                 headers={"Authorization": f"Token {admin_token}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        if not _name_taken(text):
            raise AdapterError(f"account {name} creation failed: HTTP {e.code}") from e
    if _name_taken(text):
        raise NameTaken(f"account {name} is already registered")
    if not json.loads(text).get("success"):
        raise AdapterError(f"account {name} creation was refused")


def _login_and_issue(base: str, name: str, password: str) -> str:
    op = _opener()
    nonce = _nonce(op.open(base + "/login", timeout=30).read().decode())
    data = urllib.parse.urlencode({"name": name, "password": password, "nonce": nonce}).encode()
    resp = op.open(urllib.request.Request(base + "/login", data=data, method="POST"), timeout=30)
    if "/login" in resp.geturl():
        raise AdapterError(f"login failed for account {name}")
    csrf = _nonce(op.open(base + "/challenges", timeout=30).read().decode())
    body = json.dumps({"description": "ctfsolve validation"}).encode()
    req = urllib.request.Request(base + "/api/v1/tokens", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "CSRF-Token": csrf})
    with op.open(req, timeout=30) as r:
        value = json.loads(r.read()).get("data", {}).get("value")
    if not value:
        raise AdapterError("token issue returned no value")
    return value
