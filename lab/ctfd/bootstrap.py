"""One-time CTFd bootstrap for the local lab: finish /setup, create an API token, store both in .env (mode 600).

Lab-only. Uses a placeholder admin address on a reserved domain. Secrets are never printed.
"""

import http.cookiejar
import json
import os
import re
import secrets
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8000"
HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
ADMIN_EMAIL = "lab-admin@lab.invalid"


def read_env() -> dict:
    out = {}
    for line in ENV.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def write_env(values: dict) -> None:
    ENV.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    os.chmod(ENV, 0o600)


def opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)), jar


def nonce_from(html: str) -> str:
    m = re.search(r'name="nonce"\s+value="([^"]+)"', html) or re.search(r"'csrfNonce':\s*\"([^\"]+)\"", html)
    if not m:
        raise RuntimeError("could not find CSRF nonce on page")
    return m.group(1)


def main() -> None:
    env = read_env()
    op, jar = opener()
    if not env.get("CTFD_ADMIN_PASSWORD"):
        env["CTFD_ADMIN_PASSWORD"] = secrets.token_urlsafe(18)
        write_env(env)

    html = op.open(BASE + "/setup", timeout=20).read().decode()
    if "ctf_name" in html:
        form = {
            "nonce": nonce_from(html), "ctf_name": "Local Lab", "ctf_description": "Authorized local lab",
            "user_mode": "users", "name": "lab-admin", "email": ADMIN_EMAIL,
            "password": env["CTFD_ADMIN_PASSWORD"], "ctf_theme": "core",
        }
        op.open(BASE + "/setup", data=urllib.parse.urlencode(form).encode(), timeout=60).read()
        print("setup completed")
    else:
        print("setup already completed")

    # Log in with the admin account, then mint an API token.
    html = op.open(BASE + "/login", timeout=20).read().decode()
    login = {"nonce": nonce_from(html), "name": "lab-admin", "password": env["CTFD_ADMIN_PASSWORD"]}
    op.open(BASE + "/login", data=urllib.parse.urlencode(login).encode(), timeout=20).read()
    html = op.open(BASE + "/settings", timeout=20).read().decode()
    nonce = nonce_from(html)
    req = urllib.request.Request(
        BASE + "/api/v1/tokens", method="POST",
        data=json.dumps({"description": "ctfsolve-lab", "expiration": "2031-01-01"}).encode(),
        headers={"Content-Type": "application/json", "CSRF-Token": nonce})
    data = json.loads(op.open(req, timeout=20).read())
    token = data["data"]["value"]
    # Verify the token authenticates an API call before saving it. Value is never printed.
    # Must be JSON with success=true. A redirect to /login would otherwise look like HTTP 200 to urllib.
    check = urllib.request.Request(BASE + "/api/v1/users/me", headers={
        "Authorization": f"Token {token}", "Content-Type": "application/json"})
    ok = json.loads(urllib.request.build_opener(urllib.request.HTTPRedirectHandler()).open(check, timeout=20).read())
    if not ok.get("success"):
        raise SystemExit("token check failed")
    print("token check: ok")
    env["CTFD_TOKEN"] = token
    write_env(env)
    print("API token stored in lab/ctfd/.env (not printed)")


if __name__ == "__main__":
    main()
