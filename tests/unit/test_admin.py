"""shipard-mail-router-admin — config-check, lookup show, stats."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from mail_router.admin import explain_address, main, mask_token
from mail_router.lookup import LookupInvalid, LookupTable, lookup_problems, validate_lookup
from mail_router.queue import Queue

REPO = Path(__file__).resolve().parents[2]
TOKEN = "shpd_ak_" + "abcd" * 8

LOOKUP = {
    "_comment": ["comments are allowed"],
    "hosts": ["shipard.email"],
    "data_sources": {
        "firma-xyz": {"api_url": "https://shpd.example.com", "api_token": TOKEN},
        "a3f2-b8c1-d4e7-f9a0": {"api_url": "https://shpd.example.com", "api_token": TOKEN},
        "stara-firma": {"api_url": "https://old.example.com/stara-firma",
                        "api_token": "shpd_mr_" + "ef01" * 8, "target": "legacy"},
    },
}


@pytest.fixture
def setup(tmp_path: Path) -> Path:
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
    return config


# --- lookup validation ------------------------------------------------------


def test_example_lookup_is_valid_but_flags_placeholders() -> None:
    errors, warnings = lookup_problems(json.loads((REPO / "deploy/lookup.example.json").read_text()))
    assert errors == []
    assert warnings == [
        "data_sources.a3f2-b8c1-d4e7-f9a0.api_token: template placeholder, fill in",
        "data_sources.firma-xyz.api_token: template placeholder, fill in",
        "data_sources.stara-firma.api_token: template placeholder, fill in",
    ]


def test_lookup_errors_are_all_listed() -> None:
    errors, _ = lookup_problems({
        "hosts": "shipard.email",
        "data_sources": {"a": {"api_url": ""}, "b": "x"},
    })
    assert errors == [
        "hosts: must be a list of non-empty strings",
        "data_sources.a.api_url: must be a non-empty string",
        "data_sources.a.api_token: must be a non-empty string",
        "data_sources.b: must be an object",
    ]


def test_lookup_warnings() -> None:
    errors, warnings = lookup_problems({
        "hosts": [],
        "data_sources": {"Bad--Id": {"api_url": "shpd.example.com", "api_token": "t"}},
    })
    assert errors == []
    assert warnings == [
        "hosts: empty — every recipient is rejected",
        "data_sources.Bad--Id.api_url: not an http(s) URL",
        "data_sources.Bad--Id: not a valid data source id, unreachable",
    ]


def test_validate_lookup_raises() -> None:
    with pytest.raises(LookupInvalid) as exc:
        validate_lookup([])
    assert exc.value.errors == ["top-level value is not an object"]


def test_lookup_table_refuses_invalid_file(tmp_path: Path) -> None:
    f = tmp_path / "lookup.json"
    f.write_text(json.dumps({"hosts": ["shipard.email"]}))
    with pytest.raises(LookupInvalid):
        LookupTable(f)


# --- config-check -----------------------------------------------------------


def test_config_check_ok(setup: Path, capsys) -> None:
    assert main(["--config", str(setup), "config-check"]) == 0
    out = capsys.readouterr().out
    assert "OK    config" in out
    assert "OK    lookup" in out and "3 DS: 2 shpd, 1 legacy" in out


@pytest.mark.parametrize(("entry", "target"), [
    ({}, "shpd"),
    ({"target": "shpd"}, "shpd"),
    ({"target": "legacy"}, "legacy"),
])
def test_lookup_target(tmp_path: Path, entry: dict, target: str) -> None:
    """Missing target = shpd, the lookups of before #208 U47 stay valid."""
    doc = {"hosts": ["shipard.email"], "data_sources": {
        "firma-xyz": {"api_url": "https://x.example.com", "api_token": "t", **entry}}}
    assert lookup_problems(doc) == ([], [])
    f = tmp_path / "lookup.json"
    f.write_text(json.dumps(doc))
    assert LookupTable(f).resolve("firma-xyz").target == target


@pytest.mark.parametrize("value", ["neco", "LEGACY", "", None, 1])
def test_lookup_unknown_target_is_an_error(value) -> None:
    errors, _ = lookup_problems({"hosts": ["shipard.email"], "data_sources": {
        "firma-xyz": {"api_url": "https://x.example.com", "api_token": "t", "target": value}}})
    assert errors == [f"data_sources.firma-xyz.target: must be one of shpd, legacy (got {value!r})"]


def test_config_check_unknown_target_fails(setup: Path, tmp_path: Path, capsys) -> None:
    doc = json.loads(json.dumps(LOOKUP))
    doc["data_sources"]["firma-xyz"]["target"] = "neco"
    (tmp_path / "lookup.json").write_text(json.dumps(doc))
    assert main(["--config", str(setup), "config-check"]) == 1
    assert ("FAIL  lookup: data_sources.firma-xyz.target: must be one of shpd, legacy "
            "(got 'neco')") in capsys.readouterr().out


