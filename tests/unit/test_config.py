"""Config validation — one implementation, every problem listed with its key path."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mail_router.config import Config, ConfigError, check

REPO = Path(__file__).resolve().parents[2]

MINIMAL = {
    "policy_socket": "/run/shipard-mail-router/policy.sock",
    "lmtp_socket": "/run/shipard-mail-router/lmtp.sock",
    "queue_db": "/var/lib/shipard-mail-router/queue.db",
    "lookup_file": "/etc/shipard-mail-router/lookup.json",
}


def _write(tmp_path: Path, data: object) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def test_example_config_is_valid_but_flags_placeholders() -> None:
    report = check(REPO / "deploy" / "config.example.yaml")
    assert report.errors == []
    assert report.warnings == [
        "alerts.to_addresses: admin@example.com is a template placeholder",
    ]
    assert report.config is not None
    assert report.config.queue.prune_delivered_days == 7


def test_minimal_config_gets_defaults(tmp_path: Path) -> None:
    config = Config.load(_write(tmp_path, MINIMAL))
    assert config.worker.backoff == [0, 60, 300, 1800]
    assert config.queue.prune_delivered_days == 7
    assert config.lookup_sync is None
    assert config.log_level == "INFO"


def test_missing_required_key_reports_path(tmp_path: Path) -> None:
    data = {k: v for k, v in MINIMAL.items() if k != "queue_db"}
    with pytest.raises(ConfigError) as exc:
        Config.load(_write(tmp_path, data))
    assert exc.value.errors == ["queue_db: required key is missing"]


def test_all_errors_are_collected(tmp_path: Path) -> None:
    data = {
        **MINIMAL,
        "log_level": "LOUD",
        "worker": {"batch_size": "10", "backoff": [], "poll_interval": -1},
        "alerts": {"smtp_port": 70000, "enabled": "yes"},
        "queue": {"prune_delivered_days": 0},
        "lookup_sync": {"url": "ftp://x"},
    }
    report = check(_write(tmp_path, data))
    assert report.config is None
    paths = sorted(e.split(":", 1)[0] for e in report.errors)
    assert paths == [
        "alerts.enabled",
        "alerts.smtp_port",
        "log_level",
        "lookup_sync.api_key",
        "lookup_sync.url",
        "queue.prune_delivered_days",
        "worker.backoff",
        "worker.batch_size",
        "worker.poll_interval",
    ]


def test_bool_is_not_an_integer(tmp_path: Path) -> None:
    report = check(_write(tmp_path, {**MINIMAL, "worker": {"max_attempts": True}}))
    assert [e.split(":")[0] for e in report.errors] == ["worker.max_attempts"]


def test_unknown_keys_are_warnings(tmp_path: Path) -> None:
    data = {**MINIMAL, "lookup_relaod": False, "worker": {"bacoff": [1]}}
    report = check(_write(tmp_path, data))
    assert report.errors == []
    assert report.config is not None
    assert report.warnings == [
        "lookup_relaod: unknown key (ignored)",
        "worker.bacoff: unknown key (ignored)",
    ]


def test_alerts_without_recipients_warns(tmp_path: Path) -> None:
    report = check(_write(tmp_path, {**MINIMAL, "alerts": {"enabled": True}}))
    assert report.config is not None
    assert any(w.startswith("alerts.to_addresses") for w in report.warnings)


def test_section_of_wrong_type(tmp_path: Path) -> None:
    report = check(_write(tmp_path, {**MINIMAL, "worker": [1, 2]}))
    assert report.errors == ["worker: expected a mapping, got [1, 2]"]


def test_unreadable_and_invalid_yaml(tmp_path: Path) -> None:
    assert check(tmp_path / "nope.yaml").errors[0].startswith("cannot read file")
    p = tmp_path / "bad.yaml"
    p.write_text("worker: [unclosed\n")
    assert check(p).errors[0].startswith("invalid YAML")
    p.write_text("- a list\n")
    assert check(p).errors == ["top-level value must be a mapping"]


def test_lookup_sync_section(tmp_path: Path) -> None:
    data = {**MINIMAL, "lookup_sync": {"url": "https://h/x", "api_key": "shpd_hk_x"}}
    config = Config.load(_write(tmp_path, data))
    assert config.lookup_sync is not None
    assert config.lookup_sync.timeout == 10.0


def test_daemon_start_refuses_invalid_config(tmp_path: Path, capsys) -> None:
    from mail_router.cli import run_policy

    data = {k: v for k, v in MINIMAL.items() if k != "lmtp_socket"}
    with pytest.raises(SystemExit) as exc:
        run_policy(["--config", str(_write(tmp_path, data))])
    assert exc.value.code == 1
    assert "lmtp_socket: required key is missing" in capsys.readouterr().err


def test_journal_defaults_and_overrides(tmp_path: Path) -> None:
    config = Config.load(_write(tmp_path, MINIMAL))
    assert config.journal.db == Path("/var/lib/shipard-mail-router/journal.db")
    assert config.journal.retention_days == 30
    config = Config.load(_write(tmp_path, {
        **MINIMAL, "journal": {"db": "/tmp/j.db", "retention_days": 7},
    }))
    assert (config.journal.db, config.journal.retention_days) == (Path("/tmp/j.db"), 7)


def test_retention_shorter_than_content_is_an_error(tmp_path: Path) -> None:
    report = check(_write(tmp_path, {
        **MINIMAL,
        "queue": {"prune_delivered_days": 14},
        "journal": {"retention_days": 10},
    }))
    assert report.config is None
    assert report.errors == [
        "journal.retention_days: 10 is shorter than queue.prune_delivered_days (14); "
        "metadata must outlive content",
    ]
    # Default retention (30) vs. a longer content period counts too.
    report = check(_write(tmp_path, {**MINIMAL, "queue": {"prune_delivered_days": 60}}))
    assert any(e.startswith("journal.retention_days") for e in report.errors)


# --- report (#208 U23) -------------------------------------------------------

REPORT = {"url": "https://h/api/v1/_hosting/mail/report", "api_key": "shpd_hk_x"}


def test_report_section(tmp_path: Path) -> None:
    config = Config.load(_write(tmp_path, MINIMAL))
    assert config.report is None  # no section = report off
    config = Config.load(_write(tmp_path, {**MINIMAL, "report": REPORT}))
    assert config.report is not None
    assert (config.report.url, config.report.timeout) == (REPORT["url"], 15.0)


def test_report_section_incomplete(tmp_path: Path) -> None:
    report = check(_write(tmp_path, {**MINIMAL, "report": {"url": "ftp://h", "timeout": 0}}))
    assert report.config is None
    assert sorted(report.errors) == [
        "report.api_key: required key is missing",
        "report.timeout: expected number > 0, got 0",
        "report.url: expected http(s) URL, got 'ftp://h'",
    ]


def test_report_needs_seven_days_of_retention(tmp_path: Path) -> None:
    data = {**MINIMAL, "queue": {"prune_delivered_days": 1}, "journal": {"retention_days": 6}}
    assert check(_write(tmp_path, data)).errors == []  # without report it is fine
    report = check(_write(tmp_path, {**data, "report": REPORT}))
    assert report.errors == [
        "journal.retention_days: 6 is shorter than the report window (7 days)",
    ]


def test_report_placeholder_key_is_a_warning(tmp_path: Path) -> None:
    data = {**MINIMAL, "report": {**REPORT, "api_key": "shpd_hk_XXXX"}}
    report = check(_write(tmp_path, data))
    assert report.errors == []
    assert "report.api_key: template placeholder, fill in" in report.warnings


def test_antispam_and_postfix_defaults(tmp_path: Path) -> None:
    config = Config.load(_write(tmp_path, MINIMAL))
    assert config.antispam.antivirus is True
    assert config.postfix.message_size_limit == 26_214_400
    assert config.postfix.tls_cert is None and config.postfix.tls_key is None


def test_antispam_and_postfix_overrides(tmp_path: Path) -> None:
    config = Config.load(_write(tmp_path, {
        **MINIMAL,
        "antispam": {"antivirus": False},
        "postfix": {"tls_cert": "/etc/ssl/c.pem", "tls_key": "/etc/ssl/k.pem",
                    "message_size_limit": 52_428_800},
    }))
    assert config.antispam.antivirus is False
    assert config.postfix.tls_cert == Path("/etc/ssl/c.pem")
    assert config.postfix.tls_key == Path("/etc/ssl/k.pem")
    assert config.postfix.message_size_limit == 52_428_800


def test_postfix_section_errors(tmp_path: Path) -> None:
    report = check(_write(tmp_path, {
        **MINIMAL,
        "antispam": {"antivirus": "yes"},
        "postfix": {"tls_cert": "/etc/ssl/c.pem", "message_size_limit": 1000},
    }))
    assert report.config is None
    assert "postfix.tls_cert, postfix.tls_key: set both or neither" in report.errors
    assert any(e.startswith("postfix.message_size_limit:") for e in report.errors)
    assert any(e.startswith("antispam.antivirus:") for e in report.errors)
