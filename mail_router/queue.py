from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .models import Attempt, QueueItem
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
    (
        # Delivery target of the attempt: shpd | legacy (#208 U49).
        "ALTER TABLE attempts ADD COLUMN target TEXT",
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


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(tzinfo=None, microsecond=0).isoformat(sep=" ")


def _row_to_attempt(row: sqlite3.Row) -> Attempt:
    return Attempt(
        started_at=_parse_ts(row["started_at"]) or _utcnow(),
        finished_at=_parse_ts(row["finished_at"]) or _utcnow(),
        outcome=row["outcome"],
        status_code=row["status_code"],
        error=row["error"],
        idempotent_replay=bool(row["idempotent_replay"]),
        target=row["target"],
    )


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


_ITEM_COLUMNS = (
    "id", "state", "received_at", "sender_email", "recipient_email", "ds_id", "mailbox",
    "idempotency_key", "raw_eml", "attempt_count", "next_attempt_at", "last_error",
    "delivered_at", "delivered_message_id", "dead_letter_reason", "message_id", "size",
    "postfix_queue_id", "picked_at", "content_pruned_at",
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

    @property
    def conn(self) -> sqlite3.Connection:
        """For read-only reports (``trace``, ``stats``) in the admin CLI."""
        return self._conn

    def enqueue(
        self,
        *,
        sender_email: str,
        recipient_email: str,
        ds_id: str,
        mailbox: str | None,
        idempotency_key: str,
        raw_eml: bytes,
        message_id: str | None = None,
        postfix_queue_id: str | None = None,
    ) -> tuple[int, bool]:
        """Insert a new row; return (id, created). If idempotency_key already
        exists the existing row id is returned with created=False.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO queue
                    (state, received_at, sender_email, recipient_email,
                     ds_id, mailbox, idempotency_key, raw_eml,
                     message_id, size, postfix_queue_id)
                VALUES ('pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    message_id,
                    len(raw_eml),
                    postfix_queue_id,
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
                    f"UPDATE queue SET state='in_flight', picked_at=? WHERE id IN ({placeholders})",
                    [now, *ids],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return [_row_to_item(r) for r in rows]

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _insert_attempt(conn: sqlite3.Connection, item_id: int, attempt: Attempt | None) -> None:
        """Same transaction as the state change (#208 U11)."""
        if attempt is None:
            return
        conn.execute(
            """
            INSERT INTO attempts (queue_id, started_at, finished_at, status_code,
                                  outcome, error, idempotent_replay, target)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (item_id, _ts(attempt.started_at), _ts(attempt.finished_at),
             attempt.status_code, attempt.outcome, attempt.error,
             int(attempt.idempotent_replay), attempt.target),
        )

    def mark_delivered(
        self, item_id: int, delivered_message_id: str | None, *, attempt: Attempt | None = None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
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
            self._insert_attempt(conn, item_id, attempt)

    def mark_retry(
        self,
        item_id: int,
        *,
        attempt_count: int,
        next_attempt_at: datetime,
        last_error: str,
        attempt: Attempt | None = None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE queue
                SET state='pending',
                    attempt_count=?,
                    next_attempt_at=?,
                    last_error=?
                WHERE id=?
                """,
                (attempt_count, _ts(next_attempt_at), last_error, item_id),
            )
            self._insert_attempt(conn, item_id, attempt)

    def mark_dead_letter(self, item_id: int, reason: str, *, attempt: Attempt | None = None) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE queue
                SET state='dead_letter',
                    dead_letter_reason=?,
                    last_error=?
                WHERE id=?
                """,
                (reason, reason, item_id),
            )
            self._insert_attempt(conn, item_id, attempt)

    def requeue_in_flight(self) -> int:
        """On worker startup, anything stuck in `in_flight` means the previous
        worker crashed mid-delivery. Put it back to pending so it retries and
        close the interrupted attempt as ``retry`` / ``worker restart``.
        Idempotent; returns the number of rows touched."""
        now = _utcnow().isoformat(sep=" ")
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO attempts (queue_id, started_at, finished_at, outcome, error)
                SELECT id, picked_at, ?, 'retry', 'worker restart'
                FROM queue WHERE state='in_flight' AND picked_at IS NOT NULL
                """,
                (now,),
            )
            cur = conn.execute(
                "UPDATE queue SET state='pending', next_attempt_at=NULL, picked_at=NULL"
                " WHERE state='in_flight'"
            )
            return cur.rowcount or 0

    def attempts(self, item_id: int) -> list[Attempt]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM attempts WHERE queue_id=? ORDER BY id", (item_id,)
            ).fetchall()
        return [_row_to_attempt(r) for r in rows]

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

        ``in_flight_stale`` — in_flight items picked up by a worker more
        than ``stale_after`` seconds ago (``picked_at``). A delivery normally
        stays in flight for at most ``http_timeout``. Rows picked up before
        schema version 2 have no ``picked_at``; for them the due time is an
        upper bound.
        """
        now = _utcnow()
        with self._lock:
            pending = self._conn.execute(
                "SELECT MIN(received_at) AS t FROM queue WHERE state='pending'"
            ).fetchone()
            in_flight = self._conn.execute(
                "SELECT received_at, next_attempt_at, picked_at FROM queue"
                " WHERE state='in_flight'"
            ).fetchall()
        oldest = _parse_ts(pending["t"]) if pending else None
        stale = 0
        for row in in_flight:
            due = (_parse_ts(row["picked_at"]) or _parse_ts(row["next_attempt_at"])
                   or _parse_ts(row["received_at"]))
            if due is not None and (now - due).total_seconds() > stale_after:
                stale += 1
        return {
            "oldest_pending_age": int((now - oldest).total_seconds()) if oldest else None,
            "in_flight_stale": stale,
        }

    def list_items(
        self,
        *,
        state: str | None = None,
        ds_id: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[QueueItem]:
        """Newest first. ``raw_eml`` is not loaded (empty bytes)."""
        where, params = ["1=1"], []
        if state:
            where.append("state=?")
            params.append(state)
        if ds_id:
            where.append("ds_id=?")
            params.append(ds_id)
        if since:
            where.append("received_at >= ?")
            params.append(_ts(since))
        columns = ", ".join(
            "X'' AS raw_eml" if c == "raw_eml" else c for c in _ITEM_COLUMNS
        )
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {columns} FROM queue WHERE {' AND '.join(where)}"
                " ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [_row_to_item(r) for r in rows]

    def list_dead_letters(self, limit: int = 50) -> list[QueueItem]:
        return self.list_items(state="dead_letter", limit=limit)

    def dead_letter_ids(self, ds_id: str) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM queue WHERE state='dead_letter' AND ds_id=? ORDER BY id",
                (ds_id,),
            ).fetchall()
        return [r["id"] for r in rows]

    def retry_dead_letters(self, ids: list[int]) -> list[int]:
        """Dead letter → pending with a clean slate (attempt history stays).
        Rows not in ``dead_letter`` are skipped; returns the ids changed."""
        done = []
        with self._transaction() as conn:
            for item_id in ids:
                cur = conn.execute(
                    """
                    UPDATE queue
                    SET state='pending', attempt_count=0, next_attempt_at=NULL,
                        last_error=NULL, dead_letter_reason=NULL, picked_at=NULL
                    WHERE id=? AND state='dead_letter'
                    """,
                    (item_id,),
                )
                if cur.rowcount:
                    done.append(item_id)
        return done

    def drop_dead_letters(self, ids: list[int]) -> list[QueueItem]:
        """Delete dead letters (attempts with them); returns what was deleted
        (without content). Rows in any other state are skipped."""
        dropped = []
        with self._transaction() as conn:
            for item_id in ids:
                row = conn.execute(
                    "SELECT * FROM queue WHERE id=? AND state='dead_letter'", (item_id,)
                ).fetchone()
                if row is None:
                    continue
                conn.execute("DELETE FROM queue WHERE id=?", (item_id,))
                item = _row_to_item(row)
                item.raw_eml = b""
                dropped.append(item)
        return dropped

    def prune(self, *, content_days: int, retention_days: int,
              now: datetime | None = None) -> dict[str, int]:
        """Daily clean-up (#208 U8), two levels:

        * content: delivered more than ``content_days`` ago → ``raw_eml``
          emptied, ``content_pruned_at`` set; the row stays;
        * metadata: delivered more than ``retention_days`` ago → row deleted,
          its attempts with it (``ON DELETE CASCADE``).

        ``pending``, ``in_flight`` and ``dead_letter`` rows are never touched:
        a dead letter keeps content and history until the administrator
        resolves it (``queue retry`` / ``queue drop``).
        """
        now = now or _utcnow()
        content_cutoff = _ts(now - timedelta(days=content_days))
        retention_cutoff = _ts(now - timedelta(days=retention_days))
        with self._transaction() as conn:
            content = conn.execute(
                """
                UPDATE queue SET raw_eml=X'', content_pruned_at=?
                WHERE state='delivered' AND delivered_at < ? AND content_pruned_at IS NULL
                """,
                (_ts(now), content_cutoff),
            ).rowcount or 0
            attempts = conn.execute(
                """
                SELECT COUNT(*) FROM attempts WHERE queue_id IN
                    (SELECT id FROM queue WHERE state='delivered' AND delivered_at < ?)
                """,
                (retention_cutoff,),
            ).fetchone()[0]
            rows = conn.execute(
                "DELETE FROM queue WHERE state='delivered' AND delivered_at < ?",
                (retention_cutoff,),
            ).rowcount or 0
        return {"content_pruned": content, "rows_deleted": rows, "attempts_deleted": attempts}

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
