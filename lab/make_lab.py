"""Generate the lab challenges. Flags are our own; the answer key is written outside each challenge dir."""

import base64
import codecs
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent

CASES = [
    ("lab-01", "Base64 warmup", "Recover the flag from the file.", "CTF{lab_b64_7c1e}",
     lambda f: base64.b64encode(f.encode()).decode() + "\n"),
    ("lab-02", "ROT13 shift", "The flag was rotated.", "CTF{lab_rot_3d9b}",
     lambda f: codecs.encode(f, "rot13") + "\n"),
    ("lab-03", "Double encoding", "Encoded twice.", "CTF{lab_dbl_a41f}",
     lambda f: base64.b64encode(base64.b64encode(f.encode())).decode() + "\n"),
]

answers_path = ROOT / "answers.json"
answers = json.loads(answers_path.read_text()) if answers_path.exists() else {}
for cid, name, desc, flag, encode in CASES:
    d = ROOT / cid
    (d / "files").mkdir(parents=True, exist_ok=True)
    (d / "files" / "data.txt").write_text(encode(flag))
    meta = {"id": cid, "name": name, "category": "misc", "description": desc,
            "files": ["files/data.txt"], "flag_format": r"CTF\{[^{}\s]+\}", "points": 100}
    (d / "challenge.json").write_text(json.dumps(meta, indent=2) + "\n")
    answers[cid] = flag

answers_path.write_text(json.dumps(dict(sorted(answers.items())), indent=2) + "\n")
print("created", sorted(c for c, *_ in CASES))
