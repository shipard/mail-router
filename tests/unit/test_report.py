"""Report to the hosting (#208 D9–D14, ``shipard:docs/hosting.md`` §5.3a)."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from mail_router import __version__
from mail_router import journal as journal_schema
from mail_router import queue as queue_schema
from mail_router import report as report_module
from mail_router.config import Config, JournalConfig, LookupSyncConfig, ReportConfig
from mail_router.journal import Journal, VerdictRecord, utc_ts
from mail_router.logging_setup import JsonFormatter
from mail_router.queue import Queue
from mail_router.report import FORMAT, build, send_once

NOW = datetime(2026, 12, 11, 12, 0, 3, tzinfo=UTC)
KEY = "shpd_hk_" + "s3cr3t" * 7
URL = "https://portal.example.com/api/v1/_hosting/mail/report"

#: The example of §5.3a — keys and value types the hosting validates.
CONTRACT_EXAMPLE = {
    "format": "shpd.mailRouter.report.v1",
    "generatedAt": "2026-12-11T12:00:03Z",
    "router": {"version": "0.3.0", "revision": "5efde15", "schemaVersion": 3},
    "services": {
        "policy": "active", "receiver": "active", "worker": "active",
        "lookup-sync.timer": "active", "prune.timer": "active",
    },
    "queue": {
        "pending": 0, "inFlight": 0, "inFlightStale": 0, "deadLetter": 0,
        "oldestPendingAge": None,
    },
    "lookup": {
        "valid": True, "hosts": 1, "dataSources": 4, "syncConfigured": True,
        "lastSyncOkAt": "2026-12-11T11:58:40Z", "changedAt": "2026-12-10T08:12:00Z",
    },
    "window": {"from": "2026-12-05", "to": "2026-12-11"},
    "dataSources": [
        {"day": "2026-12-11", "key": "abcd-efgh-ijkl-mnop",
         "accepted": 12, "delivered": 12, "deadLetter": 0},
    ],
    "refusals": [
        {"day": "2026-12-11", "verdict": "reject", "reason": "unknown_domain", "count": 31},
    ],
}


def _shape(value):
    """Keys and types, recursively; None counts as any type (nullable)."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    return type(value).__name__


@pytest.fixture
def config(tmp_path: Path) -> Config:
    lookup = tmp_path / "lookup.json"
    lookup.write_text(json.dumps({
        "hosts": ["shipard.email"],
        "data_sources": {"firma-xyz": {"api_url": "https://shpd.example.com",
                                       "api_token": "shpd_ak_" + "x" * 32}},
    }))
    (tmp_path / "lookup-sync.json").write_text('{"lastOkAt": "2026-12-11T11:58:40Z"}')
    return Config(
        policy_socket=tmp_path / "policy.sock",
        lmtp_socket=tmp_path / "lmtp.sock",
        queue_db=tmp_path / "queue.db",
        lookup_file=lookup,
        journal=JournalConfig(db=tmp_path / "journal.db"),
        lookup_sync=LookupSyncConfig(url="https://h/lookup", api_key=KEY),
        report=ReportConfig(url=URL, api_key=KEY),
    )


@pytest.fixture
def revision(tmp_path: Path) -> Path:
    path = tmp_path / "revision"
    path.write_text("5efde15\n")
    return path


def active(unit: str) -> str:
    return "active"


def _mail(config: Config) -> None:
    """One accepted and delivered mail, one refusal with a foreign key."""
    j = Journal(config.journal.db)
    base = dict(instance="i1", queue_id="4ABC", client_address="192.0.2.10",
                client_name="mx.example.org", helo_name="mx.example.org",
                sender="alice@example.org", mailbox=None)
    j.write([
        VerdictRecord(ts=utc_ts(NOW), recipient="firma-xyz@shipard.email", ds_id="firma-xyz",
                      verdict="ok", reason=None, **base),
        VerdictRecord(ts=utc_ts(NOW), recipient="cizi-ds@shipard.email", ds_id="cizi-ds",
                      verdict="reject", reason="unknown_data_source", **base),
    ])
    j.close()
    q = Queue(config.queue_db)
    q.enqueue(sender_email="alice@example.org", recipient_email="firma-xyz@shipard.email",
              ds_id="firma-xyz", mailbox=None, idempotency_key="k1", raw_eml=b"eml",
              message_id="<secret-id@example.org>")
    q.close()


