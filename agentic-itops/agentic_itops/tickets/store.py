"""Ticket workflow state (status/owner/notes) in SQLite on the App Service /home share.

Single-instance prototype store; tickets themselves are re-derived, never stored.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import Lock

STATUSES = ("new", "in_progress", "done", "dismissed")
SCHEMA = """
CREATE TABLE IF NOT EXISTS ticket_state (
  ticket_id TEXT PRIMARY KEY, status TEXT NOT NULL, owner TEXT,
  updated_at_utc TEXT NOT NULL, updated_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_note (
  note_id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL,
  at_utc TEXT NOT NULL, by_oid TEXT NOT NULL, text TEXT NOT NULL);
"""


class TicketStore:
    def __init__(self, path: str):
        self.path = path
        self.lock = Lock()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._memory = sqlite3.connect(path, check_same_thread=False) if path == ":memory:" else None
        with self._connect() as db:
            db.executescript(SCHEMA)

    def _connect(self):
        return self._memory or sqlite3.connect(self.path, timeout=10)

    def states(self) -> dict[str, dict]:
        with self.lock, self._connect() as db:
            rows = db.execute("SELECT ticket_id,status,owner,updated_at_utc,updated_by FROM ticket_state")
            return {r[0]: {"status": r[1], "owner": r[2], "updated_at_utc": r[3], "updated_by": r[4]}
                    for r in rows}

    def notes(self, ticket_id: str) -> list[dict]:
        with self.lock, self._connect() as db:
            rows = db.execute("SELECT at_utc,by_oid,text FROM ticket_note WHERE ticket_id=? ORDER BY note_id",
                              (ticket_id,))
            return [{"at_utc": r[0], "by": r[1], "text": r[2]} for r in rows]

    def update(self, ticket_id: str, actor: str, status: str, owner: str | None, note: str | None):
        if status not in STATUSES:
            raise ValueError("unknown status")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock, self._connect() as db:
            db.execute("INSERT INTO ticket_state VALUES (?,?,?,?,?) ON CONFLICT(ticket_id) DO UPDATE SET "
                       "status=excluded.status, owner=excluded.owner, updated_at_utc=excluded.updated_at_utc, "
                       "updated_by=excluded.updated_by", (ticket_id, status, owner or None, now, actor))
            if note:
                db.execute("INSERT INTO ticket_note (ticket_id,at_utc,by_oid,text) VALUES (?,?,?,?)",
                           (ticket_id, now, actor, note[:2000]))
