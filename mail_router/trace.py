"""``shpd-mail trace``: did a message arrive, and what happened to it?

Combines the two databases (#208 D3):

* ``journal.db`` / ``rcpt_verdicts`` — what the policy server said about
  every RCPT TO (also rejections, which never reach the queue);
* ``queue.db`` / ``queue`` + ``attempts`` — what was received and how
  delivery to the data source went.

A verdict and a queue row are linked by the Postfix queue ID (U13): the
policy server gets it as ``queue_id`` from the second RCPT of a transaction
on (the first one is asked before Postfix opens the queue file) and in the
END-OF-MESSAGE request (``eod_records``, #208 U37), the receiver reads it
from the topmost ``Received:`` header. Requests of one SMTP transaction share
the policy ``instance`` attribute, which carries the queue ID over to every
recipient — also to the only one. Without a queue ID (journal written before
U37) a row is paired by sender, recipient and time (±2 min) and marked as an
estimate.

A transaction that reached END-OF-MESSAGE but never the queue was refused
after DATA — by the antispam milter in front of Postfix, as a rule. After
:data:`ANTISPAM_AFTER` the rspamd history says why, if it still has the
message (U38); it is found by sender, recipient, time and size.
"""

from __future__ import annotations

import ipaddress
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from . import rspamd
from .address import is_valid_ds_id
from .journal import utc_ts

PAIRING_WINDOW = timedelta(minutes=2)
#: How long a transaction past END-OF-MESSAGE may lack a queue row before
#: ``trace`` asks the rspamd history (LMTP delivery takes seconds).
ANTISPAM_AFTER = timedelta(minutes=2)

# Short IDs are upper-case hex; long IDs (enable_long_queue_ids) use
# [0-9B-DF-HJ-NP-TV-Zb-df-hj-np-tv-z] — a mix of digits and both cases.
_SHORT_QID = re.compile(r"^[0-9A-F]{6,16}$")
_LONG_QID = re.compile(r"^[0-9B-DF-HJ-NP-TV-Zb-df-hj-np-tv-z]{10,20}$")
_SINCE = re.compile(r"^(\d+)([mhd])$")


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """``30m``, ``24h``, ``7d`` or an ISO date / date-time (UTC when naive)."""
    now = now or datetime.now(UTC)
    m = _SINCE.match(value.strip())
    if m:
        amount, unit = int(m.group(1)), m.group(2)
        return now - timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[unit]: amount})
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        try:
            dt = datetime.combine(date.fromisoformat(value.strip()), datetime.min.time())
        except ValueError:
            raise ValueError(f"--since: expected 30m, 24h, 7d or an ISO date, got {value!r}") \
                from None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def classify(query: str) -> list[str]:
    """What the query can be: ``address``, ``message_id``, ``ip``,
    ``queue_id`` (Postfix), ``ds_id``. Ambiguous queries get every reading."""
    q = query.strip()
    if q.startswith("<") and q.endswith(">"):
        return ["message_id"]
    if "@" in q:
        return ["address", "message_id"]  # a Message-ID typed without <>
    try:
        ipaddress.ip_address(q)
    except ValueError:
        pass
    else:
        return ["ip"]
    kinds = []
    if _SHORT_QID.match(q) or (_LONG_QID.match(q) and not q.islower()):
        kinds.append("queue_id")
    # Data source ids are lower-case; a mixed-case queue ID is not one.
    if is_valid_ds_id(q.lower()) and not (kinds and q != q.lower()):
        kinds.append("ds_id")
    return kinds or ["address"]


# ---------------------------------------------------------------------------
# Result structure
# ---------------------------------------------------------------------------


@dataclass
class Delivery:
    """One recipient of a transaction: verdict and/or queue row."""

    recipient: str
    verdict: dict[str, Any] | None = None
    queue: dict[str, Any] | None = None
    link: str | None = None  # queue_id | estimate | None (no verdict or no row)