def test_build_matches_the_contract_example(config, revision):
    _mail(config)
    report = build(config, NOW, unit_state=active, revision_file=revision)
    # The services list is open (§5.3a, D20): the example's names plus ours.
    assert set(report["services"]) >= set(CONTRACT_EXAMPLE["services"])
    assert set(report["services"].values()) == {"active"}
    assert _shape(report) == _shape(CONTRACT_EXAMPLE) | {
        "queue": _shape(CONTRACT_EXAMPLE["queue"]) | {"oldestPendingAge": "int"},
        "services": {name: "str" for name in report["services"]},
    }
    assert report["format"] == FORMAT
    assert report["generatedAt"] == "2026-12-11T12:00:03Z"
    # The lower of the two: databases are migrated together.
    lower = min(queue_schema.SCHEMA_VERSION, journal_schema.SCHEMA_VERSION)
    assert report["router"] == {"version": __version__, "revision": "5efde15",
                                "schemaVersion": lower}
    assert report["queue"]["pending"] == 1
    assert report["lookup"]["lastSyncOkAt"] == "2026-12-11T11:58:40Z"
    assert report["lookup"]["changedAt"].endswith("Z")
    assert (report["lookup"]["hosts"], report["lookup"]["dataSources"]) == (1, 1)
    assert report["dataSources"] == [{"day": "2026-12-11", "key": "firma-xyz",
                                      "accepted": 1, "delivered": 0, "deadLetter": 0}]
    assert report["refusals"] == [{"day": "2026-12-11", "verdict": "reject",
                                   "reason": "unknown_data_source", "count": 1}]


def test_build_carries_no_personal_data(config, revision):
    _mail(config)
    text = json.dumps(build(config, NOW, unit_state=active, revision_file=revision))
    for secret in ("@", "alice", "secret-id", "cizi-ds", "192.0.2.10", "4ABC", "shpd_"):
        assert secret not in text


def test_build_without_revision_sync_or_systemctl(config, tmp_path):
    config.lookup_sync = None
    (tmp_path / "lookup-sync.json").unlink()
    report = build(config, NOW, unit_state=lambda unit: "unknown",
                   revision_file=tmp_path / "missing")
    assert report["router"]["revision"] is None
    assert set(report["services"]) == {"policy", "receiver", "worker", "prune.timer",
                                       "postfix", "rspamd", "redis", "unbound", "clamd",
                                       "freshclam"}
    assert set(report["services"].values()) == {"unknown"}
    assert report["lookup"]["syncConfigured"] is False
    assert report["lookup"]["lastSyncOkAt"] is None


# --- send_once ---------------------------------------------------------------


def _send(config, revision, handler) -> int:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return send_once(config, client=client, now=NOW, unit_state=active, revision_file=revision)


def _ok(unknown: int = 0):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": {
            "ok": True, "accepted": {"dataSources": 1, "refusals": 1}, "unknownKeys": unknown}})
    return handler


def _error(status: int, code: str, details=None):
    def handler(request: httpx.Request) -> httpx.Response:
        error = {"code": code, "message": "x"}
        if details:
            error["details"] = details
        return httpx.Response(status, json={"success": False, "error": error})
    return handler


def _logged(caplog) -> str:
    fmt = JsonFormatter()
    return "\n".join(fmt.format(r) for r in caplog.records)


def test_send_posts_the_report_with_the_key(config, revision, caplog):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok()(request)

    caplog.set_level(logging.INFO)
    assert _send(config, revision, handler) == 0
    request = seen[0]
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content)["format"] == FORMAT
    assert "report_sent" in _logged(caplog)


