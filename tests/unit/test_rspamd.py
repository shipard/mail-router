import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from mail_router import rspamd
from mail_router.admin import main

T = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def row(offset: int = 0, sender: str = "alice@example.org",
        rcpt: str = "firma-xyz@shipard.email", action: str = "reject", **extra) -> dict:
    return {"unix_time": int(T.timestamp()) + offset, "sender_smtp": sender,
            "rcpt_smtp": [rcpt], "action": action, "score": 16.0, "required_score": 15,
            "symbols": {}, **extra}


def test_find_matches_sender_recipient_and_time():
    rows = [row(-600), row(5, action="add header"), row(30, sender="bob@example.org"),
            row(2, rcpt="other@shipard.email")]
    scan = rspamd.find(rows, sender="ALICE@example.org", recipients={"firma-xyz@shipard.email"},
                       at=T, window=timedelta(minutes=2))
    assert scan is not None and scan.action == "add header"


def test_find_tells_apart_messages_of_one_second_by_size():
    """GTUBE, EICAR and a clean message from one sender in one second: the
    size of END-OF-MESSAGE picks the right row; GTUBE is not in history."""
    rows = [row(0, action="no action", size=388), row(0, action="reject", size=768)]
    kw = dict(sender="alice@example.org", recipients={"firma-xyz@shipard.email"}, at=T,
              window=timedelta(minutes=2))
    assert rspamd.find(rows, size=768, **kw).action == "reject"
    assert rspamd.find(rows, size=388, **kw).action == "no action"
    assert rspamd.find(rows, size=317, **kw) is None
    assert rspamd.find([row(0, action="reject")], size=317, **kw).action == "reject"


def test_find_nothing_outside_the_window_or_broken_rows():
    rows = [row(-600), {"unix_time": "x"}, {"sender_smtp": "alice@example.org"}]
    assert rspamd.find(rows, sender="alice@example.org", recipients={"firma-xyz@shipard.email"},
                       at=T, window=timedelta(minutes=2)) is None


def test_scan_viruses_and_top_symbols():
    scan = rspamd.find([row(symbols={
        "CLAM_VIRUS": {"score": 0, "options": ["Eicar-Signature"]},
        "CLAM_VIRUS_FAIL": {"score": 0, "options": ["failed"]},
        **{f"S{i}": {"score": i} for i in range(1, 8)},
        "NEG": {"score": -1},
    })], sender="alice@example.org", recipients=set(), at=T, window=timedelta(minutes=2))
    assert scan.viruses == ["Eicar-Signature"]
    assert scan.symbols == ["S7(7)", "S6(6)", "S5(5)", "S4(4)", "S3(3)"]
    assert scan.as_dict()["score"] == 16.0


def test_history_fetch_and_cache():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(200, json={"version": 2, "rows": [row(), "junk"]})

    h = rspamd.History(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert len(h.rows()) == 1
    assert h.rows() is h.rows()
    assert [str(u) for u in calls] == ["http://127.0.0.1:11334/history"]


def test_history_unavailable_is_none_with_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    h = rspamd.History(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert h.rows() is None
    assert "ConnectError" in h.error

    h = rspamd.History(client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(403, text="forbidden"))))
    assert h.rows() is None and h.error


# ---------------------------------------------------------------------------
# configuration files (U31–U34)
# ---------------------------------------------------------------------------

SOURCE = Path(__file__).resolve().parents[2] / "deploy" / "rspamd" / "local.d"
MARK = ("# spravuje shpd-mail, přepíše upgrade; vlastní úpravy do "
        "/etc/rspamd/override.d/")


def test_repository_owns_the_required_files():
    assert set(rspamd.managed_names(SOURCE)) >= {
        "actions.conf", "greylist.conf", "redis.conf", "options.inc", "worker-proxy.inc",
        "milter_headers.conf", "antivirus.conf"}
    for name in rspamd.managed_names(SOURCE):
        assert (SOURCE / name).read_text().startswith(MARK + "\n"), name


