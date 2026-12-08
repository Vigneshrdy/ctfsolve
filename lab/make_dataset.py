"""Generate authorized lab challenges lab-04 .. lab-43 with known solutions and our own flags.

Difficulty 1: one encoding layer (base64, hex, base32, rot13, reversed text).
Difficulty 2: a substitution or single-byte XOR with an unknown key; the flag prefix is the only hint.
Difficulty 3: three stacked layers.

Deterministic: the same code always produces the same flags and files. Each chain is round-tripped
before it is written. The answer key is merged into lab/answers.json (git-ignored).
Run: python3 lab/make_dataset.py [--root DIR]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import codecs
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIRST, LAST = 4, 43  # lab-01..lab-03 come from make_lab.py
FLAG_FORMAT = r"CTF\{[^{}\s]+\}"
POINTS = {1: 100, 2: 200, 3: 300}
DESCRIPTION = {
    1: "Recover the flag from the file.",
    2: "The data is a cipher. The flag starts with CTF{.",
    3: "Several layers were applied, in order. The flag starts with CTF{.",
}


def _shift(b: bytes, k: int) -> bytes:
    out = bytearray()
    for c in b:
        if 65 <= c <= 90:
            c = (c - 65 + k) % 26 + 65
        elif 97 <= c <= 122:
            c = (c - 97 + k) % 26 + 97
        out.append(c)
    return bytes(out)


def _xor(b: bytes, k: int) -> bytes:
    return bytes(c ^ k for c in b)


def _rot13(b: bytes, _p) -> bytes:
    return codecs.encode(b.decode("ascii"), "rot13").encode("ascii")


# name -> (encode(data, param), decode(data, param))
OPS = {
    "b64": (lambda b, p: base64.b64encode(b), lambda b, p: base64.b64decode(b)),
    "b32": (lambda b, p: base64.b32encode(b), lambda b, p: base64.b32decode(b)),
    "hex": (lambda b, p: binascii.hexlify(b), lambda b, p: binascii.unhexlify(b)),
    "rot13": (_rot13, _rot13),
    "rev": (lambda b, p: b[::-1], lambda b, p: b[::-1]),
    "shift": (lambda b, p: _shift(b, p), lambda b, p: _shift(b, -p)),
    "xor": (lambda b, p: _xor(b, p), lambda b, p: _xor(b, p)),
}

D1_OPS = ["b64", "hex", "b32", "rot13", "rev"]
D3_CHAINS = [
    [("xor", None), ("hex", None), ("rev", None)],
    [("shift", None), ("b64", None), ("rev", None)],
    [("rot13", None), ("b32", None), ("hex", None)],
    [("rev", None), ("shift", None), ("b64", None)],
]


def _flag(cid: str, category: str) -> str:
    h = hashlib.sha256(f"ctfsolve-lab:{cid}".encode()).hexdigest()[:8]
    return f"CTF{{lab_{category}_{h}}}"


def _params(chain, n: int):
    """Fill in deterministic keys. Shifts and XOR keys vary with the challenge number."""
    out = []
    for name, p in chain:
        if name == "shift":
            p = 1 + (n * 7) % 25           # 1..25, never 0
        elif name == "xor":
            p = 1 + (n * 37) % 254         # 1..254, never 0
        out.append((name, p))
    return out


def _encode(flag: bytes, chain) -> bytes:
    data = flag
    for name, p in chain:
        data = OPS[name][0](data, p)
    return data


def _decode(data: bytes, chain) -> bytes:
    for name, p in reversed(chain):
        data = OPS[name][1](data, p)
    return data


def build() -> list[dict]:
    """Return the full dataset as dicts. Pure: touches no files."""
    items = []
    for n in range(FIRST, LAST + 1):
        cid = f"lab-{n:02d}"
        if n <= 15:
            difficulty, category = 1, "misc"
            chain = [(D1_OPS[n % len(D1_OPS)], None)]
        elif n <= 30:
            difficulty = 2
            if n % 2 == 0:
                category, chain = "crypto", [("shift", None)]
            else:
                category, chain = "crypto", [("xor", None), ("hex", None)]
        else:
            difficulty, category = 3, "misc"
            chain = D3_CHAINS[n % len(D3_CHAINS)]
        chain = _params(chain, n)
        flag = _flag(cid, category)
        data = _encode(flag.encode(), chain)
        if not data.isascii():
            raise ValueError(f"{cid}: encoded output is not ASCII")
        if _decode(data, chain) != flag.encode():
            raise ValueError(f"{cid}: round trip failed")
        items.append({
            "id": cid, "name": f"Lab challenge {n:02d}", "category": category,
            "description": DESCRIPTION[difficulty], "difficulty": difficulty,
            "points": POINTS[difficulty], "flag": flag,
            "content": data.decode("ascii") + "\n",
        })
    return items


def write(root: Path) -> None:
    answers_path = root / "answers.json"
    answers = json.loads(answers_path.read_text()) if answers_path.exists() else {}
    for item in build():
        d = root / item["id"]
        (d / "files").mkdir(parents=True, exist_ok=True)
        (d / "files" / "data.txt").write_text(item["content"])
        meta = {k: item[k] for k in ("id", "name", "category", "description", "difficulty", "points")}
        meta.update({"flag_format": FLAG_FORMAT, "files": ["files/data.txt"]})
        (d / "challenge.json").write_text(json.dumps(meta, indent=2) + "\n")
        answers[item["id"]] = item["flag"]
    answers_path.write_text(json.dumps(dict(sorted(answers.items())), indent=2) + "\n")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=ROOT)
    write(ap.parse_args().root)
    print(f"wrote {LAST - FIRST + 1} challenges under {ROOT}")