@dataclass
class Transaction:
    time: str
    sender: str | None
    client_address: str | None = None
    client_name: str | None = None
    postfix_queue_id: str | None = None
    deliveries: list[Delivery] = field(default_factory=list)
    #: The END-OF-MESSAGE request (U37): ts, recipient_count, size.
    data: dict[str, Any] | None = None
    #: Set when the rspamd history was consulted (U38): ``found``, ``scan``
    #: (:meth:`rspamd.Scan.as_dict`) and ``error`` (controller unreachable).
    antispam: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "sender": self.sender,
            "client_address": self.client_address,
            "client_name": self.client_name,
            "postfix_queue_id": self.postfix_queue_id,
            "data": self.data,
            "antispam": self.antispam,
            "deliveries": [d.__dict__ for d in self.deliveries],
        }


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def _verdict_where(kind: str) -> str | None:
    return {
        "address": "(lower(sender)=? OR lower(recipient)=?)",
        "ip": "client_address=?",
        "queue_id": "queue_id=?",
        "ds_id": "ds_id=?",
    }.get(kind)


def _queue_where(kind: str) -> str | None:
    return {
        "address": "(lower(sender_email)=? OR lower(recipient_email)=?)",
        "message_id": "message_id=?",
        "queue_id": "postfix_queue_id=?",
        "ds_id": "ds_id=?",
    }.get(kind)


def _params(kind: str, query: str) -> tuple[str, ...]:
    q = query.strip()
    if kind == "address":
        return (q.lower(), q.lower())
    if kind == "message_id":
        return (q if q.startswith("<") else f"<{q}>",)
    if kind == "ds_id":
        return (q.lower(),)
    return (q,)


def _verdict_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}  # noqa: SIM118 - sqlite3.Row


def _queue_dict(row: sqlite3.Row, attempts: list[sqlite3.Row]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "state": row["state"],
        "received_at": row["received_at"],
        "ds_id": row["ds_id"],
        "mailbox": row["mailbox"],
        "sender": row["sender_email"],
        "recipient": row["recipient_email"],
        "message_id": row["message_id"],
        "size": row["size"],
        "postfix_queue_id": row["postfix_queue_id"],
        "attempt_count": row["attempt_count"],
        "next_attempt_at": row["next_attempt_at"],
        "last_error": row["last_error"],
        "delivered_at": row["delivered_at"],
        "delivered_message_id": row["delivered_message_id"],
        "dead_letter_reason": row["dead_letter_reason"],
        "content_pruned_at": row["content_pruned_at"],
        "attempts": [
            {
                "started_at": a["started_at"],
                "finished_at": a["finished_at"],
                "status_code": a["status_code"],
                "outcome": a["outcome"],
                "error": a["error"],
                "idempotent_replay": bool(a["idempotent_replay"]),
                "target": a["target"],
            }
            for a in attempts
        ],
    }


