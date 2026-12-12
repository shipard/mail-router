"""Receipt journal verbs (#208 etapa 2): prune, trace, queue, stats."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from mail_router import admin
from mail_router.admin import main
from mail_router.journal import EodRecord, Journal, VerdictRecord, utc_ts
from mail_router.models import Attempt
from mail_router.queue import Queue
from mail_router.trace import classify, parse_since

LOOKUP = {
    "hosts": ["shipard.email"],
    "data_sources": {
        "firma-xyz": {"api_url": "https://shpd.example.com", "api_token": "shpd_ak_" + "x" * 32},
    },
}


@pytest.fixture
def env(tmp_path: Path) -> dict:
    lookup = tmp_path / "lookup.json"
    lookup.write_text(json.dumps(LOOKUP))
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "policy_socket": str(tmp_path / "policy.sock"),
        "lmtp_socket": str(tmp_path / "lmtp.sock"),
        "queue_db": str(tmp_path / "queue.db"),
        "journal": {"db": str(tmp_path / "journal.db")},
        "lookup_file": str(lookup),
        "alerts": {"enabled": False},
    }))
    return {"config": config, "queue": tmp_path / "queue.db", "journal": tmp_path / "journal.db"}


class FakeHistory:
    """rspamd history for trace (U38): rows, or None = controller down."""

    def __init__(self, rows: list[dict] | None = None, error: str | None = None) -> None:
        self._rows = rows
        self.error = error
        self.calls = 0

    def rows(self) -> list[dict] | None:
        self.calls += 1
        return self._rows


@pytest.fixture(autouse=True)
def history(monkeypatch) -> FakeHistory:
    fake = FakeHistory(rows=[])
    monkeypatch.setattr(admin, "rspamd_history", lambda: fake)
    return fake


def eod(ts: datetime, qid: str | None, instance: str = "i1", count: int = 1,
        size: int = 2048) -> EodRecord:
    return EodRecord(ts=utc_ts(ts), instance=instance, queue_id=qid, recipient_count=count,
                     size=size)


def ago(**kw) -> datetime:
    return datetime.now(UTC) - timedelta(**kw)


def verdict(ts: datetime, rcpt: str, verdict: str = "ok", reason: str | None = None,
            ds_id: str | None = "firma-xyz", queue_id: str | None = None,
            sender: str = "alice@example.org", instance: str = "i1",
            client: str = "192.0.2.10") -> VerdictRecord:
    return VerdictRecord(
        ts=utc_ts(ts), instance=instance, queue_id=queue_id, client_address=client,
        client_name="mx.example.org", helo_name="mx.example.org", sender=sender,
        recipient=rcpt, ds_id=ds_id, mailbox=None, verdict=verdict, reason=reason,
    )


def write_verdicts(env: dict, *records: VerdictRecord) -> None:
    j = Journal(env["journal"])
    j.write(list(records))
    j.close()


def run(env: dict, *argv: str) -> int:
    return main(["--config", str(env["config"]), *argv])


def test_prune_verb(env, capsys):
    q = Queue(env["queue"])
    item_id, _ = q.enqueue(sender_email="a@x", recipient_email="firma-xyz@shipard.email",
                           ds_id="firma-xyz", mailbox=None, idempotency_key="k", raw_eml=b"eml")
    q.dequeue_batch(1)
    q.mark_delivered(item_id, "M", attempt=Attempt(
        started_at=ago(days=40), finished_at=ago(days=40), outcome="delivered", status_code=201))
    q._conn.execute("UPDATE queue SET delivered_at=?", (utc_ts(ago(days=40)),))
    q.close()
    write_verdicts(env, verdict(ago(days=40), "firma-xyz@shipard.email"),
                   verdict(ago(days=1), "firma-xyz@shipard.email"))

    assert run(env, "prune") == 0
    out = capsys.readouterr().out
    assert "rows deleted          1" in out
    assert "attempts deleted      1" in out
    assert "verdicts deleted      1" in out

    # Old name still works (prune unit of an installation not yet upgraded).
    assert run(env, "prune-delivered") == 0
    assert "rows deleted          0" in capsys.readouterr().out
    conn = sqlite3.connect(env["journal"])
    assert conn.execute("SELECT COUNT(*) FROM rcpt_verdicts").fetchone()[0] == 1
    conn.close()


# ---------------------------------------------------------------------------
# trace
# ---------------------------------------------------------------------------


def _enqueue(q: Queue, rcpt: str, *, key: str, qid: str | None, ds: str = "firma-xyz",
             received: datetime | None = None, sender: str = "alice@example.org") -> int:
    item_id, _ = q.enqueue(sender_email=sender, recipient_email=rcpt, ds_id=ds, mailbox=None,
                           idempotency_key=key, raw_eml=b"Subject: secret\r\n\r\nbody",
                           message_id="<msg-1@example.org>", postfix_queue_id=qid)
    if received:
        q._conn.execute("UPDATE queue SET received_at=? WHERE id=?", (utc_ts(received), item_id))
    return item_id


def _attempt(outcome: str, status: int | None, error: str | None = None,
             target: str | None = "shpd") -> Attempt:
    return Attempt(started_at=ago(minutes=5), finished_at=ago(minutes=5), outcome=outcome,
                   status_code=status, error=error, target=target)


@pytest.fixture
def transaction(env) -> dict:
    """One SMTP transaction, three RCPTs: the first without queue_id (Postfix
    opens the queue file only after it), the third rejected."""
    t = ago(minutes=10)
    write_verdicts(
        env,
        verdict(t, "firma-xyz@shipard.email", queue_id=None),
        verdict(t, "firma-xyz+faktury@shipard.email", queue_id="4dQbXh0LkZz1r"),
        verdict(t, "neznamy@shipard.email", "reject", "unknown_data_source", ds_id="neznamy",
                queue_id="4dQbXh0LkZz1r"),
    )
    q = Queue(env["queue"])
    first = _enqueue(q, "firma-xyz@shipard.email", key="k1", qid="4dQbXh0LkZz1r", received=t)
    second = _enqueue(q, "firma-xyz+faktury@shipard.email", key="k2", qid="4dQbXh0LkZz1r",
                      received=t)
    q.dequeue_batch(10)
    q.mark_retry(first, attempt_count=1, next_attempt_at=ago(minutes=1), last_error="x",
                 attempt=_attempt("retry", 503, "X: down"))
    q.dequeue_batch(10)
    q.mark_delivered(first, "MSG-1", attempt=_attempt("delivered", 201))
    q.mark_dead_letter(second, "HTTP 401: UNAUTHORIZED",
                       attempt=_attempt("dead_letter", 401, "UNAUTHORIZED"))
    q.close()
    return {"first": first, "second": second}


def trace_json(env, capsys, *args) -> list:
    assert run(env, "trace", *args, "--json") == 0
    return json.loads(capsys.readouterr().out)


def test_trace_by_address_shows_whole_transaction(env, transaction, capsys):
    [tx] = trace_json(env, capsys, "firma-xyz@shipard.email")
    assert tx["postfix_queue_id"] == "4dQbXh0LkZz1r"
    assert tx["client_address"] == "192.0.2.10"
    by_rcpt = {d["recipient"]: d for d in tx["deliveries"]}
    first = by_rcpt["firma-xyz@shipard.email"]
    assert first["link"] == "queue_id"
    assert first["queue"]["state"] == "delivered"
    assert first["queue"]["delivered_message_id"] == "MSG-1"
    assert [(a["status_code"], a["outcome"]) for a in first["queue"]["attempts"]] == [
        (503, "retry"), (201, "delivered")]
    assert by_rcpt["firma-xyz+faktury@shipard.email"]["queue"]["state"] == "dead_letter"
    rejected = by_rcpt["neznamy@shipard.email"]
    assert (rejected["verdict"]["verdict"], rejected["verdict"]["reason"]) == (
        "reject", "unknown_data_source")
    assert rejected["queue"] is None


@pytest.mark.parametrize("query", [
    "<msg-1@example.org>", "msg-1@example.org", "firma-xyz", "192.0.2.10", "4dQbXh0LkZz1r",
    "ALICE@example.org",
])
def test_trace_finds_transaction_by_any_key(env, transaction, capsys, query):
    result = trace_json(env, capsys, query)
    assert len(result) == 1
    assert {d["recipient"] for d in result[0]["deliveries"]} >= {"firma-xyz@shipard.email"}


def test_trace_text(env, transaction, capsys):
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    out = capsys.readouterr().out
    assert "[Postfix 4dQbXh0LkZz1r]" in out
    assert "→ firma-xyz@shipard.email  OK  (data source firma-xyz)" in out
    assert "id in data source: MSG-1" in out
    assert "HTTP 503  retry  → shpd  X: down" in out
    assert "REJECT unknown_data_source" in out
    assert "secret" not in out  # never the subject or content (U10, U15)


def test_trace_shows_legacy_target(env, capsys):
    """#208 U49: the attempt says which delivery target took the message;
    attempts from before the upgrade have none and print as before."""
    t = ago(minutes=10)
    write_verdicts(env, verdict(t, "stara-firma@shipard.email", ds_id="stara-firma",
                                queue_id="4dQbXh0LkZz2s"))
    q = Queue(env["queue"])
    item = _enqueue(q, "stara-firma@shipard.email", key="k1", qid="4dQbXh0LkZz2s",
                    ds="stara-firma", received=t)
    q.dequeue_batch(10)
    q.mark_retry(item, attempt_count=1, next_attempt_at=ago(minutes=1), last_error="x",
                 attempt=_attempt("retry", None, "timeout: slow", target=None))
    q.dequeue_batch(10)
    q.mark_delivered(item, "1060", attempt=_attempt("delivered", 201, target="legacy"))
    q.close()

    [tx] = trace_json(env, capsys, "stara-firma@shipard.email")
    [d] = tx["deliveries"]
    assert [a["target"] for a in d["queue"]["attempts"]] == [None, "legacy"]
    assert run(env, "trace", "stara-firma@shipard.email") == 0
    out = capsys.readouterr().out
    assert "id in data source: 1060" in out
    assert "HTTP 201  delivered  → legacy" in out
    assert "no response  retry  timeout: slow" in out
    assert run(env, "queue", "show", str(item)) == 0
    assert "delivered  → legacy" in capsys.readouterr().out


def test_trace_estimate_without_queue_id(env, capsys):
    t = ago(minutes=3)
    write_verdicts(env, verdict(t, "firma-xyz@shipard.email", instance=None))
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="k", qid=None, received=t + timedelta(seconds=40))
    q.close()
    [tx] = trace_json(env, capsys, "firma-xyz@shipard.email")
    [d] = tx["deliveries"]
    assert d["link"] == "estimate" and d["queue"] is not None
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    assert "(estimate: paired by sender, recipient and time" in capsys.readouterr().out


def test_trace_estimate_respects_window(env, capsys):
    t = ago(minutes=30)
    write_verdicts(env, verdict(t, "firma-xyz@shipard.email", instance=None))
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="k", qid=None, received=t + timedelta(minutes=5))
    q.close()
    result = trace_json(env, capsys, "firma-xyz@shipard.email")
    assert len(result) == 2
    assert all(d["link"] is None for tx in result for d in tx["deliveries"])


def test_trace_rejection_only(env, capsys):
    write_verdicts(env, verdict(ago(minutes=1), "neznamy@shipard.email", "reject",
                                "unknown_data_source", ds_id="neznamy"))
    assert run(env, "trace", "neznamy@shipard.email") == 0
    assert "REJECT unknown_data_source  (data source neznamy)" in capsys.readouterr().out


def test_trace_nothing_and_since(env, transaction, capsys):
    assert run(env, "trace", "nikdo@example.org") == 0
    assert "nothing for 'nikdo@example.org'" in capsys.readouterr().out
    assert trace_json(env, capsys, "firma-xyz", "--since", "5m") == []
    with pytest.raises(SystemExit) as exc:
        run(env, "trace", "firma-xyz", "--since", "včera")
    assert exc.value.code == 2


def test_classify():
    assert classify("<a@b>") == ["message_id"]
    assert classify("a@b") == ["address", "message_id"]
    assert classify("2001:db8::1") == ["ip"]
    assert classify("4dQbXh0LkZz1r") == ["queue_id"]
    assert classify("A1B2C3D4E5") == ["queue_id"]
    assert classify("4dqbxh0lkzz1r") == ["ds_id"]
    assert classify("firma-xyz") == ["ds_id"]
    assert classify("4l3j-z0bz-kz39-echj") == ["ds_id"]


def test_parse_since():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    assert parse_since("30m", now) == now - timedelta(minutes=30)
    assert parse_since("24h", now) == now - timedelta(hours=24)
    assert parse_since("7d", now) == now - timedelta(days=7)
    assert parse_since("2026-12-01", now) == datetime(2026, 12, 1, tzinfo=UTC)
    assert parse_since("2026-12-01T08:30", now) == datetime(2026, 12, 1, 8, 30, tzinfo=UTC)


# ---------------------------------------------------------------------------
# queue list / show / retry / drop
# ---------------------------------------------------------------------------


def test_queue_list_and_show(env, transaction, capsys):
    assert run(env, "queue", "list", "--state", "dead_letter") == 0
    out = capsys.readouterr().out
    assert "firma-xyz+faktury@shipard.email" in out and "HTTP 401" in out
    assert "MSG-1" not in out
    rows = json.loads(_out(env, capsys, "queue", "list", "--ds", "firma-xyz", "--json"))
    assert len(rows) == 2 and all("raw_eml" not in r for r in rows)

    assert run(env, "queue", "show", str(transaction["first"])) == 0
    out = capsys.readouterr().out
    assert "delivered_message_id  MSG-1" in out
    assert "HTTP 503" in out and "HTTP 201" in out
    assert "secret" not in out


def _out(env, capsys, *argv) -> str:
    assert run(env, *argv) == 0
    return capsys.readouterr().out


def test_queue_show_eml(env, transaction, capsysbinary):
    assert run(env, "queue", "show", str(transaction["first"]), "--eml") == 0
    assert capsysbinary.readouterr().out == b"Subject: secret\r\n\r\nbody"
    q = Queue(env["queue"])
    q._conn.execute("UPDATE queue SET delivered_at=?", (utc_ts(ago(days=8)),))
    q.prune(content_days=7, retention_days=30)
    q.close()
    assert run(env, "queue", "show", str(transaction["first"]), "--eml") == 1
    assert capsysbinary.readouterr().out == b""


def test_queue_retry_only_dead_letter(env, transaction, capsys, caplog):
    with pytest.raises(SystemExit) as exc:
        run(env, "queue", "retry", str(transaction["first"]))  # delivered
    assert exc.value.code == 1
    assert "is delivered, not dead_letter" in capsys.readouterr().err

    caplog.set_level(logging.INFO)
    assert run(env, "queue", "retry", str(transaction["second"])) == 0
    q = Queue(env["queue"])
    item = q.get(transaction["second"])
    history = q.attempts(transaction["second"])
    q.close()
    assert (item.state, item.attempt_count, item.last_error, item.dead_letter_reason) == (
        "pending", 0, None, None)
    assert [a.outcome for a in history] == ["dead_letter"]  # history stays
    [rec] = [r for r in caplog.records if r.msg == "queue_retried"]
    assert (rec.id, rec.ds_id) == (transaction["second"], "firma-xyz")


def test_queue_bulk_needs_yes(env, transaction, capsys):
    assert run(env, "queue", "retry", "--ds", "firma-xyz") == 0
    assert "1 dead letter(s) for data source firma-xyz" in capsys.readouterr().out
    q = Queue(env["queue"])
    assert q.get(transaction["second"]).state == "dead_letter"
    q.close()
    assert run(env, "queue", "drop", "--ds", "firma-xyz") == 0
    q = Queue(env["queue"])
    assert q.get(transaction["second"]) is not None
    q.close()
    assert run(env, "queue", "retry", "--ds", "firma-xyz", "--yes") == 0
    q = Queue(env["queue"])
    assert q.get(transaction["second"]).state == "pending"
    q.close()


def test_queue_drop(env, transaction, capsys, caplog):
    second = str(transaction["second"])
    # Not a terminal and no --yes: refuse, change nothing.
    assert run(env, "queue", "drop", second) == 1
    assert "add --yes" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run(env, "queue", "drop", str(transaction["first"]), "--yes")  # delivered

    caplog.set_level(logging.INFO)
    assert run(env, "queue", "drop", second, "--yes") == 0
    q = Queue(env["queue"])
    assert q.get(transaction["second"]) is None
    assert q.get(transaction["first"]) is not None
    q.close()
    [rec] = [r for r in caplog.records if r.msg == "queue_dropped"]
    assert (rec.id, rec.ds_id, rec.reason) == (
        transaction["second"], "firma-xyz", "HTTP 401: UNAUTHORIZED")


def test_queue_retry_needs_id_or_ds(env):
    with pytest.raises(SystemExit) as exc:
        run(env, "queue", "retry")
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# stats, schema-info
# ---------------------------------------------------------------------------


def test_stats_by_ds(env, transaction, capsys):
    data = json.loads(_out(env, capsys, "stats", "--by-ds", "--json"))
    assert data["today"]["ok"] == 2 and data["today"]["reject"] == 1
    by_ds = {r["ds_id"]: r for r in data["by_ds"]}
    assert (by_ds["firma-xyz"]["ok"], by_ds["firma-xyz"]["delivered"],
            by_ds["firma-xyz"]["dead_letter"]) == (2, 1, 1)
    assert by_ds["neznamy"]["reject"] == 1
    out = _out(env, capsys, "stats", "--by-ds")
    assert "DATA SOURCE" in out and "firma-xyz" in out
    assert "@" not in out  # aggregated numbers only


def test_schema_info(env, capsys):
    data = json.loads(_out(env, capsys, "schema-info", "--json"))
    assert data["queue"]["state"] == "missing" and data["journal"]["state"] == "missing"
    assert not env["queue"].exists()  # read-only: nothing created
    out = _out(env, capsys, "schema-migrate")
    assert "queue.db   schema version 3" in out and "journal.db schema version 2" in out
    data = json.loads(_out(env, capsys, "schema-info", "--json"))
    assert (data["queue"]["state"], data["queue"]["version"]) == ("current", 3)
    assert data["journal"]["state"] == "current"
    conn = sqlite3.connect(env["queue"])
    conn.execute("PRAGMA user_version=9")
    conn.close()
    assert run(env, "schema-info") == 1
    assert "too_new" in capsys.readouterr().out


def test_trace_groups_rows_without_verdict_by_queue_id(env, capsys):
    """Mail from mynetworks skips the policy server: no verdicts, still one
    transaction per Postfix queue ID."""
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="a", qid="5AECAA260")
    _enqueue(q, "firma-xyz+faktury@shipard.email", key="b", qid="5AECAA260")
    q.close()
    [tx] = trace_json(env, capsys, "<msg-1@example.org>")
    assert len(tx["deliveries"]) == 2
    assert all(d["verdict"] is None for d in tx["deliveries"])
    assert run(env, "trace", "<msg-1@example.org>") == 0
    out = capsys.readouterr().out
    assert "client ? (no policy verdict)" in out
    assert "+00:00" not in out


def test_trace_single_recipient_pairs_by_estimate(env, capsys):
    """One RCPT: the policy server never sees the queue ID, the queue row
    has it from the Received header → one transaction, link = estimate."""
    t = ago(minutes=3)
    write_verdicts(env, verdict(t, "firma-xyz@shipard.email", instance="solo", queue_id=None))
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="k", qid="3FD86A362",
             received=t + timedelta(seconds=3))
    q.close()
    [tx] = trace_json(env, capsys, "firma-xyz@shipard.email")
    [d] = tx["deliveries"]
    assert d["link"] == "estimate" and d["queue"]["postfix_queue_id"] == "3FD86A362"
    assert tx["postfix_queue_id"] == "3FD86A362"


def test_trace_estimate_never_steals_a_claimed_row(env, capsys):
    """A row whose queue ID belongs to another transaction is not paired
    with a verdict that has no queue ID."""
    t = ago(minutes=3)
    write_verdicts(
        env,
        verdict(t, "firma-xyz@shipard.email", instance="solo", queue_id=None),
        verdict(t, "firma-xyz@shipard.email", instance="other", queue_id=None),
        verdict(t, "firma-xyz+faktury@shipard.email", instance="other", queue_id="AAAAAA1"),
    )
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="k1", qid="AAAAAA1", received=t)
    q.close()
    result = trace_json(env, capsys, "firma-xyz@shipard.email")
    by_instance = {tx["deliveries"][0]["verdict"]["instance"]: tx for tx in result}
    assert by_instance["other"]["deliveries"][0]["link"] == "queue_id"
    assert by_instance["solo"]["deliveries"][0]["queue"] is None


def test_report_print_sends_nothing(env, transaction, capsys):
    data = json.loads(_out(env, capsys, "report-print"))
    assert data["format"] == "shpd.mailRouter.report.v1"
    assert "@" not in json.dumps(data) and "neznamy" not in json.dumps(data)
    status = json.loads(_out(env, capsys, "status-data"))
    assert status["report_configured"] is False
    assert status["lookup"]["last_sync_ok_at"] is None


# ---------------------------------------------------------------------------
# exact pairing through END-OF-MESSAGE (U37) and the rspamd history (U38)
# ---------------------------------------------------------------------------


def test_trace_single_recipient_pairs_exactly_with_eod(env, capsys):
    """One RCPT, no queue ID in the verdict — END-OF-MESSAGE of the same
    instance has it: the link is exact, not an estimate."""
    t = ago(minutes=3)
    write_verdicts(env, verdict(t, "firma-xyz@shipard.email", instance="solo", queue_id=None),
                   eod(t, "3FD86A362", instance="solo"))
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="k", qid="3FD86A362",
             received=t + timedelta(seconds=1))
    q.close()
    for query in ("firma-xyz@shipard.email", "3FD86A362", "<msg-1@example.org>"):
        [tx] = trace_json(env, capsys, query)
        [d] = tx["deliveries"]
        assert d["link"] == "queue_id", query
        assert tx["postfix_queue_id"] == "3FD86A362"
        assert tx["data"]["size"] == 2048 and tx["data"]["recipient_count"] == 1
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    assert "estimate" not in capsys.readouterr().out


def test_trace_eod_beats_a_closer_estimate(env, capsys):
    """Two single-recipient messages with the same sender close in time:
    END-OF-MESSAGE pairs each verdict with its own row."""
    t = ago(minutes=3)
    write_verdicts(
        env,
        verdict(t, "firma-xyz@shipard.email", instance="a"), eod(t, "AAAAAA1", instance="a"),
        verdict(t + timedelta(seconds=5), "firma-xyz@shipard.email", instance="b"),
        eod(t + timedelta(seconds=5), "BBBBBB2", instance="b"),
    )
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz@shipard.email", key="kb", qid="BBBBBB2", received=t)
    _enqueue(q, "firma-xyz@shipard.email", key="ka", qid="AAAAAA1",
             received=t + timedelta(seconds=5))
    q.close()
    result = trace_json(env, capsys, "firma-xyz@shipard.email")
    pairs = {tx["deliveries"][0]["verdict"]["instance"]:
             (tx["deliveries"][0]["queue"]["postfix_queue_id"], tx["deliveries"][0]["link"])
             for tx in result}
    assert pairs == {"a": ("AAAAAA1", "queue_id"), "b": ("BBBBBB2", "queue_id")}


def _refused(env, minutes: int = 10) -> datetime:
    """Accepted RCPT and END-OF-MESSAGE, never in the queue."""
    t = ago(minutes=minutes)
    write_verdicts(env, verdict(t, "firma-xyz@shipard.email", instance="spam"),
                   eod(t, "7C0FFEE01", instance="spam"))
    return t


def _history_row(t: datetime, action: str, symbols: dict, **extra) -> dict:
    return {"unix_time": int(t.timestamp()) + 1, "sender_smtp": "alice@example.org",
            "rcpt_smtp": ["firma-xyz@shipard.email"], "action": action, "score": 8.4,
            "required_score": 15, "symbols": symbols, "subject": "secret", **extra}


def test_trace_antispam_virus_from_history(env, capsys, history):
    t = _refused(env)
    history._rows = [
        _history_row(t - timedelta(minutes=30), "no action", {}),
        _history_row(t, "reject", {
            "CLAM_VIRUS": {"score": 0, "options": ["Eicar-Signature"]},
            "MIME_BAD_EXTENSION": {"score": 8, "options": ["com"]},
        }, passthrough_module="clamav"),
    ]
    [tx] = trace_json(env, capsys, "7C0FFEE01")
    assert tx["antispam"]["found"] is True
    assert tx["antispam"]["scan"]["viruses"] == ["Eicar-Signature"]
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    out = capsys.readouterr().out
    assert "antispam (rspamd): reject, score 8.4 / 15  virus: Eicar-Signature" in out
    assert "refused during SMTP" in out
    assert "secret" not in out


def test_trace_antispam_spam_symbols(env, capsys, history):
    t = _refused(env)
    history._rows = [_history_row(t, "reject", {
        "BAYES_SPAM": {"score": 5.1}, "R_SPF_FAIL": {"score": 1}, "MIME_GOOD": {"score": -0.1},
        "RBL_X": {"score": 9},
    })]
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    out = capsys.readouterr().out
    assert "symbols: RBL_X(9) BAYES_SPAM(5.1) R_SPF_FAIL(1)" in out
    assert "MIME_GOOD" not in out


def test_trace_antispam_same_second_pairs_by_size(env, capsys, history):
    t = _refused(env)  # END-OF-MESSAGE size 2048
    history._rows = [
        _history_row(t, "no action", {}, size=388),
        _history_row(t, "reject", {"CLAM_VIRUS": {"score": 0, "options": ["Eicar-Signature"]}},
                     size=2048),
    ]
    [tx] = trace_json(env, capsys, "7C0FFEE01")
    assert tx["antispam"]["scan"]["action"] == "reject"
    history._rows = [_history_row(t, "no action", {}, size=388)]
    [tx] = trace_json(env, capsys, "7C0FFEE01")
    assert tx["antispam"] == {"found": False, "scan": None, "error": None}


def test_trace_antispam_not_in_history(env, capsys, history):
    _refused(env)
    history._rows = []
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    out = capsys.readouterr().out
    assert "it never reached the router — most likely refused by the antispam" in out
    assert "trace --postfix" in out


def test_trace_antispam_controller_down_is_not_an_error(env, capsys, history):
    _refused(env)
    history._rows, history.error = None, "ConnectError: refused"
    assert run(env, "trace", "firma-xyz@shipard.email") == 0
    out = capsys.readouterr().out
    assert "(rspamd history unavailable: ConnectError: refused)" in out
    assert "most likely refused by the antispam" in out


def test_trace_antispam_not_asked_too_early_or_when_queued(env, capsys, history):
    _refused(env, minutes=1)
    assert trace_json(env, capsys, "firma-xyz@shipard.email")[0]["antispam"] is None
    t = ago(minutes=10)
    write_verdicts(env, verdict(t, "firma-xyz+faktury@shipard.email", instance="ok"),
                   eod(t, "5AECAA260", instance="ok"))
    q = Queue(env["queue"])
    _enqueue(q, "firma-xyz+faktury@shipard.email", key="k", qid="5AECAA260", received=t)
    q.close()
    assert trace_json(env, capsys, "5AECAA260")[0]["antispam"] is None
    assert history.calls == 0
