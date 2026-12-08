"""Deterministic, offline fixture generator: crypto and reverse-engineering challenges.

All content is synthetic and self-authored. Running this writes:
  fixtures/challenges/<id>/   challenge.json + files (no answers, no flags)
  fixtures/evaluator/answers.json   expected flags (git-ignored; only the evaluator reads it)

Same seed in, same bytes out. tests/test_fixtures.py checks that by rebuilding into a temp dir.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Stream:
    """SHA-256 counter stream. Stable across Python versions, unlike random.Random."""

    def __init__(self, seed: str):
        self.seed, self.ctr = seed.encode(), 0

    def bytes(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            out += hashlib.sha256(self.seed + self.ctr.to_bytes(8, "big")).digest()
            self.ctr += 1
        return out[:n]

    def below(self, n: int) -> int:
        return int.from_bytes(self.bytes(8), "big") % n

    def lower(self, n: int) -> str:
        return "".join(chr(ord("a") + self.below(26)) for _ in range(n))


def flag(tag: str, seed: str) -> str:
    return "CTF{syn_" + tag + "_" + hashlib.sha256(seed.encode()).hexdigest()[:8] + "}"


def is_probable_prime(n: int) -> bool:
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d, r = d // 2, r + 1
    for a in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def prime_from(stream: Stream, bits: int) -> int:
    while True:
        c = int.from_bytes(stream.bytes(bits // 8), "big") | (1 << (bits - 1)) | 1
        if is_probable_prime(c):
            return c


def gen_xor_repeat(root: Path, answers: dict) -> None:
    """crypto: repeating-key XOR over English-like text with a flag inside."""
    s = Stream("fx-crypto-01")
    words = ["the", "signal", "of", "a", "quiet", "relay", "holds", "every", "packet", "until", "dawn",
             "and", "then", "sends", "it", "on", "again", "to", "node", "seven"]
    lines = []
    for i in range(48):
        lines.append(" ".join(words[s.below(len(words))] for _ in range(7 + s.below(5))) + ".")
    secret = flag("crypto_xor", "fx-crypto-01")
    lines.insert(30, "note: " + secret)
    text = ("\n".join(lines) + "\n").encode()
    key = s.lower(9).encode()
    ct = bytes(b ^ key[i % len(key)] for i, b in enumerate(text))
    write(root / "fx-crypto-01", {
        "id": "fx-crypto-01", "name": "Repeating key", "category": "crypto", "difficulty": 2,
        "description": "A message was XORed with a short repeating key. Recover the flag.",
        "flag_format": "CTF\\{[^{}\\s]+\\}", "files": ["files/cipher.hex"],
    }, {"files/cipher.hex": ct.hex() + "\n"})
    answers["fx-crypto-01"] = secret


def gen_rsa_small_e(root: Path, answers: dict) -> None:
    """crypto: e=3, unpadded, message cube fits under n, so the flag is an integer cube root."""
    s = Stream("fx-crypto-02")
    secret = flag("crypto_rsa", "fx-crypto-02")
    e = 3
    while True:
        p, q = prime_from(s, 512), prime_from(s, 512)
        n, phi = p * q, (p - 1) * (q - 1)
        if p != q and phi % e != 0:
            break
    m = int.from_bytes(secret.encode(), "big")
    assert m ** e < n, "message must fit under the cube root bound"
    c = pow(m, e, n)
    write(root / "fx-crypto-02", {
        "id": "fx-crypto-02", "name": "Small exponent", "category": "crypto", "difficulty": 2,
        "description": "RSA public key and ciphertext. Recover the flag.",
        "flag_format": "CTF\\{[^{}\\s]+\\}", "files": ["files/pub.json", "files/cipher.txt"],
    }, {
        "files/pub.json": json.dumps({"n": n, "e": e}, indent=2) + "\n",
        "files/cipher.txt": str(c) + "\n",
    })
    answers["fx-crypto-02"] = secret


CHECK_PY = '''"""Self-authored key checker. Usage: python3 check.py <input>"""
import sys

T = {table}
K = {keys}


def f(c, i):
    return ((c * 7 + i) ^ K[i]) & 0xFF


def main():
    s = sys.argv[1].encode() if len(sys.argv) > 1 else b""
    ok = len(s) == len(T) and all(f(c, i) == T[i] for i, c in enumerate(s))
    print("correct" if ok else "wrong")


if __name__ == "__main__":
    main()
'''


def gen_keycheck(root: Path, answers: dict) -> None:
    """reverse: the checker transforms each byte; the solver must invert the transform."""
    s = Stream("fx-rev-01")
    secret = flag("rev_check", "fx-rev-01")
    keys = [s.below(256) for _ in secret]
    table = [((ord(c) * 7 + i) ^ keys[i]) & 0xFF for i, c in enumerate(secret)]
    src = CHECK_PY.format(table=json.dumps(table), keys=json.dumps(keys))
    write(root / "fx-rev-01", {
        "id": "fx-rev-01", "name": "Key checker", "category": "reverse", "difficulty": 2,
        "description": "Recover the input that check.py accepts. The flag is that input.",
        "flag_format": "CTF\\{[^{}\\s]+\\}", "files": ["files/check.py"],
    }, {"files/check.py": src})
    answers["fx-rev-01"] = secret


VM_PY = '''"""Self-authored stack VM. Usage: python3 vm.py <input>. Program is base64 JSON of [op, arg] pairs."""
import base64
import json
import sys

PROG = json.loads(base64.b64decode("{prog}"))


def run(data):
    stack, pc = [], 0
    while pc < len(PROG):
        op, arg = PROG[pc]
        pc += 1
        if op == "IN":
            stack.append(data[arg] if arg < len(data) else 0)
        elif op == "XOR":
            stack.append(stack.pop() ^ arg)
        elif op == "ADD":
            stack.append((stack.pop() + arg) & 0xFF)
        elif op == "CHK":
            if stack.pop() != arg:
                return False
        elif op == "LEN":
            if len(data) != arg:
                return False
    return True


if __name__ == "__main__":
    print("correct" if run(sys.argv[1].encode() if len(sys.argv) > 1 else b"") else "wrong")
'''


def gen_vm(root: Path, answers: dict) -> None:
    """reverse: a stack VM with a per-position XOR and ADD; the solver disassembles and inverts it."""
    s = Stream("fx-rev-02")
    secret = flag("rev_vm", "fx-rev-02")
    prog = [["LEN", len(secret)]]
    for i, c in enumerate(secret):
        k = s.below(256)
        prog += [["IN", i], ["XOR", k], ["ADD", 3], ["CHK", (ord(c) ^ k) + 3 & 0xFF]]
    blob = base64.b64encode(json.dumps(prog, separators=(",", ":")).encode()).decode()
    write(root / "fx-rev-02", {
        "id": "fx-rev-02", "name": "Bytecode VM", "category": "reverse", "difficulty": 3,
        "description": "vm.py interprets a small bytecode program. Find the input it accepts.",
        "flag_format": "CTF\\{[^{}\\s]+\\}", "files": ["files/vm.py"],
    }, {"files/vm.py": VM_PY.format(prog=blob)})
    answers["fx-rev-02"] = secret


def write(dest: Path, meta: dict, files: dict[str, str]) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "challenge.json").write_text(json.dumps(meta, indent=2) + "\n")
    for rel, body in files.items():
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)


def build(out_root: Path, answers_path: Path) -> dict:
    if out_root.exists():
        shutil.rmtree(out_root)
    out_root.mkdir(parents=True)
    answers: dict[str, str] = {}
    for gen in (gen_xor_repeat, gen_rsa_small_e, gen_keycheck, gen_vm):
        gen(out_root, answers)
    answers_path.parent.mkdir(parents=True, exist_ok=True)
    answers_path.write_text(json.dumps(answers, indent=2, sort_keys=True) + "\n")
    return answers


if __name__ == "__main__":
    ans = build(HERE / "challenges", HERE / "evaluator" / "answers.json")
    print(f"built {len(ans)} fixtures into {HERE / 'challenges'}; answers in evaluator/ (git-ignored)")
    sys.exit(0)
