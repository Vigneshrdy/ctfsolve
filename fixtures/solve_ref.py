"""Reference solvers for the offline fixtures. Each reads only the challenge files, never the answer key.

They prove each fixture is solvable with the stated technique. They are not given to the model.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path

FLAG = re.compile(rb"CTF\{[^{}\s]+\}")
COMMON = set(b"etaoinshrdlu ETAOINSHRDLU.\n")


def _score(text: bytes) -> int:
    return sum(1 for b in text if b in COMMON) - sum(1 for b in text if b < 9 or 13 < b < 32 or b > 126)


def solve_xor_repeat(root: Path) -> str:
    ct = bytes.fromhex((root / "files/cipher.hex").read_text().strip())

    def dist(a: bytes, b: bytes) -> int:
        return sum(bin(x ^ y).count("1") for x, y in zip(a, b))

    # key length: smallest normalized Hamming distance, averaged over every adjacent block pair
    def norm(k: int) -> float:
        pairs = len(ct) // k - 1
        return sum(dist(ct[i * k:(i + 1) * k], ct[(i + 1) * k:(i + 2) * k]) for i in range(pairs)) / (pairs * k)

    best_len = min(range(2, 21), key=norm)
    key = bytes(max(range(256), key=lambda b: _score(bytes(c ^ b for c in ct[j::best_len])))
                for j in range(best_len))
    pt = bytes(c ^ key[i % best_len] for i, c in enumerate(ct))
    m = FLAG.search(pt)
    return m.group().decode() if m else ""


def solve_small_e(root: Path) -> str:
    pub = json.loads((root / "files/pub.json").read_text())
    c = int((root / "files/cipher.txt").read_text().strip())
    n, e = pub["n"], pub["e"]
    assert e == 3
    lo, hi = 0, 1 << ((c.bit_length() + 2) // 3 + 1)
    while lo < hi:  # integer cube root by bisection
        mid = (lo + hi) // 2
        if mid ** 3 < c:
            lo = mid + 1
        else:
            hi = mid
    m = lo if lo ** 3 == c else None
    assert m is not None and m < n
    return m.to_bytes((m.bit_length() + 7) // 8, "big").decode()


def solve_keycheck(root: Path) -> str:
    src = (root / "files/check.py").read_text()
    T = json.loads(re.search(r"^T = (\[.*\])$", src, re.M).group(1))
    K = json.loads(re.search(r"^K = (\[.*\])$", src, re.M).group(1))
    # f(c, i) = ((c*7 + i) ^ K[i]) & 0xFF  =>  c = ((T[i] ^ K[i]) - i) * 7^-1 mod 256
    inv7 = pow(7, -1, 256)
    return "".join(chr(((t ^ k) - i) * inv7 & 0xFF) for i, (t, k) in enumerate(zip(T, K)))


def solve_vm(root: Path) -> str:
    src = (root / "files/vm.py").read_text()
    prog = json.loads(base64.b64decode(re.search(r'base64\.b64decode\("([^"]+)"\)', src).group(1)))
    chars, idx, xor = {}, None, None
    for op, arg in prog:  # each position is IN i, XOR k, ADD 3, CHK v: char = ((v - 3) & 0xFF) ^ k
        if op == "IN":
            idx = arg
        elif op == "XOR":
            xor = arg
        elif op == "CHK":
            chars[idx] = ((arg - 3) & 0xFF) ^ xor
    return "".join(chr(chars[i]) for i in sorted(chars))
