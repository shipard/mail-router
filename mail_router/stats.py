"""Daily counts per data source — ``shpd-mail stats --by-ds`` today, the
telemetry to the hosting later (#208 D4, etapa 3). Only aggregated numbers
leave this module: no addresses (CLAUDE.md → osobní údaje).

Days are UTC calendar days. Verdicts count by the time of the policy
verdict; ``delivered`` and ``dead_letter`` count messages *received* that
day by their current state (a dead letter retried later moves to
delivered). History reaches back ``journal.retention_days`` at most.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

COUNTERS = ("ok", "reject", "delivered", "dead_letter")


def daily_counts(
    queue_conn: sqlite3.Connection,
    journal_conn: sqlite3.Connection,
    *,
    days: int,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Rows ``{day, ds_id, ok, reject, delivered, dead_letter}`` for the last
    ``days`` days including today, sorted by day (newest first) and ds_id.
    Rejections without a recognisable data source have ``ds_id`` None."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    first_day = (now - timedelta(days=days - 1)).date().isoformat()
    result: dict[tuple[str, str | None], dict[str, Any]] = {}

    def bucket(day: str, ds_id: str | None) -> dict[str, Any]:
        return result.setdefault(
            (day, ds_id), {"day": day, "ds_id": ds_id, **dict.fromkeys(COUNTERS, 0)}
        )

    for row in journal_conn.execute(
        """
        SELECT date(ts) AS day, ds_id, verdict, COUNT(*) AS n FROM rcpt_verdicts
        WHERE ts >= ? AND verdict IN ('ok', 'reject')
        GROUP BY day, ds_id, verdict
        """,
        (first_day,),
    ):
        bucket(row["day"], row["ds_id"])[row["verdict"]] += row["n"]

    for row in queue_conn.execute(
        """
        SELECT date(received_at) AS day, ds_id, state, COUNT(*) AS n FROM queue
        WHERE received_at >= ? AND state IN ('delivered', 'dead_letter')
        GROUP BY day, ds_id, state
        """,
        (first_day,),
    ):
        bucket(row["day"], row["ds_id"])[row["state"]] += row["n"]

    rows = sorted(result.values(), key=lambda r: r["ds_id"] or "")
    return sorted(rows, key=lambda r: r["day"], reverse=True)  # stable: ds_id stays sorted


def totals(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {c: sum(r[c] for r in rows) for c in COUNTERS}