_QUEUE_COLUMNS = (
    "id, state, received_at, ds_id, mailbox, sender_email, recipient_email, message_id,"
    " size, postfix_queue_id, attempt_count, next_attempt_at, last_error, delivered_at,"
    " delivered_message_id, dead_letter_reason, content_pruned_at"
)


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def trace(
    queue_conn: sqlite3.Connection,
    journal_conn: sqlite3.Connection,
    query: str,
    *,
    since: datetime,
    limit: int = 20,
    antispam: rspamd.HistorySource | None = None,
    now: datetime | None = None,
) -> list[Transaction]:
    """Transactions matching ``query`` since ``since``, newest first.

    ``antispam`` is the rspamd history (U38); ``None`` skips it."""
    now = now or datetime.now(UTC)
    since_ts = utc_ts(since)
    kinds = classify(query)
    # Keep the candidate sets bounded; transactions are cut to ``limit`` below.
    cap = max(limit, 1) * 20

    verdicts: dict[int, sqlite3.Row] = {}
    rows: dict[int, sqlite3.Row] = {}
    for kind in kinds:
        where = _verdict_where(kind)
        if where:
            for r in journal_conn.execute(
                f"SELECT * FROM rcpt_verdicts WHERE {where} AND ts >= ? ORDER BY ts DESC LIMIT ?",
                (*_params(kind, query), since_ts, cap),
            ):
                verdicts[r["id"]] = r
        where = _queue_where(kind)
        if where:
            for r in queue_conn.execute(
                f"SELECT {_QUEUE_COLUMNS} FROM queue WHERE {where} AND received_at >= ?"
                " ORDER BY received_at DESC LIMIT ?",
                (*_params(kind, query), since_ts, cap),
            ):
                rows[r["id"]] = r

    # Whole SMTP transactions: all verdicts of the matched instances and the
    # verdicts of matched queue rows (by queue ID, directly or through the
    # END-OF-MESSAGE record of their transaction).
    qids = {r["postfix_queue_id"] for r in rows.values() if r["postfix_queue_id"]}
    if "queue_id" in kinds:
        qids.add(query.strip())
    instances = {v["instance"] for v in verdicts.values() if v["instance"]}
    for qid in qids:
        for r in journal_conn.execute("SELECT * FROM rcpt_verdicts WHERE queue_id=?", (qid,)):
            verdicts[r["id"]] = r
            if r["instance"]:
                instances.add(r["instance"])
        for r in journal_conn.execute(
            "SELECT instance FROM eod_records WHERE queue_id=? AND instance IS NOT NULL", (qid,)
        ):
            instances.add(r["instance"])
    for inst in instances:
        for r in journal_conn.execute("SELECT * FROM rcpt_verdicts WHERE instance=?", (inst,)):
            verdicts[r["id"]] = r

    # END-OF-MESSAGE per instance (U37); its queue ID covers every recipient.
    eod: dict[str, sqlite3.Row] = {}
    for inst in {v["instance"] for v in verdicts.values() if v["instance"]}:
        r = journal_conn.execute(
            "SELECT * FROM eod_records WHERE instance=? ORDER BY id DESC LIMIT 1", (inst,)
        ).fetchone()
        if r is not None:
            eod[inst] = r

    # Queue ID per instance: END-OF-MESSAGE, else a later RCPT (the first
    # RCPT has none).
    instance_qid: dict[str, str] = {
        inst: r["queue_id"] for inst, r in eod.items() if r["queue_id"]
    }
    for v in verdicts.values():
        if v["instance"] and v["queue_id"]:
            instance_qid.setdefault(v["instance"], v["queue_id"])
    # Every queue row of those transactions (other recipients included).
    for qid in set(instance_qid.values()) | qids:
        for r in queue_conn.execute(
            f"SELECT {_QUEUE_COLUMNS} FROM queue WHERE postfix_queue_id=?", (qid,)
        ):
            rows[r["id"]] = r

    # OK verdicts without any queue ID: candidates for pairing by time.
    for v in verdicts.values():
        if v["verdict"] != "ok" or (v["instance"] and v["instance"] in instance_qid) \
                or v["queue_id"]:
            continue
        vts = _ts(v["ts"])
        for r in queue_conn.execute(
            f"SELECT {_QUEUE_COLUMNS} FROM queue WHERE lower(recipient_email)=?"
            " AND lower(sender_email)=? AND received_at BETWEEN ? AND ?",
            ((v["recipient"] or "").lower(), (v["sender"] or "").lower(),
             utc_ts(vts - PAIRING_WINDOW), utc_ts(vts + PAIRING_WINDOW)),
        ):
            rows[r["id"]] = r

    # Group verdicts into transactions.
    groups: dict[str, list[sqlite3.Row]] = {}
    for v in sorted(verdicts.values(), key=lambda r: (r["ts"], r["id"])):
        key = v["instance"] or v["queue_id"] or f"verdict-{v['id']}"
        groups.setdefault(key, []).append(v)

    transactions: list[Transaction] = []
    used_rows: set[int] = set()
    claimed_qids = {v["queue_id"] for v in verdicts.values() if v["queue_id"]}
    claimed_qids |= set(instance_qid.values())
    for group in groups.values():
        first = group[0]
        qid = instance_qid.get(first["instance"] or "") or first["queue_id"]
        tx = Transaction(time=first["ts"], sender=first["sender"],
                         client_address=first["client_address"],
                         client_name=first["client_name"], postfix_queue_id=qid)
        data = eod.get(first["instance"] or "")
        if data is not None:
            tx.data = {"ts": data["ts"], "recipient_count": data["recipient_count"],
                       "size": data["size"]}
        for v in group:
            d = Delivery(recipient=v["recipient"] or "", verdict=_verdict_dict(v))
            match = _match_row(rows, used_rows, v, qid, claimed_qids)
            if match is not None:
                row, d.link = match
                d.queue = _queue_dict(row, _attempts(queue_conn, row["id"]))
                tx.postfix_queue_id = tx.postfix_queue_id or row["postfix_queue_id"]
            tx.deliveries.append(d)
        transactions.append(tx)

    # Queue rows the matched verdicts did not explain: link by queue ID if the
    # verdict exists outside the window, else estimate, else stand alone.
    # Rows of one Postfix queue ID form one transaction even without verdicts
    # (mail from mynetworks never asks the policy server).
    by_qid: dict[str, Transaction] = {}
    for row in sorted(rows.values(), key=lambda r: r["id"]):
        if row["id"] in used_rows:
            continue
        verdict, link = _find_verdict(journal_conn, row)
        qid = row["postfix_queue_id"]
        tx = by_qid.get(qid) if qid else None
        if tx is None:
            tx = Transaction(
                time=verdict["ts"] if verdict else _plain(row["received_at"]),
                sender=row["sender_email"],
                client_address=verdict["client_address"] if verdict else None,
                client_name=verdict["client_name"] if verdict else None,
                postfix_queue_id=qid,
            )
            transactions.append(tx)
            if qid:
                by_qid[qid] = tx
        tx.deliveries.append(Delivery(
            recipient=row["recipient_email"],
            verdict=_verdict_dict(verdict) if verdict else None,
            queue=_queue_dict(row, _attempts(queue_conn, row["id"])),
            link=link,
        ))
        used_rows.add(row["id"])

    transactions.sort(key=lambda t: t.time, reverse=True)
    transactions = transactions[:limit]
    if antispam is not None:
        for tx in transactions:
            _check_antispam(tx, antispam, now)
    return transactions


