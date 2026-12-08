"""Work OS calls that must not be lost (handoffs and FAQ answer reports), kept in SQLite next to
the ticket store and retried with backoff for 24 hours. One row per (kind, channel, message): a newer
call for the same message replaces the older one (Work OS is idempotent on channel and message)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

KEEP_SECONDS = 24 * 3600
FIRST_RETRY = 30.0
MAX_RETRY = 30 * 60.0


@dataclass(frozen=True)
class Pending:
    id: int
    kind: str  # "doubt" or "faq_answer"
    payload: dict
    attempts: int


class HandoffQueue:
    def __init__(self, directory: Path, clock=time.time):
        self.path = Path(directory) / "workos_queue.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        with self._connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS pending (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL, channel_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, next_at REAL NOT NULL,
                    UNIQUE(kind, channel_id, message_id));
            """)

    @contextmanager
    def _connect(self):
        with self._lock:
            db = sqlite3.connect(self.path, timeout=10)
            try:
                with db:
                    yield db
            finally:
                db.close()

    def put(self, kind: str, payload: dict) -> None:
        now = self.clock()
        with self._connect() as db:
            db.execute(
                """INSERT INTO pending (kind, channel_id, message_id, payload, created_at, next_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, channel_id, message_id) DO UPDATE SET payload=excluded.payload""",
                (
                    kind,
                    str(payload.get("channel_id")),
                    str(payload.get("message_id")),
                    json.dumps(payload),
                    now,
                    now + FIRST_RETRY,
                ),
            )

    def due(self, limit: int = 20) -> list[Pending]:
        """Rows whose retry time has come; rows older than 24 h are dropped first."""
        now = self.clock()
        with self._connect() as db:
            db.execute("DELETE FROM pending WHERE created_at < ?", (now - KEEP_SECONDS,))
            rows = db.execute(
                "SELECT id, kind, payload, attempts FROM pending WHERE next_at <= ?"
                " ORDER BY id LIMIT ?",
                (now, limit),
            ).fetchall()
        return [Pending(r[0], r[1], json.loads(r[2]), r[3]) for r in rows]

    def done(self, item: Pending) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM pending WHERE id = ?", (item.id,))

    def retry(self, item: Pending) -> None:
        wait = min(MAX_RETRY, FIRST_RETRY * 2 ** (item.attempts + 1))
        with self._connect() as db:
            db.execute(
                "UPDATE pending SET attempts = attempts + 1, next_at = ? WHERE id = ?",
                (self.clock() + wait, item.id),
            )

    def count(self) -> int:
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
