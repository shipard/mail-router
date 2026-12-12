import multiprocessing
import sqlite3
from pathlib import Path

import pytest

from mail_router import journal, queue
from mail_router.journal import Journal
from mail_router.models import Attempt
from mail_router.queue import Queue
from mail_router.schema import SchemaTooNew, connect, inspect, migrate

# The queue schema exactly as releases before #208 etapa 2 created it
# (executescript, no user_version).
V1_SCHEMA = """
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
);
CREATE INDEX IF NOT EXISTS idx_state_next_attempt ON queue(state, next_attempt_at);
CREATE UNIQUE INDEX IF NOT EXISTS unq_idempotency ON queue(idempotency_key);
CREATE INDEX IF NOT EXISTS idx_ds_id ON queue(ds_id);
"""


def _make_v1(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(V1_SCHEMA)
    conn.executemany(
        "INSERT INTO queue (state, received_at, sender_email, recipient_email, ds_id,"
        " mailbox, idempotency_key, raw_eml, attempt_count, last_error)"
        " VALUES (?, '2026-12-01 10:00:00', 'alice@example.com', ?, 'firma-xyz', ?, ?, ?, ?, ?)",
        [
            ("pending", "firma-xyz@shipard.email", None, "k1", b"eml-1", 0, None),
            ("dead_letter", "firma-xyz+faktury@shipard.email", "faktury", "k2", b"eml-2", 4,
             "HTTP 401"),
        ],
    )
    conn.commit()
    conn.close()


def _columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _tables(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def _version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def test_fresh_queue_gets_current_version(tmp_path: Path):
    q = Queue(tmp_path / "q.db")
    q.close()
    assert _version(tmp_path / "q.db") == queue.SCHEMA_VERSION == 3
    assert {"message_id", "size", "postfix_queue_id", "picked_at",
            "content_pruned_at"} <= _columns(tmp_path / "q.db", "queue")
    assert {"outcome", "target"} <= _columns(tmp_path / "q.db", "attempts")


def test_v1_queue_is_migrated_with_data_kept(tmp_path: Path):
    path = tmp_path / "q.db"
    _make_v1(path)
    assert _version(path) == 0

    q = Queue(path)
    items = list(q.iter_all())
    q.close()

    assert _version(path) == queue.SCHEMA_VERSION
    assert [(i.idempotency_key, i.state, i.raw_eml, i.attempt_count) for i in items] == [
        ("k1", "pending", b"eml-1", 0),
        ("k2", "dead_letter", b"eml-2", 4),
    ]
    assert items[1].mailbox == "faktury"
    assert items[1].last_error == "HTTP 401"
    for item in items:
        assert item.message_id is None
        assert item.size is None
        assert item.postfix_queue_id is None
        assert item.picked_at is None
        assert item.content_pruned_at is None


def test_second_open_changes_nothing(tmp_path: Path):
    path = tmp_path / "q.db"
    _make_v1(path)
    Queue(path).close()
    conn = sqlite3.connect(path)
    schema_before = conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    conn.close()
    Queue(path).close()
    conn = sqlite3.connect(path)
    schema_after = conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    conn.close()
    assert schema_before == schema_after
    assert _version(path) == queue.SCHEMA_VERSION


def _open_queue(path: str, barrier) -> None:  # runs in a child process
    barrier.wait()
    Queue(path).close()


def test_concurrent_open_from_two_processes(tmp_path: Path):
    path = tmp_path / "q.db"
    _make_v1(path)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(3)
    procs = [ctx.Process(target=_open_queue, args=(str(path), barrier)) for _ in range(3)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
    assert [p.exitcode for p in procs] == [0, 0, 0]
    assert _version(path) == queue.SCHEMA_VERSION
    q = Queue(path)
    assert len(list(q.iter_all())) == 2
    q.close()


def test_v2_queue_gets_attempt_target_with_history_kept(tmp_path: Path):
    """Version 3 (#208 U49) adds attempts.target; older attempts read as None."""
    path = tmp_path / "q.db"
    conn = connect(path)
    migrate(conn, queue.MIGRATIONS[:2], name="queue.db")
    conn.execute("INSERT INTO queue (sender_email, recipient_email, ds_id, idempotency_key,"
                 " raw_eml, state) VALUES ('a@x', 'firma-xyz@shipard.email', 'firma-xyz',"
                 " 'k1', x'00', 'delivered')")
    conn.execute("INSERT INTO attempts (queue_id, started_at, finished_at, status_code,"
                 " outcome) VALUES (1, '2026-12-01 10:00:00', '2026-12-01 10:00:01', 201,"
                 " 'delivered')")
    conn.commit()
    conn.close()
    assert _version(path) == 2

    q = Queue(path)
    [old] = q.attempts(1)
    q.mark_delivered(1, "1060", attempt=Attempt(
        started_at=old.started_at, finished_at=old.finished_at, outcome="delivered",
        status_code=201, target="legacy"))
    targets = [(a.status_code, a.target) for a in q.attempts(1)]
    q.close()
    assert _version(path) == 3
    assert targets == [(201, None), (201, "legacy")]


def test_newer_database_is_refused(tmp_path: Path):
    path = tmp_path / "q.db"
    Queue(path).close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(SchemaTooNew) as exc:
        Queue(path)
    assert exc.value.found == 99
    assert exc.value.known == queue.SCHEMA_VERSION


def test_journal_created_and_versioned(tmp_path: Path):
    path = tmp_path / "journal.db"
    Journal(path).close()
    assert _version(path) == journal.SCHEMA_VERSION == 2
    assert {"ts", "instance", "queue_id", "client_address", "verdict",
            "reason"} <= _columns(path, "rcpt_verdicts")
    assert _columns(path, "eod_records") == {
        "id", "ts", "instance", "queue_id", "recipient_count", "size"}


def test_journal_v1_is_migrated_with_verdicts_kept(tmp_path: Path):
    """journal.db of #208 etapa 2 (version 1) gets eod_records (U37)."""
    path = tmp_path / "journal.db"
    conn = sqlite3.connect(path)
    conn.isolation_level = None
    conn.execute("BEGIN")
    for statement in journal.MIGRATIONS[0]:
        conn.execute(statement)
    conn.execute(
        "INSERT INTO rcpt_verdicts (ts, instance, recipient, verdict)"
        " VALUES ('2026-12-01 10:00:00', 'i.1', 'firma-xyz@shipard.email', 'ok')")
    conn.execute("PRAGMA user_version=1")
    conn.execute("COMMIT")
    conn.close()
    assert "eod_records" not in _tables(path)

    j = Journal(path)
    try:
        assert j.schema_version == 2
        rows = j.conn.execute("SELECT instance, recipient, verdict FROM rcpt_verdicts").fetchall()
        assert [tuple(r) for r in rows] == [("i.1", "firma-xyz@shipard.email", "ok")]
        assert j.conn.execute("SELECT COUNT(*) FROM eod_records").fetchone()[0] == 0
    finally:
        j.close()
    assert _version(path) == 2


def test_journal_prune_covers_eod_records(tmp_path: Path):
    from datetime import UTC, datetime

    from mail_router.journal import EodRecord, VerdictRecord

    j = Journal(tmp_path / "journal.db")
    try:
        old, new = "2026-10-01 10:00:00", "2026-12-10 10:00:00"
        j.write([
            VerdictRecord(old, "i.1", None, None, None, None, None, "a@b.c", None, None,
                          "ok", None),
            EodRecord(old, "i.1", "4XyZ1q2w3e", 1, 100),
            EodRecord(new, "i.2", "5AbC1q2w3e", 2, 200),
        ])
        counts = j.prune(30, now=datetime(2026, 12, 11, tzinfo=UTC))
        assert counts == {"verdicts_deleted": 1, "eod_records_deleted": 1}
        assert [r[0] for r in j.conn.execute("SELECT instance FROM eod_records")] == ["i.2"]
    finally:
        j.close()


def test_inspect_never_creates_or_migrates(tmp_path: Path):
    missing = tmp_path / "missing.db"
    assert inspect(missing, known=2)["state"] == "missing"
    assert not missing.exists()

    path = tmp_path / "q.db"
    _make_v1(path)
    info = inspect(path, known=queue.SCHEMA_VERSION)
    assert (info["state"], info["version"]) == ("old", 0)
    assert _version(path) == 0

    Queue(path).close()
    assert inspect(path, known=queue.SCHEMA_VERSION)["state"] == "current"
    assert inspect(path, known=1)["state"] == "too_new"
