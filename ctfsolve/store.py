"""SQLite state: challenges, facts, model calls, tool runs, submissions, artifacts."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .models import Usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS challenge(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
  status TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS fact(
  id INTEGER PRIMARY KEY, challenge_id TEXT NOT NULL REFERENCES challenge(id),
  kind TEXT NOT NULL, summary TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS model_call(
  id INTEGER PRIMARY KEY, challenge_id TEXT NOT NULL REFERENCES challenge(id),
  model TEXT NOT NULL, input INTEGER, output INTEGER, cached INTEGER,
  cache_write INTEGER, reasoning INTEGER, cost_usd REAL, wall_s REAL, ts REAL,
  source TEXT, mode TEXT, session_id TEXT, exit_code INTEGER,
  reported_cost_usd REAL, backend_tool_calls INTEGER);
CREATE TABLE IF NOT EXISTS tool_run(
  id INTEGER PRIMARY KEY, challenge_id TEXT NOT NULL REFERENCES challenge(id),
  name TEXT NOT NULL, sig TEXT NOT NULL, out_sha TEXT, out_bytes INTEGER,
  exit_code INTEGER, is_repeat INTEGER NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS tool_run_sig ON tool_run(challenge_id, sig);
CREATE INDEX IF NOT EXISTS tool_run_out ON tool_run(challenge_id, out_sha);
CREATE TABLE IF NOT EXISTS submission(
  id INTEGER PRIMARY KEY, challenge_id TEXT NOT NULL REFERENCES challenge(id),
  flag_sha256 TEXT NOT NULL, status TEXT NOT NULL, ts REAL NOT NULL,
  UNIQUE(challenge_id, flag_sha256));
CREATE TABLE IF NOT EXISTS artifact(
  sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, origin TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def upsert_challenge(self, cid: str, name: str, category: str, status: str) -> None:
        self.db.execute(
            "INSERT INTO challenge(id,name,category,status,updated) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, category=excluded.category, "
            "status=excluded.status, updated=excluded.updated",
            (cid, name, category, status, time.time()),
        )

    def set_status(self, cid: str, status: str) -> None:
        self.db.execute("UPDATE challenge SET status=?, updated=? WHERE id=?", (status, time.time(), cid))

    def add_artifact(self, sha: str, size: int, origin: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO artifact(sha256,size,origin) VALUES(?,?,?)", (sha, size, origin)
        )

    def add_fact(self, cid: str, kind: str, summary: str) -> None:
        self.db.execute(
            "INSERT INTO fact(challenge_id,kind,summary,ts) VALUES(?,?,?,?)",
            (cid, kind, summary, time.time()),
        )

    def record_call(self, cid: str, model: str, usage: Usage, cost: float, wall_s: float,
                    meta: dict | None = None) -> None:
        m = meta or {}
        self.db.execute(
            "INSERT INTO model_call(challenge_id,model,input,output,cached,cache_write,reasoning,"
            "cost_usd,wall_s,ts,source,mode,session_id,exit_code,reported_cost_usd,backend_tool_calls) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, model, usage.input, usage.output, usage.cached, usage.cache_write,
             usage.reasoning, cost, wall_s, time.time(), m.get("source"), m.get("mode"),
             m.get("session_id"), m.get("exit_code"), m.get("reported_cost_usd"),
             m.get("backend_tool_calls")),
        )

    def record_tool(self, cid: str, name: str, sig: str, out_sha: str | None,
                    out_bytes: int, exit_code: int | None, is_repeat: bool) -> None:
        self.db.execute(
            "INSERT INTO tool_run(challenge_id,name,sig,out_sha,out_bytes,exit_code,is_repeat,ts) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (cid, name, sig, out_sha, out_bytes, exit_code, int(is_repeat), time.time()),
        )

    def prior_execution(self, cid: str, sig: str) -> tuple[str, int] | None:
        """Result of the first real execution of this call signature, if any."""
        row = self.db.execute(
            "SELECT out_sha, exit_code FROM tool_run WHERE challenge_id=? AND sig=? "
            "AND is_repeat=0 ORDER BY id LIMIT 1",
            (cid, sig),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def output_seen(self, cid: str, out_sha: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM tool_run WHERE challenge_id=? AND out_sha=? LIMIT 1", (cid, out_sha)
        ).fetchone() is not None

    def submission_status(self, cid: str, flag_sha: str) -> str | None:
        row = self.db.execute(
            "SELECT status FROM submission WHERE challenge_id=? AND flag_sha256=?", (cid, flag_sha)
        ).fetchone()
        return row[0] if row else None

    def submission_put(self, cid: str, flag_sha: str, status: str) -> None:
        self.db.execute(
            "INSERT INTO submission(challenge_id,flag_sha256,status,ts) VALUES(?,?,?,?)",
            (cid, flag_sha, status, time.time()),
        )

    def wrong_count(self, cid: str) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM submission WHERE challenge_id=? AND status='incorrect'", (cid,)
        ).fetchone()[0]

    def last_submit_ts(self, cid: str) -> float:
        row = self.db.execute(
            "SELECT MAX(ts) FROM submission WHERE challenge_id=?", (cid,)
        ).fetchone()
        return row[0] or 0.0

    def totals(self, cid: str) -> dict:
        c = self.db.execute(
            "SELECT COALESCE(SUM(input),0), COALESCE(SUM(output),0), COALESCE(SUM(cached),0), "
            "COALESCE(SUM(cache_write),0), COALESCE(SUM(reasoning),0), COALESCE(SUM(cost_usd),0), "
            "COUNT(*), COALESCE(SUM(wall_s),0) FROM model_call WHERE challenge_id=?", (cid,)
        ).fetchone()
        t = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(is_repeat),0) FROM tool_run WHERE challenge_id=?", (cid,)
        ).fetchone()
        r = self.db.execute(
            "SELECT COALESCE(SUM(reported_cost_usd),0), COALESCE(SUM(backend_tool_calls),0) "
            "FROM model_call WHERE challenge_id=?", (cid,)
        ).fetchone()
        return {
            "input_tokens": c[0], "output_tokens": c[1], "cached_tokens": c[2],
            "cache_write_tokens": c[3], "reasoning_tokens": c[4], "cost_usd": round(c[5], 6),
            "model_calls": c[6], "model_wall_s": round(c[7], 2),
            "tool_calls": t[0], "repeated_tool_calls": t[1],
            # Measured: CLI-reported API-equivalent cost (not billed on a subscription).
            "cli_reported_cost_usd": round(r[0], 6),
            "backend_tool_calls": r[1],
        }
