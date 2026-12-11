import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_router.models import Attempt
from mail_router.queue import Queue


@pytest.fixture
def queue(tmp_path: Path) -> Queue:
    return Queue(tmp_path / "q.db")


def _enq(queue: Queue, key: str = "k1", ds: str = "firma-xyz") -> int:
    item_id, _ = queue.enqueue(
        sender_email="alice@example.com",
        recipient_email=f"{ds}@shipard.email",
        ds_id=ds,
        mailbox=None,
        idempotency_key=key,
        raw_eml=b"From: x\r\n\r\nbody",
    )
    return item_id


def test_enqueue_creates_row(queue: Queue):
    item_id, created = queue.enqueue(
        sender_email="a@x", recipient_email="b@y", ds_id="ds1",
        mailbox=None, idempotency_key="k", raw_eml=b"x",
    )
    assert created is True
    assert item_id > 0


def test_enqueue_idempotent(queue: Queue):
    id1, c1 = queue.enqueue(
        sender_email="a@x", recipient_email="b@y", ds_id="ds1",
        mailbox=None, idempotency_key="same", raw_eml=b"x",
    )
    id2, c2 = queue.enqueue(
        sender_email="a@x", recipient_email="b@y", ds_id="ds1",
        mailbox=None, idempotency_key="same", raw_eml=b"y",
    )
    assert c1 is True
    assert c2 is False
    assert id1 == id2


def test_dequeue_batch_moves_to_in_flight(queue: Queue):
    _enq(queue, "a")
    _enq(queue, "b")
    batch = queue.dequeue_batch(10)
    assert len(batch) == 2
    # Subsequent dequeue finds nothing — they're in_flight.
    assert queue.dequeue_batch(10) == []


def test_dequeue_respects_next_attempt_at(queue: Queue):
    item_id = _enq(queue, "k")
    # Move to in_flight then simulate retry scheduled in future.
    queue.dequeue_batch(10)
    queue.mark_retry(
        item_id, attempt_count=1,
        next_attempt_at=datetime.now(UTC) + timedelta(minutes=5),
        last_error="boom",
    )
    assert queue.dequeue_batch(10) == []


def test_mark_delivered(queue: Queue):
    item_id = _enq(queue)
    queue.dequeue_batch(10)
    queue.mark_delivered(item_id, "MSG-1")
    it = queue.get(item_id)
    assert it is not None
    assert it.state == "delivered"
    assert it.delivered_message_id == "MSG-1"


def test_mark_dead_letter(queue: Queue):
    item_id = _enq(queue)
    queue.dequeue_batch(10)
    queue.mark_dead_letter(item_id, "bad request")
    it = queue.get(item_id)
    assert it is not None
    assert it.state == "dead_letter"
    assert it.dead_letter_reason == "bad request"


def test_requeue_in_flight(queue: Queue):
    _enq(queue, "a")
    _enq(queue, "b")
    queue.dequeue_batch(10)
    assert queue.stats().get("in_flight") == 2
    touched = queue.requeue_in_flight()
    assert touched == 2
    assert queue.stats().get("pending") == 2


def test_stats(queue: Queue):
    _enq(queue, "a")
    _enq(queue, "b")
    stats = queue.stats()
    assert stats.get("pending") == 2


def _set(queue: Queue, item_id: int, **cols: str) -> None:
    sets = ", ".join(f"{k}=?" for k in cols)
    queue._conn.execute(f"UPDATE queue SET {sets} WHERE id=?", (*cols.values(), item_id))


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).replace(
        tzinfo=None, microsecond=0).isoformat(sep=" ")


def test_prune_content_then_metadata(queue: Queue):
    fresh, old, ancient, dead, waiting = (_enq(queue, k) for k in "abcde")
    queue.dequeue_batch(10)
    attempt = Attempt(started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                      outcome="delivered", status_code=201)
    for item_id in (fresh, old, ancient):
        queue.mark_delivered(item_id, "M", attempt=attempt)
    queue.mark_dead_letter(dead, "HTTP 401", attempt=Attempt(
        started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
        outcome="dead_letter", status_code=401))
    queue.requeue_in_flight()  # `waiting` back to pending
    _set(queue, old, delivered_at=_days_ago(10))
    _set(queue, ancient, delivered_at=_days_ago(40))
    _set(queue, dead, received_at=_days_ago(90))
    _set(queue, waiting, received_at=_days_ago(90))

    counts = queue.prune(content_days=7, retention_days=30)
    assert counts == {"content_pruned": 2, "rows_deleted": 1, "attempts_deleted": 1}

    assert queue.get(fresh).raw_eml != b"" and queue.get(fresh).content_pruned_at is None
    kept = queue.get(old)
    assert (kept.raw_eml, kept.state, kept.delivered_message_id) == (b"", "delivered", "M")
    assert kept.content_pruned_at is not None
    assert queue.attempts(old) != []
    assert queue.get(ancient) is None
    # Dead letter and pending keep everything, however old.
    assert queue.get(dead).raw_eml == b"From: x\r\n\r\nbody"
    assert queue.attempts(dead) != []
    assert queue.get(waiting).state == "pending"

    # Second run: nothing left to do.
    assert queue.prune(content_days=7, retention_days=30) == {
        "content_pruned": 0, "rows_deleted": 0, "attempts_deleted": 0}