@pytest.mark.parametrize("handler, event", [
    (_ok(3), "report_unknown_keys"),
    (_error(404, "NOT_FOUND"), "endpoint_missing"),
    (_error(500, "INTERNAL"), "server_error"),
    (_error(503, "UNAVAILABLE"), "server_error"),
])
def test_tolerated_answers_exit_zero(config, revision, caplog, handler, event):
    caplog.set_level(logging.INFO)
    assert _send(config, revision, handler) == 0
    assert event in _logged(caplog)
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_network_error_exits_zero(config, revision, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    assert _send(config, revision, handler) == 0
    assert "report_failed" in _logged(caplog) and "http_error" in _logged(caplog)


@pytest.mark.parametrize("status, code", [
    (401, "UNAUTHORIZED"),
    (413, "PAYLOAD_TOO_LARGE"),
    (422, "VALIDATION_ERROR"),
])
def test_rejections_exit_one_with_code_and_details(config, revision, caplog, status, code):
    details = [{"path": "queue.pending", "code": "type", "message": "Expected integer"}]
    assert _send(config, revision, _error(status, code, details)) == 1
    record = next(r for r in caplog.records if r.getMessage() == "report_rejected")
    assert record.levelno == logging.ERROR
    assert (record.status, record.code) == (status, code)
    assert record.details == details


@pytest.mark.parametrize("handler", [
    _ok(), _ok(2), _error(401, "UNAUTHORIZED"), _error(422, "VALIDATION_ERROR"),
    _error(404, "NOT_FOUND"), _error(502, "BAD_GATEWAY"),
])
def test_key_is_never_logged(config, revision, caplog, handler):
    caplog.set_level(logging.DEBUG)
    _send(config, revision, handler)
    logged = _logged(caplog)
    assert logged
    assert KEY not in logged and "shpd_hk_" not in logged and KEY[8:20] not in logged


def test_not_configured_exits_two(config, revision):
    config.report = None
    assert send_once(config, unit_state=active, revision_file=revision) == 2


# --- services (#208 D20, U39) -------------------------------------------------


def test_services_with_antivirus(config):
    asked = []

    def state(unit: str) -> str:
        asked.append(unit)
        return "inactive" if unit == "clamav-daemon.service" else "active"

    services = report_module.services(config, state)
    assert {k: v for k, v in services.items() if k in (
        "postfix", "rspamd", "redis", "unbound", "clamd", "freshclam")} == {
        "postfix": "active", "rspamd": "active", "redis": "active", "unbound": "active",
        "clamd": "inactive", "freshclam": "active"}
    assert {"postfix.service", "rspamd.service", "redis-server.service", "unbound.service",
            "clamav-daemon.service", "clamav-freshclam.service"} <= set(asked)
    # Names the hosting accepts (RouterReport::SERVICE_PATTERN), at most 32.
    assert all(re.fullmatch(r"[A-Za-z0-9@._-]{1,64}", n) for n in services)
    assert len(services) <= 32


def test_services_without_antivirus(config):
    config.antispam.antivirus = False
    services = report_module.services(config, active)
    assert "clamd" not in services and "freshclam" not in services
    assert {"postfix", "rspamd", "redis", "unbound"} <= set(services)


def test_admin_services_verb_matches_the_report(tmp_path, monkeypatch, capsys):
    """status and doctor read `services --json`: the same names as the report."""
    import yaml

    from mail_router.admin import main

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "policy_socket": "/run/x/p.sock", "lmtp_socket": "/run/x/l.sock",
        "queue_db": str(tmp_path / "q.db"), "lookup_file": str(tmp_path / "l.json"),
        "antispam": {"antivirus": False},
    }))
    monkeypatch.setattr(report_module, "systemctl_is_active",
                        lambda unit: "failed" if unit == "rspamd.service" else "active")
    assert main(["--config", str(path), "services", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(r["name"], r["unit"], r["state"]) for r in rows] == [
        ("postfix", "postfix.service", "active"),
        ("rspamd", "rspamd.service", "failed"),
        ("redis", "redis-server.service", "active"),
        ("unbound", "unbound.service", "active"),
    ]
    assert all(r["effect"] for r in rows)
