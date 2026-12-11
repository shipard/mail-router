"""DNS of the router's domains (#208 D21, U41) for ``doctor``.

Every domain of the lookup should have an MX pointing to Postfix's
``myhostname``, and the public address of ``myhostname`` (its A/AAAA
records) a PTR back to it. Any deviation is only a warning: the DNS may be
managed elsewhere on purpose, and mail keeps flowing. Uses ``dig``
(bind9-dnsutils) through the system resolver.
"""

from __future__ import annotations

import ipaddress
import subprocess
from collections.abc import Callable, Iterable

Runner = Callable[..., subprocess.CompletedProcess]
Finding = tuple[str, str]


class DigError(Exception):
    pass


def dig(args: list[str], run: Runner = subprocess.run) -> list[str]:
    try:
        result = run(["dig", "+short", "+time=3", "+tries=1", *args],
                     capture_output=True, text=True, timeout=15, check=False)
    except FileNotFoundError:
        raise DigError("dig is not installed (bind9-dnsutils)") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise DigError(f"dig: {exc}") from None
    if result.returncode != 0:
        raise DigError(f"dig {' '.join(args)}: exit {result.returncode}")
    # +short may print comments (";; connection timed out") on failure.
    return [line.strip() for line in result.stdout.splitlines()
            if line.strip() and not line.startswith(";")]


def _is_public(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_global
    except ValueError:
        return False


def _name(value: str) -> str:
    return value.strip().rstrip(".").lower()


def check(domains: Iterable[str], hostname: str | None, *,
          run: Runner = subprocess.run) -> list[Finding]:
    if not hostname:
        return [("WARN", "DNS not checked: Postfix myhostname unknown")]
    host = _name(hostname)
    findings: list[Finding] = []
    try:
        for domain in sorted({_name(d) for d in domains if d.strip()}):
            mx = [_name(r.split()[-1]) for r in dig(["MX", domain], run) if r.split()]
            if not mx:
                findings.append(("WARN", f"DNS {domain}: no MX record — mail goes to its "
                                         f"A record; expected MX {host}"))
            elif host in mx:
                findings.append(("OK", f"DNS {domain}: MX {host}"))
            else:
                findings.append(("WARN", f"DNS {domain}: MX {', '.join(mx)}, not {host} "
                                         "(myhostname of Postfix)"))
        # Only public addresses: the resolver may synthesise 127.0.1.1 for
        # the local host name, and CNAME targets are names, not addresses.
        addresses = [a for rtype in ("A", "AAAA") for a in dig([rtype, host], run)
                     if _is_public(a)]
        if not addresses:
            findings.append(("WARN", f"DNS {host}: no public A/AAAA record — "
                                     "reverse DNS not checked"))
        for address in addresses:
            ptr = [_name(p) for p in dig(["-x", address], run)]
            if host in ptr:
                findings.append(("OK", f"DNS PTR {address} → {host}"))
            else:
                findings.append(("WARN", f"DNS PTR {address} → {', '.join(ptr) or 'none'}, "
                                         f"expected {host} (receiving servers distrust "
                                         "mismatched reverse DNS)"))
    except DigError as exc:
        findings.append(("WARN", f"DNS not checked: {exc}"))
    return findings