# ---------------------------------------------------------------------------
# Metadata, picked_at and attempt history (#208 U11)
# ---------------------------------------------------------------------------


def _attempt(outcome: str, status: int | None = 500, error: str | None = "boom") -> Attempt:
    now = datetime.now(UTC)
    return Attempt(started_at=now - timedelta(seconds=2), finished_at=now,
                   outcome=outcome, status_code=status, error=error)


def test_enqueue_stores_metadata(queue: Queue):
    item_id, _ = queue.enqueue(
        sender_email="a@x", recipient_email="b@y", ds_id="ds1", mailbox=None,
        idempotency_key="k", raw_eml=b"12345", message_id="<m@x>",
        postfix_queue_id="4XyZ1q2w3e",
    )
    item = queue.get(item_id)
    assert (item.message_id, item.size, item.postfix_queue_id) == ("<m@x>", 5, "4XyZ1q2w3e")


def test_dequeue_sets_picked_at(queue: Queue):
    item_id = _enq(queue)
    assert queue.get(item_id).picked_at is None
    queue.dequeue_batch(10)
    picked = queue.get(item_id).picked_at
    assert picked is not None and abs((datetime.now(UTC) - picked).total_seconds()) < 5


def test_attempt_written_with_each_state_change(queue: Queue):
    item_id = _enq(queue)
    queue.dequeue_batch(10)
    queue.mark_retry(item_id, attempt_count=1, next_attempt_at=datetime.now(UTC),
                     last_error="HTTP 500: boom", attempt=_attempt("retry"))
    queue.dequeue_batch(10)
    queue.mark_delivered(item_id, "MSG-1",
                         attempt=_attempt("delivered", status=201, error=None))
    history = queue.attempts(item_id)
    assert [(a.outcome, a.status_code, a.error) for a in history] == [
        ("retry", 500, "boom"), ("delivered", 201, None),
    ]
    assert history[0].started_at < history[0].finished_at


def test_attempt_rolls_back_with_state_change(queue: Queue):
    item_id = _enq(queue)
    queue.dequeue_batch(10)
    bad = Attempt(started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                  outcome="nonsense")  # violates the CHECK constraint
    with pytest.raises(sqlite3.IntegrityError):
        queue.mark_dead_letter(item_id, "x", attempt=bad)
    assert queue.get(item_id).state == "in_flight"
    assert queue.attempts(item_id) == []


def test_requeue_in_flight_closes_attempt(queue: Queue):
    item_id = _enq(queue)
    queue.dequeue_batch(10)
    assert queue.requeue_in_flight() == 1
    item = queue.get(item_id)
    assert (item.state, item.picked_at) == ("pending", None)
    [attempt] = queue.attempts(item_id)
    assert (attempt.outcome, attempt.error, attempt.status_code) == (
        "retry", "worker restart", None)


def test_health_uses_picked_at(queue: Queue):
    item_id = _enq(queue)
    queue.dequeue_batch(10)
    assert queue.health()["in_flight_stale"] == 0
    old = (datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None, microsecond=0)
    queue._conn.execute("UPDATE queue SET picked_at=? WHERE id=?",
                        (old.isoformat(sep=" "), item_id))
    assert queue.health()["in_flight_stale"] == 1
    # Received long ago but picked just now → not stale (the old estimate said it was).
    queue._conn.execute(
        "UPDATE queue SET received_at='2026-01-01 00:00:00', picked_at=? WHERE id=?",
        (datetime.now(UTC).replace(tzinfo=None, microsecond=0).isoformat(sep=" "), item_id))
    assert queue.health()["in_flight_stale"] == 0
