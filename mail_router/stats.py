"""Daily counts per data source — ``shpd-mail stats --by-ds`` and the report
to the hosting (#208 D9–D14, ``shipard:docs/hosting.md`` §5.3a). Only
aggregated numbers leave this module: no addresses (CLAUDE.md → osobní
údaje).

Days are UTC calendar days. Verdicts count by the time of the policy
verdict; ``delivered`` and ``dead_letter`` count messages *received* that
day by their current state (a dead letter retried later moves to
delivered). History reaches back ``journal.retention_days`` at most.

Both outputs are built on the same two queries (:func:`_verdict_rows`,
:func:`_state_rows`), so the shell view and the hosting never disagree.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

COUNTERS = ("ok", "reject", "delivered", "dead_letter")

#: Report window (§5.3a: the router sends 7 days, today included).
REPORT_DAYS = 7

#: Verdicts reported as refusals (§5.3a, D11) — without the data source.
REFUSAL_VERDICTS = ("reject", "defer")


def window(days: int, now: datetime | None = None) -> tuple[date, date]:
    """First and last UTC day of a ``days``-long window ending today."""
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    return today - timedelta(days=days - 1), today


def _verdict_rows(
    journal_conn: sqlite3.Connection, first: date, last: date,
) -> Iterator[sqlite3.Row]:
    """``day, ds_id, verdict, reason, n`` from the policy journal."""
    yield from journal_conn.execute(
        """
        SELECT date(ts) AS day, ds_id, verdict, reason, COUNT(*) AS n FROM rcpt_verdicts
        WHERE ts >= ? AND ts < ?
        GROUP BY day, ds_id, verdict, reason
        """,
        (first.isoformat(), (last + timedelta(days=1)).isoformat()),
    )


def _state_rows(
    queue_conn: sqlite3.Connection, first: date, last: date,
) -> Iterator[sqlite3.Row]:
    """``day, ds_id, state, n`` for finished queue items, by day received."""
    yield from queue_conn.execute(
        """
        SELECT date(received_at) AS day, ds_id, state, COUNT(*) AS n FROM queue
        WHERE received_at >= ? AND received_at < ? AND state IN ('delivered', 'dead_letter')
        GROUP BY day, ds_id, state
        """,
        (first.isoformat(), (last + timedelta(days=1)).isoformat()),
    )


def daily_counts(
    queue_conn: sqlite3.Connection,
    journal_conn: sqlite3.Connection,
    *,
    days: int,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Rows ``{day, ds_id, ok, reject, delivered, dead_letter}`` for the last
    ``days`` days including today, sorted by day (newest first) and ds_id.
    Rejections without a recognisable data source have ``ds_id`` None; for
    ``unknown_data_source`` it is the foreign key from the address, so this
    output stays on the router (the report uses :func:`report_counts`)."""
    first, last = window(days, now)
    result: dict[tuple[str, str | None], dict[str, Any]] = {}

    def bucket(day: str, ds_id: str | None) -> dict[str, Any]:
        return result.setdefault(
            (day, ds_id), {"day": day, "ds_id": ds_id, **dict.fromkeys(COUNTERS, 0)}
        )

    for row in _verdict_rows(journal_conn, first, last):
        if row["verdict"] in ("ok", "reject"):
            bucket(row["day"], row["ds_id"])[row["verdict"]] += row["n"]

    for row in _state_rows(queue_conn, first, last):
        bucket(row["day"], row["ds_id"])[row["state"]] += row["n"]

    rows = sorted(result.values(), key=lambda r: r["ds_id"] or "")
    return sorted(rows, key=lambda r: r["day"], reverse=True)  # stable: ds_id stays sorted


def totals(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {c: sum(r[c] for r in rows) for c in COUNTERS}


def report_counts(
    queue_conn: sqlite3.Connection,
    journal_conn: sqlite3.Connection,
    days: int = REPORT_DAYS,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """``window``, ``dataSources`` and ``refusals`` of the hosting report
    (§5.3a), keys exactly as the contract names them.

    * per data source only ``accepted`` (verdict ``ok``), ``delivered`` and
      ``deadLetter``; rows without a data source are left out,
    * refusals only by day, verdict and reason — never the data source,
      which for ``unknown_data_source`` is a foreign string from the address,
    * rows with all zeros are not sent.
    """
    first, last = window(days, now)
    by_ds: dict[tuple[str, str], dict[str, Any]] = {}
    refusals: dict[tuple[str, str, str], int] = {}

    def ds_row(day: str, key: str) -> dict[str, Any]:
        return by_ds.setdefault(
            (day, key),
            {"day": day, "key": key, "accepted": 0, "delivered": 0, "deadLetter": 0},
        )

    for row in _verdict_rows(journal_conn, first, last):
        if row["verdict"] == "ok" and row["ds_id"]:
            ds_row(row["day"], row["ds_id"])["accepted"] += row["n"]
        elif row["verdict"] in REFUSAL_VERDICTS:
            k = (row["day"], row["verdict"], row["reason"] or "unknown")
            refusals[k] = refusals.get(k, 0) + row["n"]

    for row in _state_rows(queue_conn, first, last):
        if row["ds_id"]:
            field = "delivered" if row["state"] == "delivered" else "deadLetter"
            ds_row(row["day"], row["ds_id"])[field] += row["n"]

    data_sources = [
        r for r in by_ds.values() if r["accepted"] or r["delivered"] or r["deadLetter"]
    ]
    data_sources.sort(key=lambda r: (r["day"], r["key"]))
    return {
        "window": {"from": first.isoformat(), "to": last.isoformat()},
        "dataSources": data_sources,
        "refusals": [
            {"day": day, "verdict": verdict, "reason": reason, "count": n}
            for (day, verdict, reason), n in sorted(refusals.items())
            if n
        ],
    }
