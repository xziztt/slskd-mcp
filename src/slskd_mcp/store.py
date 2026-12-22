"""SQLite persistence: jobs, their candidates, and preferences."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- album | track
    request TEXT NOT NULL,           -- JSON: what the user asked for
    target TEXT,                     -- JSON: resolved MusicBrainz release / track
    status TEXT NOT NULL,
    reason TEXT,
    chosen TEXT,                     -- candidate id currently downloading
    state TEXT NOT NULL DEFAULT '{}',-- JSON: worker bookkeeping (progress, timestamps)
    result TEXT,                     -- JSON: verification outcome
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS candidates (
    id TEXT PRIMARY KEY,             -- j<job>-c<rank>
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    rank INTEGER NOT NULL,
    data TEXT NOT NULL,              -- JSON Candidate (with files)
    tried INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS candidates_job ON candidates(job_id);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

ACTIVE = ("downloading",)
OPEN = ("needs_decision", "downloading")


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    # ---- jobs
    def create_job(self, kind: str, request: dict, target: dict | None, status: str,
                   reason: str | None = None) -> int:
        now = time.time()
        with self._db() as db:
            cur = db.execute(
                "INSERT INTO jobs (kind, request, target, status, reason, created, updated) "
                "VALUES (?,?,?,?,?,?,?)",
                (kind, json.dumps(request), json.dumps(target) if target else None, status, reason, now, now))
            return cur.lastrowid

    def update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        for k in ("state", "result", "target"):
            if k in fields and not isinstance(fields[k], str) and fields[k] is not None:
                fields[k] = json.dumps(fields[k])
        fields["updated"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._db() as db:
            db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))

    def get_job(self, job_id: int) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job(r) if r else None

    def list_jobs(self, statuses: tuple[str, ...] | None = None, limit: int = 20) -> list[dict]:
        q, args = "SELECT * FROM jobs", []
        if statuses:
            q += f" WHERE status IN ({','.join('?' * len(statuses))})"
            args = list(statuses)
        q += " ORDER BY id DESC LIMIT ?"
        with self._db() as db:
            return [self._job(r) for r in db.execute(q, (*args, limit))]

    @staticmethod
    def _job(r: sqlite3.Row) -> dict:
        d = dict(r)
        for k in ("request", "target", "state", "result"):
            if d.get(k):
                d[k] = json.loads(d[k])
        return d

    # ---- candidates
    def add_candidates(self, job_id: int, cands: list[dict]) -> list[str]:
        ids = []
        with self._db() as db:
            for i, c in enumerate(cands, 1):
                cid = f"j{job_id}-c{i}"
                c["id"] = cid
                db.execute("INSERT INTO candidates (id, job_id, rank, data) VALUES (?,?,?,?)",
                           (cid, job_id, i, json.dumps(c)))
                ids.append(cid)
        return ids

    def get_candidate(self, cid: str) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT * FROM candidates WHERE id = ?", (cid,)).fetchone()
        if not r:
            return None
        d = json.loads(r["data"])
        d.update(id=r["id"], job_id=r["job_id"], rank=r["rank"], tried=bool(r["tried"]))
        return d

    def job_candidates(self, job_id: int) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT id FROM candidates WHERE job_id = ? ORDER BY rank", (job_id,)).fetchall()
        return [self.get_candidate(r["id"]) for r in rows]

    def mark_tried(self, cid: str) -> None:
        with self._db() as db:
            db.execute("UPDATE candidates SET tried = 1 WHERE id = ?", (cid,))

    # ---- kv
    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._db() as db:
            r = db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def set_kv(self, key: str, value: Any) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value)))
