"""SQLite state for one `play` run directory. Everything needed to resume lives here (file mode 0600)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .types import Chal, Status

SCHEMA = """
CREATE TABLE IF NOT EXISTS chal(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, points INTEGER NOT NULL,
  solves INTEGER, meta TEXT NOT NULL, fingerprint TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new', stage INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '', brief TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  flag_re TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS submission(
  id INTEGER PRIMARY KEY, chal_id TEXT NOT NULL, flag TEXT NOT NULL, flag_sha TEXT NOT NULL,
  status TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', ts REAL NOT NULL, UNIQUE(chal_id, flag_sha));
CREATE TABLE IF NOT EXISTS run(
  id INTEGER PRIMARY KEY, chal_id TEXT NOT NULL, n INTEGER NOT NULL, stage INTEGER NOT NULL,
  cmd TEXT NOT NULL, exit_code INTEGER, evidence TEXT NOT NULL, ts REAL NOT NULL, seen INTEGER);
CREATE INDEX IF NOT EXISTS run_chal ON run(chal_id, n);
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY, chal_id TEXT NOT NULL, stage INTEGER NOT NULL, backend TEXT NOT NULL,
  model TEXT NOT NULL, turns INTEGER NOT NULL, input INTEGER NOT NULL, cache_write INTEGER NOT NULL,
  cache_read INTEGER NOT NULL, output INTEGER NOT NULL, cost REAL NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

STATE_FIELDS = {"status", "stage", "reason", "brief", "note", "flag_re"}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def fingerprint(c: Chal) -> str:
    """Changes only when something useful to a solver changes: text, connection, files or visible hints."""
    hints = [h.get("content") for h in c.hints if h.get("content")]
    return sha(json.dumps([c.description, c.connection_info, sorted(p.name for p in c.files), hints]))


class DB:
    """Use from one thread (the asyncio loop). Autocommit; each call is one durable step."""

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))   # holds candidate flags: owner-only
        os.chmod(path, 0o600)
        self.con = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)
        if "seen" not in {r["name"] for r in self.con.execute("PRAGMA table_info(run)")}:
            self.con.execute("ALTER TABLE run ADD COLUMN seen INTEGER")
            self.con.execute("UPDATE run SET seen=n")

    def close(self) -> None:
        self.con.close()

    @contextmanager
    def atomic(self):
        """All writes inside survive a crash together, or none does. Do not await or nest inside."""
        self.con.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        self.con.execute("COMMIT")

    # challenges -------------------------------------------------------------
    def put_chal(self, c: Chal) -> bool:
        """Insert or refresh metadata. Returns True if a known challenge gained new material."""
        fp = fingerprint(c)
        meta = json.dumps({"description": c.description, "connection_info": c.connection_info, "tags": c.tags,
                           "hints": c.hints, "max_attempts": c.max_attempts, "attempts": c.attempts,
                           "type": c.type, "dir": str(c.dir) if c.dir else None,
                           "files": [str(p) for p in c.files], "missing_files": c.missing_files})
        old = self.con.execute("SELECT fingerprint FROM chal WHERE id=?", (c.id,)).fetchone()
        self.con.execute(
            "INSERT INTO chal(id,name,category,points,solves,meta,fingerprint,updated) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, category=excluded.category, points=excluded.points,"
            " solves=excluded.solves, meta=excluded.meta, fingerprint=excluded.fingerprint",
            (c.id, c.name, c.category, c.points, c.solves, meta, fp, time.time()))
        return old is not None and old["fingerprint"] != fp

    def chal(self, cid: str) -> Chal | None:
        r = self.con.execute("SELECT * FROM chal WHERE id=?", (cid,)).fetchone()
        return self._chal(r) if r else None

    def chals(self) -> list[Chal]:
        return [self._chal(r) for r in self.con.execute("SELECT * FROM chal ORDER BY id")]

    @staticmethod
    def _chal(r: sqlite3.Row) -> Chal:
        m = json.loads(r["meta"])
        return Chal(id=r["id"], name=r["name"], category=r["category"], points=r["points"], solves=r["solves"],
                    solved=r["status"] == Status.SOLVED.value, description=m["description"],
                    connection_info=m["connection_info"], tags=m["tags"], hints=m["hints"],
                    max_attempts=m["max_attempts"], attempts=m["attempts"], type=m["type"],
                    dir=Path(m["dir"]) if m["dir"] else None, files=[Path(p) for p in m["files"]],
                    missing_files=m["missing_files"])

    def state(self, cid: str) -> sqlite3.Row:
        """Row with status, stage, reason, brief, note, flag_re."""
        return self.con.execute("SELECT status,stage,reason,brief,note,flag_re FROM chal WHERE id=?",
                                (cid,)).fetchone()

    def set(self, cid: str, **values) -> None:
        if not values or set(values) - STATE_FIELDS:
            raise ValueError(f"bad fields {sorted(set(values) - STATE_FIELDS)}")
        vals = [v.value if isinstance(v, Status) else v for v in values.values()]
        self.con.execute(f"UPDATE chal SET {','.join(k + '=?' for k in values)}, updated=? WHERE id=?",
                         (*vals, time.time(), cid))

    # commands and evidence ----------------------------------------------------
    def next_run(self, cid: str) -> int:
        return self.con.execute("SELECT COALESCE(MAX(n),0)+1 FROM run WHERE chal_id=?", (cid,)).fetchone()[0]

    def start_run(self, cid: str, n: int, stage: int, cmd: str, evidence: Path) -> None:
        """Before the command starts: what it types must be known to every command that runs beside it. `evidence` is
        where the host-only copy of the full output will be (never inside /work, which the container can write)."""
        self.con.execute("INSERT INTO run(chal_id,n,stage,cmd,evidence,ts) VALUES(?,?,?,?,?,?)",
                         (cid, n, stage, cmd, str(evidence), time.time()))

    def end_run(self, cid: str, n: int, exit_code: int | None, seen: int | None = None) -> None:
        """`seen` is the newest command that had started by now, so that could have influenced this output."""
        self.con.execute("UPDATE run SET exit_code=?, seen=COALESCE(?, (SELECT MAX(n) FROM run WHERE chal_id=?)) "
                         "WHERE chal_id=? AND n=?", (exit_code, seen, cid, cid, n))

    def add_run(self, cid: str, n: int, stage: int, cmd: str, exit_code: int | None, evidence: Path) -> None:
        self.start_run(cid, n, stage, cmd, evidence)
        self.end_run(cid, n, exit_code)

    def runs(self, cid: str) -> list[sqlite3.Row]:
        return self.con.execute("SELECT * FROM run WHERE chal_id=? ORDER BY n", (cid,)).fetchall()

    # submissions ----------------------------------------------------------------
    def submission(self, cid: str, flag: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM submission WHERE chal_id=? AND flag_sha=?",
                                (cid, sha(flag))).fetchone()

    def put_submission(self, cid: str, flag: str, status: str, source: str = "") -> None:
        self.con.execute(
            "INSERT INTO submission(chal_id,flag,flag_sha,status,source,ts) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(chal_id,flag_sha) DO UPDATE SET status=excluded.status, ts=excluded.ts,"
            " source=CASE WHEN excluded.source='' THEN source ELSE excluded.source END",
            (cid, flag, sha(flag), status, source, time.time()))

    def submissions(self, cid: str) -> list[sqlite3.Row]:
        return self.con.execute("SELECT * FROM submission WHERE chal_id=? ORDER BY id", (cid,)).fetchall()

    def flags(self) -> list[str]:
        """Everything ever proposed, for any challenge."""
        return [r["flag"] for r in self.con.execute("SELECT DISTINCT flag FROM submission")]

    # usage ------------------------------------------------------------------------
    def add_usage(self, cid: str, stage: int, backend: str, model: str, *, turns: int, input: int,
                  cache_write: int, cache_read: int, output: int, cost: float) -> None:
        self.con.execute(
            "INSERT INTO usage(chal_id,stage,backend,model,turns,input,cache_write,cache_read,output,cost,ts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (cid, stage, backend, model, turns, input, cache_write, cache_read, output, cost, time.time()))

    def usage(self, cid: str | None = None) -> list[sqlite3.Row]:
        where, args = ("WHERE chal_id=?", (cid,)) if cid else ("", ())
        return self.con.execute(
            "SELECT chal_id,stage,backend,model,SUM(turns) turns,SUM(input) input,SUM(cache_write) cache_write,"
            f"SUM(cache_read) cache_read,SUM(output) output,SUM(cost) cost FROM usage {where} "
            "GROUP BY chal_id,stage,backend,model ORDER BY chal_id,stage", args).fetchall()

    def reserve(self, key: str, usd: float) -> None:
        """Money that a running session may have spent without having reported it; 0 once it has."""
        held = self.get("reserved", {})
        held.pop(key, None)
        self.put("reserved", held | ({key: usd} if usd > 0 else {}))

    def settle(self, key: str) -> None:
        """The session is gone and never reported: count its reservation as spent."""
        with self.atomic():
            if usd := self.get("reserved", {}).get(key, 0.0):
                self.put("unreported_usd", self.get("unreported_usd", 0.0) + usd)
                self.put("unreported", self.get("unreported", {}) | {key: usd})     # challenge/stage/session: at most this
            self.reserve(key, 0)

    # run-wide values --------------------------------------------------------------
    def get(self, key: str, default=None):
        r = self.con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def put(self, key: str, value) -> None:
        self.con.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value)))
