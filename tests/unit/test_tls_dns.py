"""doctor: TLS certificate (#208 U40) and DNS of the domains (U41)."""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_router import dns, tls

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def cert(days: float, names=("mx.example.org",)) -> tls.CertInfo:
    return tls.CertInfo(NOW + timedelta(days=days), list(names))


@pytest.mark.parametrize(("days", "level"), [
    (90, "OK"), (30.5, "OK"), (29, "WARN"), (14.5, "WARN"), (13, "FAIL"), (-1, "FAIL"),
])
def test_validity_thresholds(days, level):
    assert tls.assess(cert(days), None, NOW)[0][0] == level


def test_expired_says_so():
    assert "expired on 2026-12-10" in tls.assess(cert(-1), None, NOW)[0][1]


LE = Path("/etc/letsencrypt/live/mx.example.org/fullchain.pem")
MANUAL = Path("/etc/ssl/shpd/example.org/fullchain.pem")


@pytest.mark.parametrize("days", [-1, 13, 29])
def test_advice_certbot_below_letsencrypt(days):
    """#208 U52: certbot renews what lives below /etc/letsencrypt/."""
    for path in (LE, None):
        text = tls.assess(cert(days), None, NOW, path=path)[0][1]
        assert "certbot" in text and "copy it to" not in text


@pytest.mark.parametrize("days", [-1, 13, 29])
def test_advice_manual_renewal_elsewhere(days):
    """A certificate deployed by hand: renew and copy, never certbot."""
    level, text = tls.assess(cert(days), None, NOW, path=MANUAL)[0]
    assert level in ("WARN", "FAIL")
    assert "certbot" not in text
    assert f"renew the certificate and copy it to {MANUAL}, then systemctl reload postfix" in text
    assert "docs/operations.md → TLS" in text


def test_advice_not_given_while_valid():
    assert tls.assess(cert(90), None, NOW, path=MANUAL) == [
        ("OK", "valid until 2027-03-11 (90 days)")]


def test_letsencrypt_lookalike_is_manual():
    assert tls.by_certbot(Path("/etc/letsencrypt/live/x/fullchain.pem"))
    assert not tls.by_certbot(Path("/etc/letsencrypt-copy/fullchain.pem"))
    assert not tls.by_certbot(MANUAL)


@pytest.mark.parametrize(("names", "host", "covered"), [
    (["mx.example.org"], "MX.example.org", True),
    (["*.example.org"], "mx.example.org", True),
    (["*.example.org"], "a.mx.example.org", False),
    (["*.example.org"], "example.org", False),
    (["other.example.org"], "mx.example.org", False),
])
def test_name_coverage(names, host, covered):
    findings = tls.assess(cert(90, names), host, NOW)
    assert findings[1][0] == ("OK" if covered else "WARN")


def test_parse_openssl_output():
    info = tls.parse_x509_text(
        "notAfter=Mar  1 12:00:00 2027 GMT\n"
        "subject=CN=mx.example.org\n"
        "X509v3 Subject Alternative Name: \n"
        "    DNS:mx.example.org, DNS:Mail.Example.org\n")
    assert info.not_after == datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
    assert info.names == ["mx.example.org", "mail.example.org"]
    info = tls.parse_x509_text("notAfter=Mar  1 12:00:00 2027 GMT\nsubject=O=X,CN=cn.example\n")
    assert info.names == ["cn.example"]


def test_not_configured_and_unreadable(tmp_path: Path):
    [(level, text)] = tls.check(None, "mx.example.org")
    assert level == "WARN" and "postfix.tls_cert" in text
    [(level, text)] = tls.check(tmp_path / "missing.pem", "mx.example.org")
    assert level == "FAIL" and "missing.pem" in text


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_real_certificate(tmp_path: Path):
    """A self-signed certificate for 10 days: FAIL, and the name is checked."""
    crt, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "10",
                    "-subj", "/CN=mx.example.org", "-addext", "subjectAltName=DNS:mx.example.org",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
    findings = tls.check(crt, "other.example.org")
    assert [f[0] for f in findings] == ["FAIL", "WARN"]
    assert f"copy it to {crt}" in findings[0][1]  # not below /etc/letsencrypt/
    assert "(9 days)" in findings[0][1] or "(10 days)" in findings[0][1]
    assert tls.check(crt, "mx.example.org")[1][0] == "OK"


# --- DNS -----------------------------------------------------------------------


def fake_dig(answers: dict[tuple[str, ...], str]):
    def run(argv, **kw):
        assert argv[:4] == ["dig", "+short", "+time=3", "+tries=1"]
        return subprocess.CompletedProcess(argv, 0, answers.get(tuple(argv[4:]), ""), "")
    return run


def test_dns_all_fine():
    run = fake_dig({
        ("MX", "shipard.email"): "10 mx.example.org.\n",
        ("A", "mx.example.org"): "mx.example.org.\n8.8.4.25\n",
        ("-x", "8.8.4.25"): "mx.example.org.\n",
    })
    assert dns.check(["shipard.email"], "mx.example.org", run=run) == [
        ("OK", "DNS shipard.email: MX mx.example.org"),
        ("OK", "DNS PTR 8.8.4.25 → mx.example.org"),
    ]


def test_dns_deviations_are_warnings():
    run = fake_dig({
        ("MX", "a.example"): "10 elsewhere.example.net.\n",
        ("A", "mx.example.org"): "8.8.4.25\n",
        ("AAAA", "mx.example.org"): "2a00:1450::25\n",
        ("-x", "8.8.4.25"): "host-25.isp.example.\n",
    })
    findings = dns.check(["a.example", "b.example"], "mx.example.org", run=run)
    assert [f[0] for f in findings] == ["WARN"] * 4
    text = "\n".join(f[1] for f in findings)
    assert "a.example: MX elsewhere.example.net, not mx.example.org" in text
    assert "b.example: no MX record" in text
    assert "PTR 8.8.4.25 → host-25.isp.example" in text
    assert "PTR 2a00:1450::25 → none" in text


def test_dns_skips_loopback_and_private_addresses():
    run = fake_dig({
        ("MX", "a.example"): "10 mx.example.org.\n",
        ("A", "mx.example.org"): "127.0.1.1\n10.0.0.5\n",
    })
    findings = dns.check(["a.example"], "mx.example.org", run=run)
    assert findings[-1] == ("WARN", "DNS mx.example.org: no public A/AAAA record — "
                                    "reverse DNS not checked")


def test_dns_without_dig_or_hostname():
    def missing(argv, **kw):
        raise FileNotFoundError("dig")
    [(level, text)] = dns.check(["a.example"], "mx.example.org", run=missing)
    assert level == "WARN" and "bind9-dnsutils" in text
    assert dns.check(["a.example"], None)[0][0] == "WARN"