def _check_antispam(tx: Transaction, source: rspamd.HistorySource, now: datetime) -> None:
    """U38: accepted after DATA, never queued, long enough ago → rspamd."""
    if tx.data is None or any(d.queue for d in tx.deliveries):
        return
    accepted = {d.recipient for d in tx.deliveries
                if d.verdict is not None and d.verdict["verdict"] == "ok"}
    if not accepted:
        return
    at = _ts(tx.data["ts"])
    if now - at < ANTISPAM_AFTER:
        return
    rows = source.rows()
    if rows is None:
        tx.antispam = {"found": False, "scan": None, "error": source.error or "unavailable"}
        return
    scan = rspamd.find(rows, sender=tx.sender, recipients=accepted, at=at,
                       window=PAIRING_WINDOW, size=tx.data.get("size"))
    tx.antispam = {"found": scan is not None, "scan": scan.as_dict() if scan else None,
                   "error": None}


def _attempts(conn: sqlite3.Connection, item_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM attempts WHERE queue_id=? ORDER BY id", (item_id,)
    ).fetchall()


def _match_row(
    rows: dict[int, sqlite3.Row], used: set[int], verdict: sqlite3.Row, qid: str | None,
    claimed_qids: set[str],
) -> tuple[sqlite3.Row, str] | None:
    """The queue row of one verdict: same queue ID and recipient; failing
    that, same sender and recipient within the pairing window (estimate).

    A transaction with a single RCPT never gives the policy server a queue
    ID (Postfix opens the queue file only after it), so its verdict can only
    be paired by estimate — with a row that has a queue ID no other verdict
    claims. A transaction that has a queue ID pairs by estimate only with
    rows that have none (mail received before schema version 2).
    """
    if verdict["verdict"] != "ok":
        return None
    rcpt = (verdict["recipient"] or "").lower()
    candidates = [r for r in rows.values()
                  if r["id"] not in used and r["recipient_email"].lower() == rcpt]
    if qid:
        for r in candidates:
            if r["postfix_queue_id"] == qid:
                used.add(r["id"])
                return r, "queue_id"
    vts = _ts(verdict["ts"])
    for r in candidates:
        row_qid = r["postfix_queue_id"]
        if row_qid and (qid or row_qid in claimed_qids):
            continue
        if ((r["sender_email"] or "").lower() == (verdict["sender"] or "").lower()
                and abs(_ts(r["received_at"]) - vts) <= PAIRING_WINDOW):
            used.add(r["id"])
            return r, "estimate"
    return None


