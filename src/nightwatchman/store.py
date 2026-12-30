"""Incidents in SQLite: one row per kind of error, plus an append-only trail of everything that happened to it.

open -> working -> in_review -> pr_open -> watching -> done     (pull request mode)
                             -> approved -> shipping -> watching (auto mode)
needs_human, dormant (not a bug, or healed by itself; wakes if it returns) and ignored end the line.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

STATES = ("open", "working", "in_review", "pr_open", "approved", "shipping", "watching", "done", "needs_human",
          "dormant", "ignored")
MAX_REOPENS = 3          # an error that keeps coming back after fixes goes to a person, not round again

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE NOT NULL,
  source TEXT NOT NULL, message TEXT NOT NULL, evidence TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 1, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', note TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT,
  feedback TEXT NOT NULL DEFAULT '', report TEXT NOT NULL DEFAULT '{}',
  branch TEXT, base_sha TEXT, fix_sha TEXT, pr_url TEXT,
  shipped_sha TEXT, shipped_base TEXT, shipped_at TEXT, recurred_at TEXT);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, incident_id INTEGER, event TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now() -> datetime:
    return datetime.now(UTC)


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def record(self, fingerprint: str, source: str, message: str, evidence: str, at: datetime) -> int:
        """One sighting of an error. Returns the incident's id."""
        row = self.db.execute("SELECT * FROM incidents WHERE fingerprint=?", (fingerprint,)).fetchone()
        t = at.isoformat()
        if row is None:
            cur = self.db.execute(
                "INSERT INTO incidents (fingerprint, source, message, evidence, first_seen, last_seen) VALUES (?,?,?,?,?,?)",
                (fingerprint, source, message[:500], evidence[-12000:], t, t))
            self.db.commit()
            self.event(cur.lastrowid, "seen", source=source, message=message[:200])
            return cur.lastrowid
        iid, status = row["id"], row["status"]
        self.update(iid, count=row["count"] + 1, last_seen=max(row["last_seen"], t), evidence=evidence[-12000:])
        if status == "watching":
            self.update(iid, recurred_at=max(row["recurred_at"] or "", t))
        elif status in ("done", "dormant"):
            again = self.db.execute("SELECT count(*) FROM events WHERE incident_id=? AND event='reopened'", (iid,)).fetchone()[0]
            self.event(iid, "reopened", was=status)
            if again >= MAX_REOPENS:
                self.set(iid, "needs_human", f"came back {again + 1} times after it was closed")
            else:
                self.set(iid, "open", f"came back after it was {status}", attempts=0, next_try_at=None, recurred_at=None)
        return iid

    def set(self, iid: int, status: str, note: str = "", **fields) -> None:
        if status not in STATES:
            raise ValueError(f"unknown status {status!r}")
        self.update(iid, status=status, note=note[:1000], **fields)
        self.event(iid, f"status:{status}", note=note[:500])

    def update(self, iid: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE incidents SET {cols} WHERE id=?", (*fields.values(), iid))
        self.db.commit()

    def event(self, iid: int | None, name: str, **detail) -> None:
        self.db.execute("INSERT INTO events (at, incident_id, event, detail) VALUES (?,?,?,?)",
                        (now().isoformat(), iid, name, json.dumps(detail, ensure_ascii=False)))
        self.db.commit()

    def get(self, iid: int) -> dict | None:
        row = self.db.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone()
        return self._dict(row) if row else None

    def all(self, status: str | None = None) -> list[dict]:
        q = "SELECT * FROM incidents" + (" WHERE status=?" if status else "") + " ORDER BY id"
        return [self._dict(r) for r in self.db.execute(q, (status,) if status else ())]

    @staticmethod
    def _dict(row) -> dict:
        return {**dict(row), "report": json.loads(row["report"])}

    def events(self, iid: int) -> list[dict]:
        rows = self.db.execute("SELECT at, event, detail FROM events WHERE incident_id=? ORDER BY id", (iid,))
        return [{"at": r["at"], "event": r["event"], **json.loads(r["detail"])} for r in rows]

    def count_since(self, event: str, since: datetime) -> int:
        return self.db.execute("SELECT count(*) FROM events WHERE event=? AND at>=?", (event, since.isoformat())).fetchone()[0]

    def meta(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.db.commit()
