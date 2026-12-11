"""Receipt journal (#208 D3): what the policy server decided about each RCPT.

Lives in its own database (``journal.db``) so that the policy server never
waits for the queue lock (U9). The policy server keeps verdicts in memory
(:class:`JournalBuffer`) and a background task writes them in batches; a
failed write is logged as ``journal_write_failed`` and the batch dropped —
it never changes or delays a verdict.

A second table, ``eod_records``, keeps the policy request of the
END-OF-MESSAGE stage (#208 D19, U37): by then Postfix has the queue ID even
for a message with a single recipient, and the shared ``instance`` carries it
over to the RCPT verdicts of the same transaction.

No subject and no message content are stored (U10).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import threading
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import astuple, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .schema import Migration, connect, migrate

log = logging.getLogger(__name__)

MIGRATIONS: list[Migration] = [
    (
        """
        CREATE TABLE IF NOT EXISTS rcpt_verdicts (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            ts             TIMESTAMP NOT NULL,
            instance       TEXT,
            queue_id       TEXT,
            client_address TEXT,
            client_name    TEXT,
            helo_name      TEXT,
            sender         TEXT,
            recipient      TEXT,
            ds_id          TEXT,
            mailbox        TEXT,
            verdict        TEXT NOT NULL CHECK(verdict IN ('ok','reject','defer')),
            reason         TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_verdicts_ts ON rcpt_verdicts(ts)",
        "CREATE INDEX IF NOT EXISTS idx_verdicts_recipient ON rcpt_verdicts(recipient)",
        "CREATE INDEX IF NOT EXISTS idx_verdicts_sender ON rcpt_verdicts(sender)",
        "CREATE INDEX IF NOT EXISTS idx_verdicts_ds ON rcpt_verdicts(ds_id, ts)",
        "CREATE INDEX IF NOT EXISTS idx_verdicts_queue_id ON rcpt_verdicts(queue_id)",
        "CREATE INDEX IF NOT EXISTS idx_verdicts_client ON rcpt_verdicts(client_address)",
        "CREATE INDEX IF NOT EXISTS idx_verdicts_instance ON rcpt_verdicts(instance)",
    ),
    # 2: END-OF-MESSAGE stage of the policy server (#208 U37).
    (
        """
        CREATE TABLE IF NOT EXISTS eod_records (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ts              TIMESTAMP NOT NULL,
            instance        TEXT,
            queue_id        TEXT,
            recipient_count INTEGER,
            size            INTEGER
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_eod_ts ON eod_records(ts)",
        "CREATE INDEX IF NOT EXISTS idx_eod_instance ON eod_records(instance)",
        "CREATE INDEX IF NOT EXISTS idx_eod_queue_id ON eod_records(queue_id)",
    ),
]

SCHEMA_VERSION = len(MIGRATIONS)


def utc_ts(dt: datetime | None = None) -> str:
    """The timestamp format of both databases: naive UTC, seconds."""
    dt = (dt or datetime.now(UTC)).astimezone(UTC)
    return dt.replace(tzinfo=None, microsecond=0).isoformat(sep=" ")


@dataclass(frozen=True)
class VerdictRecord:
    """One row of ``rcpt_verdicts`` (U10). Field order = column order."""

    ts: str
    instance: str | None
    queue_id: str | None
    client_address: str | None
    client_name: str | None
    helo_name: str | None
    sender: str | None
    recipient: str | None
    ds_id: str | None
    mailbox: str | None
    verdict: str  # ok | reject | defer
    reason: str | None


@dataclass(frozen=True)
class EodRecord:
    """One row of ``eod_records`` (U37): the END-OF-MESSAGE request of one
    SMTP transaction. Field order = column order."""

    ts: str
    instance: str | None
    queue_id: str | None
    recipient_count: int | None
    size: int | None


JournalRecord = VerdictRecord | EodRecord


def _insert(table: str, record_type: type) -> str:
    columns = [f.name for f in fields(record_type)]
    return (f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' * len(columns))})")


_INSERTS: dict[type, str] = {
    VerdictRecord: _insert("rcpt_verdicts", VerdictRecord),
    EodRecord: _insert("eod_records", EodRecord),
}


class Journal:
    """``journal.db`` connection: batch insert, prune. Not thread-safe by
    itself; :class:`JournalBuffer` serialises writes."""

    def __init__(self, path: str | Path, *, timeout: float = 30.0) -> None:
        self.path = Path(path)
        self._conn = connect(self.path, timeout=timeout)
        try:
            self.schema_version = migrate(self._conn, MIGRATIONS, name="journal.db")
        except BaseException:
            self._conn.close()
            raise

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def write(self, records: Sequence[JournalRecord]) -> None:
        """One transaction for the whole batch, whatever the record types."""
        if not records:
            return
        by_type: dict[type, list[tuple]] = {}
        for r in records:
            by_type.setdefault(type(r), []).append(astuple(r))
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for record_type, rows in by_type.items():
                self._conn.executemany(_INSERTS[record_type], rows)
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def prune(self, retention_days: int, *, now: datetime | None = None) -> dict[str, int]:
        cutoff = utc_ts((now or datetime.now(UTC)) - timedelta(days=retention_days))
        counts = {}
        for key, table in (("verdicts_deleted", "rcpt_verdicts"),
                           ("eod_records_deleted", "eod_records")):
            cur = self._conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
            counts[key] = cur.rowcount or 0
        return counts


@dataclass
class _Stats:
    written: int = 0
    dropped: int = 0
    failures: int = 0


@dataclass
class JournalBuffer:
    """In-memory buffer between the policy server and ``journal.db`` (U9).

    :meth:`record` is synchronous and O(1): the verdict path never awaits
    anything journal-related. :meth:`run` flushes every ``interval`` seconds
    or as soon as ``batch_size`` records wait; the SQLite write runs in a
    worker thread, so a stuck disk blocks only that thread. While a write
    hangs, at most ``max_pending`` records are kept; older ones are dropped
    and counted. Any failure → ``journal_write_failed`` and the batch is gone.
    """

    open_journal: Callable[[], Journal]
    interval: float = 1.0
    batch_size: int = 100
    max_pending: int = 10_000
    stats: _Stats = field(default_factory=_Stats)

    def __post_init__(self) -> None:
        self._pending: deque[JournalRecord] = deque()
        self._wakeup = asyncio.Event()
        self._journal: Journal | None = None
        self._write_lock = threading.Lock()

    def record(self, rec: JournalRecord) -> None:
        if len(self._pending) >= self.max_pending:
            self._pending.popleft()
            self.stats.dropped += 1
        self._pending.append(rec)
        if len(self._pending) >= self.batch_size:
            self._wakeup.set()

    @property
    def pending(self) -> int:
        return len(self._pending)

    async def run(self, stop: asyncio.Event) -> None:
        """Flush loop; returns after a final flush once ``stop`` is set.

        Opens (creates, migrates) ``journal.db`` right away, in the thread,
        so that ``doctor`` sees it after a start and a broken journal shows
        in the log before the first verdict."""
        try:
            await asyncio.to_thread(self._write, [])
        except Exception as exc:  # noqa: BLE001
            log.error("journal_write_failed",
                      extra={"dropped": 0, "err": f"{type(exc).__name__}: {exc}"})
            self._reset()
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wakeup.wait(), timeout=self.interval)
            self._wakeup.clear()
            await self.flush()
        await self.flush()

    async def flush(self) -> None:
        dropped, self.stats.dropped = self.stats.dropped, 0
        if dropped:
            log.error("journal_write_failed",
                      extra={"dropped": dropped, "err": "buffer full, write too slow"})
        if not self._pending:
            return
        batch = list(self._pending)
        self._pending.clear()
        try:
            await asyncio.to_thread(self._write, batch)
        except Exception as exc:  # noqa: BLE001 - a journal error never reaches the verdict
            self.stats.failures += 1
            log.error("journal_write_failed",
                      extra={"dropped": len(batch), "err": f"{type(exc).__name__}: {exc}"})
            self._reset()
        else:
            self.stats.written += len(batch)

    def _write(self, batch: Iterable[JournalRecord]) -> None:
        records = list(batch)
        with self._write_lock:
            if self._journal is None:
                self._journal = self.open_journal()
            if records:
                self._journal.write(records)

    def _reset(self, timeout: float = -1) -> None:
        """Reopen on the next write (the file may have been replaced).
        With ``timeout`` it gives up when a write thread still hangs."""
        if not self._write_lock.acquire(timeout=timeout):
            return
        try:
            if self._journal is not None:
                with contextlib.suppress(Exception):
                    self._journal.close()
                self._journal = None
        finally:
            self._write_lock.release()

    def close(self) -> None:
        self._reset(timeout=1.0)
