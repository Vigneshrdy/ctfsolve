"""Self-authored key checker. Usage: python3 check.py <input>"""
import sys

T = [210, 56, 58, 250, 71, 175, 169, 222, 201, 142, 211, 196, 237, 245, 205, 179, 179, 133, 114, 60, 144, 2, 163, 155, 215, 90, 114]
K = [7, 117, 214, 154, 110, 251, 161, 126, 239, 66, 151, 96, 44, 16, 28, 119, 78, 47, 247, 168, 64, 200, 216, 252, 104, 36, 247]


def f(c, i):
    return ((c * 7 + i) ^ K[i]) & 0xFF


def main():
    s = sys.argv[1].encode() if len(sys.argv) > 1 else b""
    ok = len(s) == len(T) and all(f(c, i) == T[i] for i, c in enumerate(s))
    print("correct" if ok else "wrong")


if __name__ == "__main__":
    main()
