"""Does the memory help on challenges of a type seen before? Uses real model calls (Haiku only, about $2 at list prices).

    python -m benchmarks.memory runs/mem [first]    # about 10 minutes; writes result.json, which holds no flags

`first` is the first test variant (default 1). After changing the memory, use variants nobody has looked at yet.

Eight challenge families are generated from seeds. One variant of each is solved first and its lesson kept ("train").
Then new variants, with other parameters, names and stories, are solved twice at the same time and under the same
load: without the memory ("off") and with the lessons from training, frozen ("on").

This measures the favourable case, that the same type returns. It says nothing about how often that happens in a real event.
"""

import asyncio
import base64
import itertools
import json
import math
import os
import random
import struct
import sys
import wave
import zlib
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from ctfsolve.play import app, box
from ctfsolve.play.config import PlayConfig, Stage
from ctfsolve.play.control import ConnectInfo
from ctfsolve.play.memory import Memory
from tests.play.mock_ctfd import MockCTFd

VARIANTS, PARALLEL, TURNS = 3, 3, 20
MIN_FREE = 3 * 1024 ** 3        # these challenges write a few MB, so a fuller disk than usual will do
STORIES = ("A courier left this behind.", "Recovered from an old backup.", "Our intern wrote this over the weekend.",
           "Found on a decommissioned server.", "The museum asked us to look at this.")


def prime(r: random.Random, bits: int) -> int:
    while True:
        n = r.getrandbits(bits) | 1 << (bits - 1) | 1
        if all(pow(a, n - 1, n) == 1 for a in (2, 3, 5, 7, 11, 13)):
            return n


