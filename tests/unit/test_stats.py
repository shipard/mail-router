"""Counts for the hosting report (#208 U24, ``shipard:docs/hosting.md`` §5.3a)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_router.journal import Journal, VerdictRecord, utc_ts
from mail_router.models import Attempt
from mail_router.queue import Queue
from mail_router.stats import daily_counts, report_counts

#: Shortly after midnight UTC — the window edge is the interesting part.
NOW = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)


def verdict(ts: datetime, verdict: str = "ok", reason: str | None = None,
            ds_id: str | None = "firma-xyz") -> VerdictRecord:
    return VerdictRecord(
        ts=utc_ts(ts), instance="i1", queue_id=None, client_address="192.0.2.10",
        client_name="mx.example.org", helo_name="mx.example.org", sender="alice@example.org",
        recipient=f"{ds_id or 'x'}@shipard.email", ds_id=ds_id, mailbox=None,
        verdict=verdict, reason=reason,
    )


@pytest.fixture
def stores(tmp_path: Path):
    q = Queue(tmp_path / "queue.db")
    j = Journal(tmp_path / "journal.db")
    yield q, j
    j.close()
    q.close()


def enqueue(q: Queue, key: str, received: datetime, ds: str = "firma-xyz") -> int:
    item_id, _ = q.enqueue(sender_email="alice@example.org", recipient_email=f"{ds}@shipard.email",
                           ds_id=ds, mailbox=None, idempotency_key=key, raw_eml=b"eml",
                           message_id=f"<{key}@example.org>")
    q._conn.execute("UPDATE queue SET received_at=? WHERE id=?", (utc_ts(received), item_id))
    return item_id


def attempt(outcome: str) -> Attempt:
    return Attempt(started_at=NOW, finished_at=NOW, outcome=outcome, status_code=201)


def test_refusal_never_carries_the_foreign_key(stores):
    q, j = stores
    j.write([
        verdict(NOW, "reject", "unknown_data_source", ds_id="cizi-klic-z-adresy"),
        verdict(NOW, "reject", "unknown_data_source", ds_id="jiny-cizi-klic"),
        verdict(NOW, "reject", "unknown_domain", ds_id=None),
        verdict(NOW, "defer", "error", ds_id=None),
    ])
    counts = report_counts(q.conn, j.conn, now=NOW)
    assert counts["dataSources"] == []
    assert counts["refusals"] == [
        {"day": "2026-12-11", "verdict": "defer", "reason": "error", "count": 1},
        {"day": "2026-12-11", "verdict": "reject", "reason": "unknown_data_source", "count": 2},
        {"day": "2026-12-11", "verdict": "reject", "reason": "unknown_domain", "count": 1},
    ]
    assert "cizi" not in repr(counts)


def test_window_is_seven_utc_days(stores):
    q, j = stores
    j.write([
        verdict(datetime(2026, 12, 5, 0, 0, tzinfo=UTC)),       # first day of the window
        verdict(datetime(2026, 12, 4, 23, 59, tzinfo=UTC)),     # one second before
        # 01:00 in Prague on 11th, still the 10th in UTC
        verdict(datetime(2026, 12, 10, 23, 59, tzinfo=UTC)),
    ])
    counts = report_counts(q.conn, j.conn, now=NOW)
    assert counts["window"] == {"from": "2026-12-05", "to": "2026-12-11"}
    assert [(r["day"], r["accepted"]) for r in counts["dataSources"]] == [
        ("2026-12-05", 1), ("2026-12-10", 1),
    ]


def test_zero_rows_are_not_sent(stores):
    q, j = stores
    enqueue(q, "k1", NOW)  # pending: neither delivered nor dead letter
    counts = report_counts(q.conn, j.conn, now=NOW)
    assert counts == {"window": {"from": "2026-12-05", "to": "2026-12-11"},
                      "dataSources": [], "refusals": []}


def test_dead_letter_delivered_later_counts_as_delivered(stores):
    q, j = stores
    received = NOW - timedelta(days=2)
    j.write([verdict(received), verdict(received)])
    first = enqueue(q, "k1", received)
    second = enqueue(q, "k2", received)
    q.dequeue_batch(2)
    q.mark_dead_letter(first, "http 500", attempt=attempt("dead_letter"))
    q.mark_dead_letter(second, "http 500", attempt=attempt("dead_letter"))
    q.retry_dead_letters([first])  # administrator retried it, the worker delivered it today
    q.dequeue_batch(1)
    q.mark_delivered(first, "M", attempt=attempt("delivered"))

    counts = report_counts(q.conn, j.conn, now=NOW)
    assert counts["dataSources"] == [
        {"day": "2026-12-09", "key": "firma-xyz", "accepted": 2, "delivered": 1,
         "deadLetter": 1},
    ]


def test_daily_counts_unchanged(stores):
    """The shell view still carries the rejected key (it stays on the router)."""
    q, j = stores
    j.write([verdict(NOW), verdict(NOW, "reject", "unknown_data_source", ds_id="neznamy"),
             verdict(NOW, "defer", "error", ds_id=None)])
    rows = {r["ds_id"]: r for r in daily_counts(q.conn, j.conn, days=7, now=NOW)}
    assert rows["firma-xyz"]["ok"] == 1
    assert rows["neznamy"]["reject"] == 1
    assert None not in rows  # defer is not a column of the shell view


def test_legacy_deliveries_count_under_the_data_source_key(stores):
    """#208 U50: the report format does not change — a delivery to the old
    Shipard counts under its lookup key like any other."""
    q, j = stores
    j.write([verdict(NOW, ds_id="stara-firma"), verdict(NOW)])
    legacy = enqueue(q, "k-legacy", NOW, ds="stara-firma")
    shpd = enqueue(q, "k-shpd", NOW)
    q.dequeue_batch(10)
    q.mark_delivered(legacy, "1060", attempt=Attempt(
        started_at=NOW, finished_at=NOW, outcome="delivered", status_code=201, target="legacy"))
    q.mark_delivered(shpd, "MSG-1", attempt=attempt("delivered"))
    counts = report_counts(q.conn, j.conn, now=NOW)
    by_key = {r["key"]: r for r in counts["dataSources"]}
    assert set(by_key) == {"firma-xyz", "stara-firma"}
    assert by_key["stara-firma"]["accepted"] == by_key["stara-firma"]["delivered"] == 1
