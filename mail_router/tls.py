"""The TLS certificate of Postfix (#208 D21, U40) for ``doctor``.

The certificate is read with ``openssl x509`` (no extra Python dependency);
:func:`assess` is a pure function of its end date and names, so the rules
are tested without files. Less than :data:`FAIL_DAYS` to expiry is a
failure, less than :data:`WARN_DAYS` a warning (certbot renews 30 days
before), a certificate that does not cover Postfix's ``myhostname`` is a
warning. The advice depends on where the certificate lives: under
:data:`CERTBOT_DIR` certbot renews it, anywhere else it was deployed by hand
and is renewed by copying a new one (docs/operations.md → TLS, U52).
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

FAIL_DAYS = 14
WARN_DAYS = 30
#: Certificates below this directory are renewed by certbot.
CERTBOT_DIR = Path("/etc/letsencrypt")

Runner = Callable[..., subprocess.CompletedProcess]
#: One doctor line: OK / WARN / FAIL and the text.
Finding = tuple[str, str]


class CertError(Exception):
    pass


@dataclass(frozen=True)
class CertInfo:
    not_after: datetime
    names: list[str]  # DNS names of subjectAltName, else the subject CN


def read_cert(path: Path, run: Runner = subprocess.run) -> CertInfo:
    argv = ["openssl", "x509", "-in", str(path), "-noout", "-enddate", "-subject",
            "-nameopt", "RFC2253", "-ext", "subjectAltName"]
    try:
        result = run(argv, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CertError(f"openssl: {exc}") from None
    if result.returncode != 0:
        raise CertError((result.stderr or "openssl x509 failed").strip().splitlines()[-1])
    return parse_x509_text(result.stdout)


def parse_x509_text(text: str) -> CertInfo:
    m = re.search(r"^notAfter=(.+)$", text, re.M)
    if not m:
        raise CertError("no notAfter in the certificate")
    try:
        not_after = datetime.strptime(" ".join(m.group(1).split()), "%b %d %H:%M:%S %Y %Z")
    except ValueError:
        raise CertError(f"cannot read notAfter {m.group(1)!r}") from None
    names = [n.lower() for n in re.findall(r"DNS:([^,\s]+)", text)]
    if not names:
        cn = re.search(r"^subject=.*?\bCN=([^,]+)", text, re.M)
        names = [cn.group(1).strip().lower()] if cn else []
    return CertInfo(not_after.replace(tzinfo=UTC), names)


def covers(names: list[str], hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    for name in names:
        if name == host:
            return True
        if name.startswith("*.") and "." in host and host.split(".", 1)[1] == name[2:]:
            return True
    return False


def by_certbot(path: Path | None) -> bool:
    """Is the certificate one certbot renews (a path below /etc/letsencrypt/)?"""
    return path is None or path.is_relative_to(CERTBOT_DIR)


def assess(info: CertInfo, hostname: str | None, now: datetime | None = None,
           *, path: Path | None = None) -> list[Finding]:
    """``path`` picks the renewal advice: certbot below :data:`CERTBOT_DIR`
    (also when unknown), manual renewal anywhere else."""
    now = now or datetime.now(UTC)
    days = (info.not_after - now).total_seconds() / 86400
    until = f"{info.not_after:%Y-%m-%d}"
    manual = (None if by_certbot(path) else
              f"renew the certificate and copy it to {path}, then systemctl reload postfix; "
              "docs/operations.md → TLS (manually deployed certificate)")
    if days < 0:
        findings = [("FAIL", f"expired on {until} — "
                             + (manual or "certbot renew; docs/operations.md → TLS"))]
    elif days < FAIL_DAYS:
        findings = [("FAIL", f"expires on {until} ({int(days)} days) — "
                             + (manual or "certbot renew is not working; "
                                          "docs/operations.md → TLS"))]
    elif days < WARN_DAYS:
        findings = [("WARN", f"expires on {until} ({int(days)} days) — "
                             + (manual or "certbot should have renewed it; "
                                          "systemctl status certbot.timer"))]
    else:
        findings = [("OK", f"valid until {until} ({int(days)} days)")]
    if hostname:
        if covers(info.names, hostname):
            findings.append(("OK", f"covers myhostname {hostname}"))
        else:
            findings.append(("WARN", f"does not cover myhostname {hostname} "
                                     f"(names: {', '.join(info.names) or '-'})"))
    return findings


def check(path: Path | None, hostname: str | None, *, run: Runner = subprocess.run,
          now: datetime | None = None) -> list[Finding]:
    """Doctor lines for ``postfix.tls_cert``, prefixed with the path."""
    if path is None:
        return [("WARN", "TLS certificate not managed (no postfix.tls_cert in config.yaml) "
                         "— docs/operations.md → TLS")]
    try:
        info = read_cert(path, run)
    except CertError as exc:
        return [("FAIL", f"TLS certificate {path}: {exc}")]
    return [(level, f"TLS certificate {path}: {text}") for level, text in
            assess(info, hostname, now, path=path)]