def _setting(name: str, key: str) -> str | None:
    m = re.search(rf"^\s*{re.escape(key)}\s*=\s*(.+?);", (SOURCE / name).read_text(), re.M)
    return m.group(1).strip() if m else None


def test_actions_and_greylisting():
    """U32: thresholds live in actions.conf, greylisting is off."""
    assert _setting("actions.conf", "reject") == "15"
    assert _setting("actions.conf", "add_header") == "6"
    assert _setting("actions.conf", "greylist") == "null"
    assert _setting("greylist.conf", "enabled") == "false"


def test_milter_dns_and_headers():
    assert _setting("worker-proxy.inc", "bind_socket") == '"127.0.0.1:11332"'
    assert _setting("worker-proxy.inc", "self_scan") == "yes"
    assert '"127.0.0.1:53"' in (SOURCE / "options.inc").read_text()
    headers = (SOURCE / "milter_headers.conf").read_text()
    for routine in ("x-spamd-result", "x-spamd-bar", "spam-header"):
        block = re.search(rf"{routine} \{{(.*?)\}}", headers, re.S)
        assert block and "remove = 0;" in block.group(1), routine
    assert 'header = "X-Spam";' in headers
    assert _setting("milter_headers.conf", "skip_local") == "false"


def test_antivirus_rejects_and_can_be_disabled(tmp_path: Path):
    assert _setting("antivirus.conf", "action") == '"reject"'
    assert _setting("antivirus.conf", "scan_mime_parts") == "true"
    on = rspamd.expected_files(SOURCE, antivirus=True)["antivirus.conf"]
    off = rspamd.expected_files(SOURCE, antivirus=False)["antivirus.conf"].decode()
    assert on == (SOURCE / "antivirus.conf").read_bytes()
    assert off.startswith(MARK)
    assert off.rstrip().endswith("enabled = false;")
    assert "clamav {" not in off


def test_install_compare_and_foreign_files(tmp_path: Path):
    target = tmp_path / "local.d"
    target.mkdir()
    (target / "mine.conf").write_text("admin's own\n")
    assert set(rspamd.compare(SOURCE, target, antivirus=True).values()) == {"missing"}

    changed = rspamd.install_files(SOURCE, target, antivirus=True)
    assert changed == rspamd.managed_names(SOURCE)
    assert (target / "mine.conf").read_text() == "admin's own\n"  # never touched
    assert oct((target / "actions.conf").stat().st_mode & 0o777) == "0o644"
    assert set(rspamd.compare(SOURCE, target, antivirus=True).values()) == {"ok"}
    assert rspamd.install_files(SOURCE, target, antivirus=True) == []

    (target / "actions.conf").write_text("reject = 99;\n")
    states = rspamd.compare(SOURCE, target, antivirus=True)
    assert states["actions.conf"] == "differs"
    assert rspamd.compare(SOURCE, target, antivirus=False)["antivirus.conf"] == "differs"
    assert rspamd.install_files(SOURCE, target, antivirus=False) == [
        "actions.conf", "antivirus.conf"]
    assert not list(target.glob(".*"))  # no temp files left


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "policy_socket": "/run/x/policy.sock", "lmtp_socket": "/run/x/lmtp.sock",
        "queue_db": str(tmp_path / "q.db"), "lookup_file": str(tmp_path / "lookup.json"),
        "antispam": {"antivirus": False},
    }))
    return path


def test_admin_verbs(config: Path, tmp_path: Path, capsys):
    target = tmp_path / "etc"
    args = ["--config", str(config)]
    src = ["--source", str(SOURCE), "--target", str(target)]
    assert main([*args, "rspamd-files", *src, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["antivirus"] is False and set(data["files"].values()) == {"missing"}

    assert main([*args, "rspamd-install", *src]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {"antivirus": False, "changed": rspamd.managed_names(SOURCE)}
    assert "enabled = false;" in (target / "antivirus.conf").read_text()

    assert main([*args, "rspamd-files", *src]) == 0
    assert all(line.startswith("ok ") for line in capsys.readouterr().out.splitlines())