def _find_verdict(
    conn: sqlite3.Connection, row: sqlite3.Row,
) -> tuple[sqlite3.Row | None, str | None]:
    rcpt = row["recipient_email"].lower()
    if row["postfix_queue_id"]:
        # END-OF-MESSAGE knows the queue ID of every transaction (U37).
        v = conn.execute(
            """
            SELECT * FROM rcpt_verdicts WHERE lower(recipient)=? AND instance IN
                (SELECT instance FROM eod_records WHERE queue_id=? AND instance IS NOT NULL)
            ORDER BY id LIMIT 1
            """,
            (rcpt, row["postfix_queue_id"]),
        ).fetchone()
        if v is not None:
            return v, "queue_id"
        v = conn.execute(
            "SELECT * FROM rcpt_verdicts WHERE queue_id=? AND lower(recipient)=?"
            " ORDER BY id LIMIT 1",
            (row["postfix_queue_id"], rcpt),
        ).fetchone()
        if v is None:
            # First RCPT of the transaction: no queue_id, same instance.
            v = conn.execute(
                """
                SELECT * FROM rcpt_verdicts WHERE lower(recipient)=? AND instance IN
                    (SELECT instance FROM rcpt_verdicts WHERE queue_id=? AND instance IS NOT NULL)
                ORDER BY id LIMIT 1
                """,
                (rcpt, row["postfix_queue_id"]),
            ).fetchone()
        if v is not None:
            return v, "queue_id"
    received = _ts(row["received_at"])
    v = conn.execute(
        """
        SELECT * FROM rcpt_verdicts
        WHERE lower(recipient)=? AND lower(sender)=? AND verdict='ok' AND ts BETWEEN ? AND ?
          AND (queue_id IS NULL OR queue_id=?)
        ORDER BY abs(julianday(ts) - julianday(?)) LIMIT 1
        """,
        (rcpt, (row["sender_email"] or "").lower(), utc_ts(received - PAIRING_WINDOW),
         utc_ts(received + PAIRING_WINDOW), row["postfix_queue_id"] or "", row["received_at"]),
    ).fetchone()
    return (v, "estimate") if v is not None else (None, None)


# ---------------------------------------------------------------------------
# Text output
# ---------------------------------------------------------------------------


def _hm(ts: str | None) -> str:
    return ts[11:19] if ts else "-"


def _plain(ts: str | None) -> str:
    """``YYYY-MM-DD HH:MM:SS``: queue rows carry ``+00:00``, verdicts do not."""
    return ts[:19] if ts else "-"


