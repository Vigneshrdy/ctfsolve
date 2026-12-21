"""Tool-output shaping: bounded text for the model, full output kept in the blob store."""

from __future__ import annotations

from .blobs import Blobs

HEAD_LINES = 40
TAIL_LINES = 40
INLINE_MAX = 3000       # chars; shorter output is passed through unchanged
EDGE_MAX = 1500         # chars kept per side when lines are very long
RAW_CAP = 24_000        # ablation (shaping off): still hard-capped at the ctf-agent cap (value from verialabs/ctf-agent, MIT; see NOTICE.md)
READ_MAX_LINES = 200
READ_MAX_CHARS = 8000
BIN_PREVIEW = 128       # bytes shown as hex for binary output
BIN_CHUNK = 512         # read_output on binary data returns this many bytes per chunk


def looks_binary(data: bytes) -> bool:
    s = data[:4096]
    if not s:
        return False
    if b"\x00" in s:
        return True
    printable = sum(1 for b in s if b in (9, 10, 13) or 32 <= b < 127)
    return (len(s) - printable) / len(s) > 0.05


def shape(data: bytes, blobs: Blobs, *, enabled: bool = True) -> tuple[str, str]:
    """Return (text for the model, sha256 of the full raw output)."""
    sha = blobs.put(data)
    if looks_binary(data):
        preview = data[:BIN_PREVIEW].hex(" ")
        return (
            f"[binary output, {len(data)} bytes, sha256={sha}. First bytes: {preview}. "
            f"Use read_output with this sha256 for more ({BIN_CHUNK}-byte chunks).]",
            sha,
        )
    text = data.decode("utf-8", errors="replace")
    if not enabled:
        if len(text) <= RAW_CAP:
            return text, sha
        return text[:RAW_CAP] + f"\n[cut at {RAW_CAP} chars; full sha256={sha}]", sha

    lines = text.splitlines()
    if len(text) <= INLINE_MAX and len(lines) <= HEAD_LINES + TAIL_LINES:
        return text, sha
    if len(lines) > HEAD_LINES + TAIL_LINES:
        elided = len(lines) - HEAD_LINES - TAIL_LINES
        head = "\n".join(lines[:HEAD_LINES])
        tail = "\n".join(lines[-TAIL_LINES:])
        mid = f"\n[... {elided} lines elided; full sha256={sha}; use read_output ...]\n"
    else:
        elided = max(0, len(text) - 2 * EDGE_MAX)
        head = text[:EDGE_MAX]
        tail = text[-EDGE_MAX:]
        mid = f"\n[... {elided} chars elided; full sha256={sha}; use read_output ...]\n"
    return head + mid + tail, sha


def read_output(blobs: Blobs, sha: str, start: int = 1, end: int | None = None) -> str:
    """Text: 1-based inclusive line range. Binary: chunk number `start` of BIN_CHUNK bytes."""
    data = blobs.get(sha)
    if looks_binary(data):
        lo = max(0, (start - 1) * BIN_CHUNK)
        chunk = data[lo:lo + BIN_CHUNK]
        if not chunk:
            return f"[no bytes at chunk {start}; total {len(data)} bytes]"
        return f"[bytes {lo}-{lo + len(chunk) - 1} of {len(data)}]\n{chunk.hex(' ')}"
    lines = data.decode("utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(1, start)
    stop = min(total, start + READ_MAX_LINES - 1) if end is None else min(total, end, start + READ_MAX_LINES - 1)
    body = "\n".join(lines[start - 1:stop])[:READ_MAX_CHARS]
    return f"[lines {start}-{stop} of {total}]\n{body}"