def stream(key: bytes, data: bytes) -> bytes:
    pad = b"".join(sha256(key + bytes([i])).digest() for i in range(len(data) // 32 + 1))
    return bytes(a ^ b for a, b in zip(data, pad))


# families: (rng, flag) -> category, description, files ------------------------------------------------

def common_modulus(r, flag):
    p, q = prime(r, 512), prime(r, 512)
    a, b = r.sample([5, 7, 11, 13, 17, 19, 23], 2)
    m, n = int.from_bytes(flag, "big"), p * q                   # exponents share a factor 3, so a cube root is left
    return "crypto", "One message, two recipients, one modulus.", {"out.txt": (
        f"n = {n}\ne1 = {3 * a}\nc1 = {pow(m, 3 * a, n)}\ne2 = {3 * b}\nc2 = {pow(m, 3 * b, n)}\n").encode()}


def short_nonce(r, flag):
    q = prime(r, 256)
    d, rows = r.randrange(1, q), []
    for _ in range(8):                                          # hidden number problem: s = (h + x*d)/k with k < 2^176
        k, x, h = r.getrandbits(176) | 1, r.randrange(1, q), r.randrange(1, q)
        rows.append((h, x, (h + x * d) * pow(k, -1, q) % q))
    return "crypto", "The signer's random numbers look a little small. s = (h + x*d) / k mod q, and k has 176 bits.", {
        "sigs.txt": (f"q = {q}\n" + "\n".join(f"h={h} x={x} s={s}" for h, x, s in rows) + "\n").encode(),
        "enc.py": b"# pad = sha256(str(d).encode() + bytes([i])).digest() for i = 0, 1, ...; ct = flag xor pad\n",
        "flag.enc": stream(str(d).encode(), flag).hex().encode()}


def twister(r, flag):
    g = random.Random(r.getrandbits(64))
    seen = [g.getrandbits(64) for _ in range(320)]
    return "crypto", "A lottery machine printed 320 draws. The next one opens the safe.", {
        "draw.py": b"import random\nfrom hashlib import sha256\ng = random.Random(SECRET)\nfor _ in range(320): print(g.getrandbits(64))\n"
                   b"key = str(g.getrandbits(64)).encode()\n# pad = sha256(key + bytes([i])).digest() for i = 0, 1, ...\n",
        "draws.txt": "\n".join(map(str, seen)).encode(), "safe.hex": stream(str(g.getrandbits(64)).encode(), flag).hex().encode()}


def picture(r, flag):
    w, h = r.randrange(90, 130), r.randrange(60, 90)
    px = [[[r.randrange(256) for _ in range(3)] for _ in range(w)] for _ in range(h)]
    channel, bit = r.randrange(3), r.choice([1, 2])
    bits = [b >> i & 1 for b in struct.pack(">H", len(flag)) + flag for i in range(8)]      # least significant bit first
    for i, v in enumerate(bits):                                                            # down the columns
        c = px[i % h][i // h]
        c[channel] = c[channel] & ~(1 << bit) | v << bit
    raw = b"".join(b"\0" + bytes(v for p in row for v in p) for row in px)
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return "stego", "Just noise? Look at it from another direction.", {"noise.png": b"\x89PNG\r\n\x1a\n" + chunk(
        b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")}


def dns(r, flag):
    zone, lines = f"{r.choice(['cdn', 'sync', 'img'])}-{r.randrange(100, 999)}.example", []
    ids = r.sample(range(1000, 60000), len(flag))
    for n, b in enumerate(flag):                    # one byte per query: base32 of (position, byte xor low byte of the id)
        name = base64.b32encode(bytes([n, b ^ ids[n] & 255])).decode().rstrip("=").lower()
        lines.append(f"id={ids[n]} A? {name}.{zone}")
    lines += [f"id={r.randrange(1000, 60000)} A? {r.choice(['www', 'mail', 'api', 'ntp'])}.{r.choice(['a', 'b', 'c'])}corp.example"
              for _ in range(150)]
    r.shuffle(lines)
    return "forensics", "The firewall blocks everything but DNS. Something still got out.", {"dns.log": "\n".join(lines).encode()}


def machine(r, flag):
    ops = r.sample(range(16, 250), 4)
    code, acc = bytearray(), r.randrange(256)
    first = acc
    for i, b in enumerate(flag):                    # each check depends on the accumulator left by the previous one
        k, rot = r.randrange(256), r.randrange(1, 8)
        x = (b + acc) & 255
        x = (x << rot | x >> 8 - rot) & 255
        acc = x ^ k
        code += bytes([ops[0], i, ops[1], rot, ops[2], k, ops[3], acc])
    source = f"""import sys
code, acc, pc, x = open("prog.bin", "rb").read(), {first}, 0, 0
inp = input("? ").encode().ljust(256, b"\\0")
while pc < len(code):
    o, a = code[pc], code[pc + 1]; pc += 2
    if o == {ops[0]}: x = inp[a] + acc & 255
    elif o == {ops[1]}: x = (x << a | x >> 8 - a) & 255
    elif o == {ops[2]}: acc = x ^ a
    elif o == {ops[3]}:
        if acc != a: sys.exit("no")
print("yes")
"""
    return "rev", "It says yes to exactly one sentence.", {"vm.py": source.encode(), "prog.bin": bytes(code)}


def sound(r, flag):
    bits = [b >> 7 - i & 1 for b in flag[::-1] for i in range(8)]       # flag backwards, parity of the right channel
    step, start = r.choice([3, 5, 7]), r.randrange(40, 200)
    n = start + step * len(bits) + 500
    left = [int(9000 * math.sin(i / 9)) for i in range(n)]
    right = [int(9000 * math.sin(i / 13)) & ~1 for i in range(n)]
    for i, v in enumerate(bits):
        right[start + i * step] |= v
    out = BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(2), f.setsampwidth(2), f.setframerate(8000)
        f.writeframes(b"".join(struct.pack("<hh", a, b) for a, b in zip(left, right)))
    return "stego", "Two ears, but only one of them is telling the truth.", {"tone.wav": out.getvalue()}


def lfsr(r, flag):
    size = r.randrange(24, 33)
    taps = sorted({0, *r.sample(range(1, size), 5)})
    state = [r.randrange(2) for _ in range(size - 1)] + [1]
    plain, out = b"-----BEGIN SECRET MESSAGE-----\n" + flag + b"\n", bytearray()
    for b in plain:
        k = 0
        for _ in range(8):
            k = k << 1 | state[0]
            state = state[1:] + [sum(state[t] for t in taps) & 1]
        out.append(b ^ k)
    return "crypto", ("A homemade stream cipher built from one shift register. We know that every message starts with "
                      "'-----BEGIN SECRET MESSAGE-----'."), {"message.enc": bytes(out)}


FAMILIES = (common_modulus, short_nonce, twister, picture, dns, machine, sound, lfsr)


def challenges(variants: range) -> list[dict]:
    out = []
    for v in variants:
        for make in FAMILIES:
            r = random.Random(f"{make.__name__}/{v}")
            flag = "ctf{" + "_".join(r.choice(["amber", "birch", "cobalt", "delta", "ember", "falcon", "garnet", "harbor"])
                                     for _ in range(3)) + f"_{r.getrandbits(32):08x}}}"
            category, text, files = make(r, flag.encode())
            title = f"{r.choice(['Quiet', 'Broken', 'Paper', 'Winter', 'Hollow', 'Second'])} {r.choice(['Key', 'Signal', 'Door', 'Letter', 'Mirror'])} {r.randrange(100)}"
            out.append({"family": make.__name__, "variant": v, "name": title, "category": category, "flag": flag,
                        "description": f"{r.choice(STORIES)} {text} Flag format: ctf{{...}}", "files": files})
    return out


async def solve(root: Path, items: list[dict], memory: Path, use: bool, write: bool) -> list[dict]:
    with MockCTFd() as ctfd:
        ids = {str(ctfd.add_challenge(c["name"], category=c["category"], flag=c["flag"], description=c["description"],
                                      files=c["files"])): c for c in items}
        cfg = PlayConfig()
        cfg.stages = [Stage("claude", "claude-haiku-5-5", "", TURNS)]
        cfg.limits.auto, cfg.limits.concurrency, cfg.options.memory = False, PARALLEL, use
        os.environ["CTFSOLVE_MEMORY"] = str(memory)
        e = app.build(ConnectInfo(ctfd.url, token=ctfd.token, rules_ok=True), cfg, out=root, config_path=None, resume=False,
                      windows=False)
        e.make_box = lambda c, work, services: box.DockerBox(c.id, work, services, c.category, run_id=e.run_id,
                                                             min_free=MIN_FREE)
        if not write:
            e._to_learn = lambda: None              # neither new lessons nor counts
        await e.start()
        try:
            await e.idle.wait()
            if any(c.missing_files for c in e.db.chals()):
                sys.exit("attachments are missing; is the disk full?")
            rows = []
            for cid, c in ids.items():
                use_ = [u for u in e.db.usage(cid) if u["stage"] > 0]
                times = [t for t, in e.db.con.execute("SELECT ts FROM usage WHERE chal_id=? AND stage>0 ORDER BY ts", (cid,))]
                begun = min((r["ts"] for r in e.db.runs(cid) if r["stage"] == 0), default=0)
                rows.append({"family": c["family"], "variant": c["variant"], "status": e.db.state(cid)["status"],
                             "solved": ctfd.challenges[int(cid)]["solved"], "turns": sum(u["turns"] for u in use_),
                             "tokens": sum(u["input"] + u["cache_write"] + u["cache_read"] + u["output"] for u in use_),
                             "output": sum(u["output"] for u in use_), "usd": sum(u["cost"] for u in use_),
                             "seconds": round(times[-1] - begun, 1) if times else None,
                             "lessons": len(e.db.get(f"lessons:{cid}", []))})
            return rows
        finally:
            await e.stop()
            e.db.close()


def compare(off: list[dict], on: list[dict]) -> dict:
    """Paired by challenge. p: share of random sign flips with a mean difference at least as large (two-sided)."""
    out = {}
    for key in ("solved", "turns", "tokens", "output", "usd", "seconds"):
        a, b = ([float(r[key] or 0) for r in rows] for rows in (off, on))
        diff, r = [y - x for x, y in zip(a, b)], random.Random(1)
        hits = sum(abs(sum(d * r.choice((1, -1)) for d in diff)) >= abs(sum(diff)) - 1e-12 for _ in range(20000))
        fam = {}                                        # variants of a family are not independent: flip families as a whole
        for row, d in zip(off, diff):
            fam[row["family"]] = fam.get(row["family"], 0) + d
        flips = [abs(sum(d * g for d, g in zip(fam.values(), signs))) for signs in itertools.product((1, -1), repeat=len(fam))]
        out[key] = {"off": sum(a), "on": sum(b), "p": round((hits + 1) / 20001, 4),
                    "p_family": round(sum(f >= abs(sum(diff)) - 1e-9 for f in flips) / len(flips), 4)}
    return out


async def main(out: Path, first: int) -> None:
    out.mkdir(parents=True)
    box.MIN_FREE = MIN_FREE
    memory = out / "memory.sqlite"
    train = await solve(out / "train", challenges(range(1)), memory, True, True)
    m = Memory(memory)
    print("train:", sum(r["solved"] for r in train), "of", len(train), "solved,", sum(bool(r["text"]) for r in m.rows()), "lessons", flush=True)
    m.close()
    tests = challenges(range(first, first + VARIANTS))
    off_task = asyncio.create_task(solve(out / "off", tests, out / "unused.sqlite", False, False))
    await asyncio.sleep(1)                  # app.build has read the environment by then
    on = await solve(out / "on", tests, memory, True, False)
    off = await off_task
    result = {"model": "claude-haiku-5-5", "turns": TURNS, "train": train, "off": off, "on": on, "all": compare(off, on)}
    both = [i for i in range(len(tests)) if off[i]["solved"] and on[i]["solved"]]
    result["solved by both"] = {"n": len(both)} | compare([off[i] for i in both], [on[i] for i in both])
    (out / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    report(result)


def report(result: dict) -> None:
    for name in ("all", "solved by both"):
        print(f"\n{name} ({result[name].get('n', len(result['off']))} challenges)")
        for key in ("solved", "turns", "tokens", "output", "usd", "seconds"):
            v = result[name][key]
            print(f"  {key:8} off {v['off']:12,.2f}   on {v['on']:12,.2f}   p={v['p']}   by family {v['p_family']}")
    print("\nfamily: solved off/on, turns off/on")
    for f in FAMILIES:
        a, b = ([r for r in result[k] if r["family"] == f.__name__] for k in ("off", "on"))
        print(f"  {f.__name__:15} {sum(r['solved'] for r in a)}/{sum(r['solved'] for r in b)}   "
              f"{sum(r['turns'] for r in a)}/{sum(r['turns'] for r in b)}   lessons shown {sum(r['lessons'] for r in b)}")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 1))