def test_config_check_missing_key_fails_with_path(setup: Path, capsys) -> None:
    raw = yaml.safe_load(setup.read_text())
    del raw["queue_db"]
    setup.write_text(yaml.safe_dump(raw))
    assert main(["--config", str(setup), "config-check"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  config: queue_db: required key is missing" in out


def test_config_check_invalid_lookup_fails(setup: Path, tmp_path: Path, capsys) -> None:
    (tmp_path / "lookup.json").write_text("{torn")
    assert main(["--config", str(setup), "config-check", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert result["lookup"]["errors"][0].startswith("invalid JSON")


def test_config_check_unknown_key_is_only_a_warning(setup: Path, capsys) -> None:
    raw = yaml.safe_load(setup.read_text())
    raw["colour"] = "blue"
    setup.write_text(yaml.safe_dump(raw))
    assert main(["--config", str(setup), "config-check"]) == 0
    assert "WARN  config: colour: unknown key (ignored)" in capsys.readouterr().out


# --- lookup show ------------------------------------------------------------


@pytest.fixture
def table(tmp_path: Path) -> LookupTable:
    f = tmp_path / "lookup.json"
    f.write_text(json.dumps(LOOKUP))
    return LookupTable(f, auto_reload=False)


def test_mask_token_never_shows_full_value() -> None:
    masked = mask_token(TOKEN)
    assert masked == "shpd_ak_abcd…"
    assert TOKEN not in masked
    assert mask_token("tok") == "t…"


@pytest.mark.parametrize("address,mailbox", [
    ("firma-xyz@shipard.email", None),
    ("firma-xyz+faktury@shipard.email", "faktury"),
    ("firma-xyz--faktury@SHIPARD.email", "faktury"),
])
def test_show_allowed_domain_known_ds(table: LookupTable, address: str, mailbox) -> None:
    info = explain_address(address, table)
    assert info["domain_allowed"] is True
    assert info["ds_id"] == "firma-xyz"
    assert info["mailbox"] == mailbox
    assert info["ds_found"] is True
    assert info["api_url"] == "https://shpd.example.com"
    assert info["api_token"] == "shpd_ak_abcd…"
    assert info["verdict"] == "OK"


def test_show_domain_not_allowed(table: LookupTable) -> None:
    info = explain_address("firma-xyz@example.com", table)
    assert info["domain_allowed"] is False
    assert info["ds_id"] == "firma-xyz"  # local part is still explained
    assert info["verdict"].startswith("REJECT")


def test_show_unknown_ds(table: LookupTable) -> None:
    info = explain_address("nikdo+x@shipard.email", table)
    assert info["domain_allowed"] is True
    assert info["ds_id"] == "nikdo"
    assert info["ds_found"] is False
    assert info["api_token"] is None
    assert info["verdict"] == "REJECT 550 5.1.1 Unknown recipient"


def test_show_cli_masks_token(setup: Path, capsys) -> None:
    assert main(["--config", str(setup), "lookup", "show", "firma-xyz+a@shipard.email"]) == 0
    out = capsys.readouterr().out
    assert "shpd_ak_abcd…" in out
    assert TOKEN not in out
    assert "target          shpd" in out
    assert "policy verdict  OK" in out


def test_show_cli_legacy_target(setup: Path, capsys) -> None:
    assert main(["--config", str(setup), "lookup", "show", "stara-firma--faktury@shipard.email"]) == 0
    out = capsys.readouterr().out
    assert "target          legacy" in out
    assert "api_url         https://old.example.com/stara-firma" in out
    assert "shpd_mr_ef01…" in out and "ef01" * 8 not in out


# --- stats / status-data ----------------------------------------------------


def test_stats_json(setup: Path, tmp_path: Path, capsys) -> None:
    q = Queue(tmp_path / "queue.db")
    q.enqueue(sender_email="a@b", recipient_email="firma-xyz@shipard.email",
              ds_id="firma-xyz", mailbox=None, idempotency_key="k1", raw_eml=b"x")
    q.close()
    assert main(["--config", str(setup), "stats", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["pending"] == 1
    assert stats["dead_letter"] == 0
    assert stats["oldest_pending_age"] is not None
    assert stats["in_flight_stale"] == 0


def test_stale_in_flight_is_counted(tmp_path: Path) -> None:
    q = Queue(tmp_path / "queue.db")
    q.enqueue(sender_email="a@b", recipient_email="r", ds_id="d", mailbox=None,
              idempotency_key="k1", raw_eml=b"x")
    q._conn.execute(
        "UPDATE queue SET state='in_flight', received_at='2000-01-01 00:00:00'"
    )
    assert q.health()["in_flight_stale"] == 1
    assert q.health()["oldest_pending_age"] is None
    q.close()


def test_status_data(setup: Path, tmp_path: Path, capsys) -> None:
    (tmp_path / "lookup.json.etag").write_text('"abc"\n')
    assert main(["--config", str(setup), "status-data", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["lookup"]["ds_count"] == 3
    assert data["lookup"]["hosts"] == ["shipard.email"]
    assert data["lookup"]["etag"] == '"abc"'
    assert data["lookup"]["sync_configured"] is False
    assert data["queue"]["pending"] == 0


def test_invalid_config_exits_1(setup: Path, capsys) -> None:
    setup.write_text("queue_db: 5\n")
    with pytest.raises(SystemExit) as exc:
        main(["--config", str(setup), "stats"])
    assert exc.value.code == 1
    assert "policy_socket: required key is missing" in capsys.readouterr().err