def format_text(transactions: list[Transaction]) -> list[str]:
    lines: list[str] = []
    for tx in transactions:
        client = tx.client_address or "? (no policy verdict)"
        if tx.client_name and tx.client_name != "unknown":
            client += f" ({tx.client_name})"
        qid = f"  [Postfix {tx.postfix_queue_id}]" if tx.postfix_queue_id else ""
        lines.append(f"{_plain(tx.time)}  from {tx.sender or '<>'}  client {client}{qid}")
        for d in tx.deliveries:
            lines.extend(_format_delivery(d))
        if tx.antispam is not None:
            lines.extend(_format_antispam(tx.antispam))
        lines.append("")
    return lines


def _format_antispam(antispam: dict[str, Any]) -> list[str]:
    scan = antispam.get("scan")
    if not scan:
        out = []
        if antispam.get("error"):
            out.append(f"  (rspamd history unavailable: {antispam['error']})")
        out.append("  Postfix accepted the message after DATA, it never reached the router —"
                   " most likely refused by the antispam; see shpd-mail trace --postfix")
        return out
    score = "-" if scan["score"] is None else f"{scan['score']:g}"
    if scan.get("required_score") is not None:
        score += f" / {scan['required_score']:g}"
    line = f"  antispam (rspamd): {scan['action']}, score {score}"
    if scan["viruses"]:
        line += "  virus: " + ", ".join(scan["viruses"])
    elif scan["symbols"]:
        line += "  symbols: " + " ".join(scan["symbols"])
    out = [line]
    if scan["action"] == "reject":
        out.append("  refused during SMTP (5xx) — the sending server got the rejection")
    else:
        out.append("  let through by the antispam; maybe still in the Postfix queue"
                   " (mailq; shpd-mail trace --postfix)")
    return out


def _format_delivery(d: Delivery) -> list[str]:
    out = []
    v = d.verdict
    if v is None:
        verdict = "no policy verdict in the journal"
    elif v["verdict"] == "ok":
        verdict = "OK"
    else:
        verdict = f"{v['verdict'].upper()} {v['reason'] or ''}".rstrip()
    ds = None
    if v and v.get("ds_id"):
        ds = v["ds_id"] + (f" / {v['mailbox']}" if v.get("mailbox") else "")
    elif d.queue:
        ds = d.queue["ds_id"] + (f" / {d.queue['mailbox']}" if d.queue["mailbox"] else "")
    out.append(f"  → {d.recipient}  {verdict}" + (f"  (data source {ds})" if ds else ""))
    q = d.queue
    if q is None:
        if v is not None and v["verdict"] == "ok":
            out.append("      not in the queue (not received yet, or pruned)")
        return out
    state = q["state"]
    if state == "delivered":
        state += (f" {_plain(q['delivered_at'])} → id in data source: "
                  f"{q['delivered_message_id'] or '-'}")
    elif state == "dead_letter":
        state += f": {q['dead_letter_reason'] or '-'}"
    elif state == "pending" and q["next_attempt_at"]:
        state += f", next attempt {_plain(q['next_attempt_at'])}"
    out.append(f"      queue #{q['id']} {state}")
    for a in q["attempts"]:
        status = f"HTTP {a['status_code']}" if a["status_code"] else "no response"
        replay = "  (idempotent replay)" if a["idempotent_replay"] else ""
        target = f"  → {a['target']}" if a["target"] else ""
        err = f"  {a['error']}" if a["error"] and a["outcome"] != "delivered" else ""
        out.append(f"      attempt {_hm(a['started_at'])}  {status}  {a['outcome']}"
                   f"{target}{err}{replay}")
    if q["state"] == "pending" and q["last_error"] and not q["attempts"]:
        out.append(f"      last error: {q['last_error']}")
    if d.link == "estimate":
        out.append("      (estimate: paired by sender, recipient and time ±2 min — "
                   "the policy verdict has no Postfix queue ID)")
    return out
