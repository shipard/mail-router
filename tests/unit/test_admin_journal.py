"""Receipt journal verbs (#208 etapa 2): prune, trace, queue, stats."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from mail_router.admin import main
from mail_router.journal import Journal, VerdictRecord, utc_ts
from mail_router.models import Attempt
from mail_router.queue import Queue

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
