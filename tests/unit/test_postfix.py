"""Managed Postfix keys (#208 D17, D18, U35, U36): one computation for
check, apply and doctor; apply over a fake postconf, backup restored."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml

from mail_router import admin, postfix
from mail_router.admin import main
from mail_router.config import Config
from mail_router.lookup_sync import sync_once

POLICY = "/var/run/shipard-mail-router/policy.sock"


def _config(tmp_path: Path, hosts: list[str], **sections) -> Path:
    lookup = tmp_path / "lookup.json"
    lookup.write_text(json.dumps({
        "hosts": hosts,
        "data_sources": {"firma-xyz": {"api_url": "https://h", "api_token": "t"}},
    }))
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "policy_socket": "/run/shipard-mail-router/policy.sock",
        "lmtp_socket": "/run/shipard-mail-router/lmtp.sock",
        "queue_db": str(tmp_path / "queue.db"),
        "lookup_file": str(lookup),
        "alerts": {"enabled": False},
        **sections,
    }))
    return path


class FakePostfix:
    """postconf / postfix check / systemctl reload over a dict and a file."""

    def __init__(self, main_cf: Path, values: dict[str, str], check_ok: bool = True) -> None:
        self.main_cf = main_cf
        self.values = dict(values)
        self.check_ok = check_ok
        self.calls: list[list[str]] = []
        self._write()

    # One key per line; a multi-line value is stored with escaped newlines,
    # postconf prints it joined with spaces as the real one does.
    def _write(self) -> None:
        self.main_cf.write_text("".join(
            f"{k} = {v}".replace("\n", "\\n") + "\n" for k, v in self.values.items()))

    def _read(self) -> None:
        self.values = {}
        for line in self.main_cf.read_text().splitlines():
            k, _, v = line.partition(" = ")
            self.values[k] = v.replace("\\n", "\n")

    def run(self, argv, **kw) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        out, rc = "", 0
        if argv[0] == "postconf" and argv[1:2] == ["-e"]:
            for item in argv[2:]:
                k, _, v = item.partition("=")
                self.values[k] = v
            self._write()
        elif argv[0] == "postconf":
            self._read()
            out = "".join(f"{k} = {' '.join(self.values[k].split())}\n"
                          for k in argv[1:] if k in self.values)
        elif argv[:2] == ["postfix", "check"]:
            rc = 0 if self.check_ok else 1
            out = "" if self.check_ok else "postfix/postfix-script: fatal: bad main.cf"
        return subprocess.CompletedProcess(argv, rc, out, "")

    def postconf(self) -> postfix.Postconf:
        return postfix.Postconf(main_cf=self.main_cf, run=self.run)


def desired(tmp_path: Path, hosts=("shipard.email",), **sections) -> dict[str, str]:
    config = Config.load(_config(tmp_path, list(hosts), **sections))
    return postfix.desired_keys(config, postfix.lookup_hosts(config.lookup_file))


# --- the computation ---------------------------------------------------------


def test_desired_keys(tmp_path: Path):
    keys = desired(tmp_path, hosts=["b.example", "A.example", "a.example"])
    assert keys == {
        "virtual_mailbox_domains": "a.example, b.example",
        "virtual_transport": "lmtp:unix:/var/run/shipard-mail-router/lmtp.sock",
        "smtpd_recipient_restrictions":
            f"permit_mynetworks, reject_unauth_destination, check_policy_service unix:{POLICY}",
        "smtpd_end_of_data_restrictions":
            f"check_policy_service {{ unix:{POLICY}, default_action=DUNNO }}",
        "smtpd_milters": "inet:127.0.0.1:11332",
        "non_smtpd_milters": "",
        "milter_default_action": "accept",
        "milter_protocol": "6",
        "message_size_limit": "26214400",
    }


def test_desired_keys_with_tls_and_size(tmp_path: Path):
    keys = desired(tmp_path, postfix={
        "tls_cert": "/etc/letsencrypt/live/mx/fullchain.pem",
        "tls_key": "/etc/letsencrypt/live/mx/privkey.pem", "message_size_limit": 10485760})
    assert keys["smtpd_tls_cert_file"] == "/etc/letsencrypt/live/mx/fullchain.pem"
    assert keys["smtpd_tls_key_file"] == "/etc/letsencrypt/live/mx/privkey.pem"
    assert keys["message_size_limit"] == "10485760"


def test_disabled_antivirus_changes_no_postfix_key(tmp_path: Path):
    """The milter stays: rspamd itself skips the antivirus."""
    assert desired(tmp_path, antispam={"antivirus": False}) == desired(tmp_path)


def test_empty_lookup_is_an_error(tmp_path: Path):
    with pytest.raises(postfix.PostfixError, match="no hosts"):
        desired(tmp_path, hosts=[])
    config = Config.load(_config(tmp_path, ["x.example"]))
    with pytest.raises(postfix.PostfixError, match="no hosts"):
        postfix.desired_keys(config, [])
    config.lookup_file.write_text("{broken")
    with pytest.raises(postfix.PostfixError, match="invalid lookup"):
        postfix.lookup_hosts(config.lookup_file)


def test_normalize_ignores_layout():
    assert postfix.normalize("a,b,  c\n  d") == postfix.normalize("a, b, c, d")
    assert postfix.normalize("x {unix:/p,default_action=DUNNO}") == \
        postfix.normalize("x { unix:/p, default_action=DUNNO }")
    assert postfix.normalize("a, b") != postfix.normalize("b, a")


# --- check and apply over a fake postconf ------------------------------------


@pytest.fixture
def setup(tmp_path: Path, monkeypatch):
    config_path = _config(tmp_path, ["shipard.email"])
    want = desired(tmp_path)
    fake = FakePostfix(tmp_path / "main.cf", {
        **want,
        "myhostname": "mx.example.org",
        # Same value, other layout: not a difference.
        "smtpd_recipient_restrictions":
            f"permit_mynetworks,\n    reject_unauth_destination,check_policy_service unix:{POLICY}",
        # Changed by hand.
        "milter_default_action": "tempfail",
    })
    monkeypatch.setattr(admin, "postconf_factory", fake.postconf)
    return {"config": config_path, "fake": fake, "want": want, "tmp": tmp_path}


def test_check_shows_the_difference(setup, capsys):
    args = ["--config", str(setup["config"])]
    assert main([*args, "postfix-check"]) == 1
    assert capsys.readouterr().out == "milter_default_action: tempfail → accept\n"
    assert main([*args, "postfix-check", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["changes"] == [{"key": "milter_default_action", "current": "tempfail",
                                "desired": "accept"}]
    assert not any(c[:2] == ["postconf", "-e"] for c in setup["fake"].calls)


def test_check_unknown_and_empty_values(setup, capsys):
    fake = setup["fake"]
    del fake.values["smtpd_end_of_data_restrictions"]
    fake.values["non_smtpd_milters"] = "inet:127.0.0.1:11332"
    fake._write()
    assert main(["--config", str(setup["config"]), "postfix-check"]) == 1
    out = capsys.readouterr().out
    assert "smtpd_end_of_data_restrictions: (unknown key) → check_policy_service" in out
    assert "non_smtpd_milters: inet:127.0.0.1:11332 → (empty)" in out


def test_apply_backs_up_sets_only_differences_and_reloads(setup, capsys):
    fake = setup["fake"]
    before = fake.main_cf.read_text()
    assert main(["--config", str(setup["config"]), "postfix-apply"]) == 0
    sets = [c for c in fake.calls if c[:2] == ["postconf", "-e"]]
    assert sets == [["postconf", "-e", "milter_default_action=accept"]]
    assert ["postfix", "check"] in fake.calls
    assert fake.calls[-1] == ["systemctl", "reload", "postfix"]
    [backup] = setup["tmp"].glob("main.cf.shpd-mail-*")
    assert backup.read_text() == before
    assert fake.values["myhostname"] == "mx.example.org"  # foreign keys untouched
    assert "backup:" in capsys.readouterr().out

    fake.calls.clear()
    assert main(["--config", str(setup["config"]), "postfix-check"]) == 0
    assert main(["--config", str(setup["config"]), "postfix-apply"]) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert not any(c[0] != "postconf" for c in fake.calls)  # no reload without change


def test_apply_restores_backup_when_postfix_check_fails(setup, capsys):
    fake = setup["fake"]
    fake.check_ok = False
    before = fake.main_cf.read_text()
    assert main(["--config", str(setup["config"]), "postfix-apply"]) == 1
    err = capsys.readouterr().err
    assert "postfix check failed" in err and "restored from" in err
    assert fake.main_cf.read_text() == before
    assert ["systemctl", "reload", "postfix"] not in fake.calls


def test_apply_refuses_empty_lookup(setup, capsys):
    lookup = Config.load(setup["config"]).lookup_file
    lookup.write_text(json.dumps({"hosts": [], "data_sources": {}}))
    before = setup["fake"].main_cf.read_text()
    assert main(["--config", str(setup["config"]), "postfix-apply"]) == 1
    assert "no hosts" in capsys.readouterr().err
    assert setup["fake"].main_cf.read_text() == before
    assert not list(setup["tmp"].glob("main.cf.shpd-mail-*"))


def test_apply_backup_name(tmp_path: Path):
    config = Config.load(_config(tmp_path, ["shipard.email"]))
    fake = FakePostfix(tmp_path / "main.cf", {})
    result = postfix.apply(config, fake.postconf(),
                           now=datetime(2026, 12, 11, 9, 30, 5, tzinfo=UTC))
    assert result.backup == tmp_path / "main.cf.shpd-mail-20261211T093005Z"
    assert len(result.changes) == len(postfix.desired_keys(config, ["shipard.email"]))


# --- lookup-sync: domains out of sync (U36) ------------------------------------


def _sync(tmp_path: Path, hosts: list[str], postfix_domains: str, caplog) -> int:
    config = Config.load(_config(tmp_path, ["old.example"], lookup_sync={
        "url": "https://h.example/api/v1/_hosting/mail/lookup", "api_key": "shpd_hk_x"}))
    fake = FakePostfix(tmp_path / "main.cf", {"virtual_mailbox_domains": postfix_domains})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"hosts": hosts, "data_sources": {}},
                              headers={"ETag": '"v2"'})

    caplog.set_level(logging.DEBUG)
    rc = sync_once(config, client=httpx.Client(transport=httpx.MockTransport(handler)),
                   postconf=fake.postconf())
    assert not any(c[:2] == ["postconf", "-e"] for c in fake.calls)  # never changes Postfix
    assert not any(c[0] == "systemctl" for c in fake.calls)
    return rc


def test_lookup_sync_warns_when_domains_differ(tmp_path: Path, caplog):
    assert _sync(tmp_path, ["a.example", "new.example"], "a.example, gone.example", caplog) == 0
    [rec] = [r for r in caplog.records if r.msg == "postfix_domains_out_of_sync"]
    assert rec.levelno == logging.WARNING
    assert (rec.missing_in_postfix, rec.extra_in_postfix) == (1, 1)


def test_lookup_sync_quiet_when_domains_match(tmp_path: Path, caplog):
    assert _sync(tmp_path, ["B.example", "a.example"], "a.example,b.example", caplog) == 0
    assert not [r for r in caplog.records if r.msg == "postfix_domains_out_of_sync"]


def test_lookup_sync_without_postconf_is_fine(tmp_path: Path, caplog):
    config = Config.load(_config(tmp_path, ["old.example"], lookup_sync={
        "url": "https://h.example/x", "api_key": "shpd_hk_x"}))

    def missing(argv, **kw):
        raise FileNotFoundError(argv[0])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"hosts": ["a.example"], "data_sources": {}})

    caplog.set_level(logging.DEBUG)
    assert sync_once(config, client=httpx.Client(transport=httpx.MockTransport(handler)),
                     postconf=postfix.Postconf(run=missing)) == 0
    assert [r.msg for r in caplog.records if r.msg.startswith("postfix_domains")] == [
        "postfix_domains_unknown"]
