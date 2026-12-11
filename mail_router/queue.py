from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .models import QueueItem
from .schema import Migration, connect, migrate

log = logging.getLogger(__name__)

#: Version 1 = the schema before versioning (``IF NOT EXISTS``: a no-op on a
#: database created by an older release). Version 2 = #208 U11: metadata
#: columns and the history of delivery attempts.
MIGRATIONS: list[Migration] = [
    (
        """
        CREATE TABLE IF NOT EXISTS queue (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            state                TEXT    NOT NULL DEFAULT 'pending'
                                      CHECK(state IN ('pending','in_flight','delivered','dead_letter')),
            received_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            sender_email         TEXT    NOT NULL,
            recipient_email      TEXT    NOT NULL,
            ds_id                TEXT    NOT NULL,
            mailbox              TEXT,
            idempotency_key      TEXT    NOT NULL,
            raw_eml              BLOB    NOT NULL,
            attempt_count        INTEGER NOT NULL DEFAULT 0,
            next_attempt_at      TIMESTAMP,
            last_error           TEXT,
            delivered_at         TIMESTAMP,
            delivered_message_id TEXT,
            dead_letter_reason   TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_state_next_attempt ON queue(state, next_attempt_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS unq_idempotency ON queue(idempotency_key)",
        "CREATE INDEX IF NOT EXISTS idx_ds_id ON queue(ds_id)",
    ),
    (
        "ALTER TABLE queue ADD COLUMN message_id TEXT",
        "ALTER TABLE queue ADD COLUMN size INTEGER",
        "ALTER TABLE queue ADD COLUMN postfix_queue_id TEXT",
        "ALTER TABLE queue ADD COLUMN picked_at TIMESTAMP",
        "ALTER TABLE queue ADD COLUMN content_pruned_at TIMESTAMP",
        "CREATE INDEX idx_queue_received ON queue(received_at)",
        "CREATE INDEX idx_queue_sender ON queue(sender_email)",
        "CREATE INDEX idx_queue_recipient ON queue(recipient_email)",
        "CREATE INDEX idx_queue_message_id ON queue(message_id)",
        "CREATE INDEX idx_queue_postfix_qid ON queue(postfix_queue_id)",
        """
        CREATE TABLE attempts (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            queue_id          INTEGER NOT NULL REFERENCES queue(id) ON DELETE CASCADE,
            started_at        TIMESTAMP NOT NULL,
            finished_at       TIMESTAMP NOT NULL,
            status_code       INTEGER,
            outcome           TEXT NOT NULL
                                  CHECK(outcome IN ('delivered','retry','dead_letter')),
            error             TEXT,
            idempotent_replay INTEGER NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX idx_attempts_queue ON attempts(queue_id)",
        "CREATE INDEX idx_attempts_finished ON attempts(finished_at)",
    ),
]

SCHEMA_VERSION = len(MIGRATIONS)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _parse_ts(value: str | None) -> datetime | None:
    if value is None:
        return None
    # sqlite stores "YYYY-MM-DD HH:MM:SS" (no tz). Interpret as UTC.
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _row_to_item(row: sqlite3.Row) -> QueueItem:
    return QueueItem(
        id=row["id"],
        state=row["state"],
        received_at=_parse_ts(row["received_at"]) or _utcnow(),
        sender_email=row["sender_email"],
        recipient_email=row["recipient_email"],
        ds_id=row["ds_id"],
        mailbox=row["mailbox"],
        idempotency_key=row["idempotency_key"],
        raw_eml=row["raw_eml"],
        attempt_count=row["attempt_count"],
        next_attempt_at=_parse_ts(row["next_attempt_at"]),
        last_error=row["last_error"],
        delivered_at=_parse_ts(row["delivered_at"]),
        delivered_message_id=row["delivered_message_id"],
        dead_letter_reason=row["dead_letter_reason"],
        message_id=row["message_id"],
        size=row["size"],
        postfix_queue_id=row["postfix_queue_id"],
        picked_at=_parse_ts(row["picked_at"]),
        content_pruned_at=_parse_ts(row["content_pruned_at"]),
    )


class Queue:
    """SQLite-backed persistent queue.

    Thread-safe within a process via an internal lock; safe across processes
    via SQLite WAL + `BEGIN IMMEDIATE` on mutating transactions. Connection is
    shared (sqlite3 module is thread-safe when `check_same_thread=False`).
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._conn = connect(self._path)
        try:
            self.schema_version = migrate(self._conn, MIGRATIONS, name="queue.db")
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def enqueue(
        self,
        *,
        sender_email: str,
        recipient_email: str,
        ds_id: str,
        mailbox: str | None,
        idempotency_key: str,
        raw_eml: bytes,
    ) -> tuple[int, bool]:
        """Insert a new row; return (id, created). If idempotency_key already
        exists the existing row id is returned with created=False.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO queue
                    (state, received_at, sender_email, recipient_email,
                     ds_id, mailbox, idempotency_key, raw_eml)
                VALUES ('pending', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    _utcnow().isoformat(sep=" "),
                    sender_email,
                    recipient_email,
                    ds_id,
                    mailbox,
                    idempotency_key,
                    raw_eml,
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid or 0), True
            row = self._conn.execute(
                "SELECT id FROM queue WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            return int(row["id"]), False

    def dequeue_batch(self, limit: int) -> list[QueueItem]:
        """Atomically pick up to `limit` due pending items and move them to
        in_flight. Returned items are snapshots from *before* the transition
        (state still `pending` in memory)."""
        now = _utcnow().isoformat(sep=" ")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT * FROM queue
                    WHERE state='pending'
                      AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                    ORDER BY received_at
                    LIMIT ?
                    """,
                    (now, limit),
                ).fetchall()
                if not rows:
                    self._conn.execute("COMMIT")
                    return []
                ids = [row["id"] for row in rows]
                placeholders = ",".join("?" * len(ids))
                self._conn.execute(
                    f"UPDATE queue SET state='in_flight' WHERE id IN ({placeholders})",
                    ids,
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return [_row_to_item(r) for r in rows]

    def mark_delivered(self, item_id: int, delivered_message_id: str | None) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE queue
                SET state='delivered',
                    delivered_at=?,
                    delivered_message_id=?,
                    last_error=NULL
                WHERE id=?
                """,
                (_utcnow().isoformat(sep=" "), delivered_message_id, item_id),
            )

    def mark_retry(
        self,
        item_id: int,
        *,
        attempt_count: int,
        next_attempt_at: datetime,
        last_error: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE queue
                SET state='pending',
                    attempt_count=?,
                    next_attempt_at=?,
                    last_error=?
                WHERE id=?
                """,
                (
                    attempt_count,
                    next_attempt_at.astimezone(UTC).replace(tzinfo=None).isoformat(sep=" "),
                    last_error,
                    item_id,
                ),
            )

    def mark_dead_letter(self, item_id: int, reason: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE queue
                SET state='dead_letter',
                    dead_letter_reason=?,
                    last_error=?
                WHERE id=?
                """,
                (reason, reason, item_id),
            )

    def requeue_in_flight(self) -> int:
        """On worker startup, anything stuck in `in_flight` means the previous
        worker crashed mid-delivery. Put it back to pending so it retries.
        Idempotent; returns the number of rows touched."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE queue SET state='pending', next_attempt_at=NULL WHERE state='in_flight'"
            )
            return cur.rowcount or 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM queue GROUP BY state"
            ).fetchall()
        return {row["state"]: row["n"] for row in rows}

    def health(self, stale_after: int = 60) -> dict[str, object]:
        """Read-only indicators for ``stats`` / ``status``.

        ``oldest_pending_age`` — seconds since the oldest pending item was
        received (None when nothing waits).

        ``in_flight_stale`` — in_flight items that became due more than
        ``stale_after`` seconds ago. The queue has no "picked up at" column,
        so the due time (``next_attempt_at``, or ``received_at`` for the first
        attempt) is used: an upper bound of the time spent in flight. A
        delivery normally stays in flight for at most ``http_timeout``.
        """
        now = _utcnow()
        with self._lock:
            pending = self._conn.execute(
                "SELECT MIN(received_at) AS t FROM queue WHERE state='pending'"
            ).fetchone()
            in_flight = self._conn.execute(
                "SELECT received_at, next_attempt_at FROM queue WHERE state='in_flight'"
            ).fetchall()
        oldest = _parse_ts(pending["t"]) if pending else None
        stale = 0
        for row in in_flight:
            due = _parse_ts(row["next_attempt_at"]) or _parse_ts(row["received_at"])
            if due is not None and (now - due).total_seconds() > stale_after:
                stale += 1
        return {
            "oldest_pending_age": int((now - oldest).total_seconds()) if oldest else None,
            "in_flight_stale": stale,
        }

    def list_dead_letters(self, limit: int = 50) -> list[QueueItem]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM queue WHERE state='dead_letter' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_item(r) for r in rows]

    def prune_delivered(self, days: int) -> int:
        cutoff = _utcnow() - timedelta(days=days)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM queue WHERE state='delivered' AND delivered_at < ?",
                (cutoff.isoformat(sep=" "),),
            )
            return cur.rowcount or 0

    def get(self, item_id: int) -> QueueItem | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM queue WHERE id=?", (item_id,)
            ).fetchone()
        return _row_to_item(row) if row else None

    def iter_all(self) -> Iterable[QueueItem]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM queue ORDER BY id").fetchall()
        for row in rows:
            yield _row_to_item(row)
