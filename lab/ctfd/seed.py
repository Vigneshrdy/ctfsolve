"""Seed lab challenges into the local CTFd (flags + attachments). Idempotent: skips names that already exist."""

import json
import uuid
from pathlib import Path
from urllib import request

BASE = "http://127.0.0.1:8000"
HERE = Path(__file__).resolve().parent
LAB = HERE.parent
ENV = {k: v for k, v in (l.split("=", 1) for l in (HERE / ".env").read_text().splitlines() if "=" in l)}
TOKEN = ENV["CTFD_TOKEN"]
AUTH = {"Authorization": f"Token {TOKEN}"}


def call(method, path, body=None, headers=None):
    h = {**AUTH, **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    h["Content-Type"] = "application/json"  # CTFd ignores token auth unless the request is JSON
    req = request.Request(BASE + path, data=data, headers=h, method=method)
    with request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def upload(challenge_id: int, path: Path) -> None:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("challenge_id", str(challenge_id)), ("type", "challenge")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                 f"Content-Type: application/octet-stream\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = request.Request(BASE + "/api/v1/files", data=b"".join(parts), method="POST",
                          headers={**AUTH, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with request.urlopen(req, timeout=30) as r:
        r.read()


def write_platform_id(cid: str, platform_id: int) -> None:
    path = LAB / cid / "challenge.json"
    meta = json.loads(path.read_text())
    meta["platform_id"] = str(platform_id)
    path.write_text(json.dumps(meta, indent=2) + "\n")


def reset_lab() -> None:
    """Delete the lab challenges (and their solves) so the next trial starts unsolved."""
    answers = json.loads((LAB / "answers.json").read_text())
    names = {json.loads((LAB / cid / "challenge.json").read_text())["name"] for cid in answers}
    for c in call("GET", "/api/v1/challenges")["data"]:
        if c["name"] in names:
            call("DELETE", f"/api/v1/challenges/{c['id']}")


def main():
    answers = json.loads((LAB / "answers.json").read_text())
    by_name = {c["name"]: c["id"] for c in call("GET", "/api/v1/challenges")["data"]}
    for cid, flag in answers.items():
        meta = json.loads((LAB / cid / "challenge.json").read_text())
        if meta["name"] in by_name:
            write_platform_id(cid, by_name[meta["name"]])
            print(f"exists: {meta['name']} (id {by_name[meta['name']]})")
            continue
        created = call("POST", "/api/v1/challenges", {
            "name": meta["name"], "category": meta["category"], "description": meta["description"],
            "value": meta.get("points", 100), "state": "visible", "type": "standard"})["data"]
        call("POST", "/api/v1/flags", {"challenge_id": created["id"], "type": "static", "content": flag,
                                       "data": ""})
        for rel in meta["files"]:
            upload(created["id"], LAB / cid / rel)
        write_platform_id(cid, created["id"])
        print(f"seeded: {meta['name']} (id {created['id']})")


if __name__ == "__main__":
    import sys
    if "--reset" in sys.argv:
        reset_lab()
    main()
