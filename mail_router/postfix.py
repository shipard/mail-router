"""The Postfix keys the router manages (#208 D17, D18, U35, U36).

:func:`desired_keys` is the one place that says what ``main.cf`` must
contain: ``shpd-mail postfix check``, ``shpd-mail postfix apply`` and
``doctor`` all compare against it. Every other key of ``main.cf`` belongs to
the administrator and is never touched.

``apply`` changes only keys that differ, with a backup of ``main.cf`` first;
when ``postfix check`` fails afterwards, the backup is put back. Postfix is
reloaded by ``apply`` only — never by lookup-sync, which only warns when the
domains of the lookup and ``virtual_mailbox_domains`` drift apart.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Config
from .lookup import LookupInvalid, validate_lookup

MAIN_CF = Path("/etc/postfix/main.cf")
#: rspamd proxy worker in milter mode (deploy/rspamd/local.d/worker-proxy.inc).
MILTER = "inet:127.0.0.1:11332"
BACKUP_PREFIX = "main.cf.shpd-mail-"

Runner = Callable[..., subprocess.CompletedProcess]


class PostfixError(Exception):
    """The keys cannot be computed or applied; the message says why."""


def chroot_path(path: Path) -> str:
    """Postfix (chrooted in /var/spool/postfix) sees /run/shipard-mail-router
    through the bind mount at /var/run/shipard-mail-router (deploy/fstab)."""
    text = str(path)
    return "/var" + text if text.startswith("/run/") else text


def lookup_hosts(lookup_file: Path) -> list[str]:
    """``hosts`` of the lookup, lower-case and sorted; an empty or broken
    lookup is an error — never an empty ``virtual_mailbox_domains``."""
    try:
        payload = validate_lookup(json.loads(Path(lookup_file).read_text()))
    except OSError as exc:
        raise PostfixError(f"{lookup_file}: {exc.strerror or exc}") from None
    except (ValueError, LookupInvalid) as exc:
        raise PostfixError(f"{lookup_file}: invalid lookup ({exc})") from None
    hosts = sorted({h.strip().lower() for h in payload["hosts"]})
    if not hosts:
        raise PostfixError(f"{lookup_file}: no hosts — Postfix would accept no domain")
    return hosts


def desired_keys(config: Config, hosts: Iterable[str]) -> dict[str, str]:
    """Every managed key with the value it must have."""
    domains = sorted({h.strip().lower() for h in hosts if h.strip()})
    if not domains:
        raise PostfixError("the lookup has no hosts — Postfix would accept no domain")
    policy = chroot_path(config.policy_socket)
    keys = {
        "virtual_mailbox_domains": ", ".join(domains),
        "virtual_transport": f"lmtp:unix:{chroot_path(config.lmtp_socket)}",
        "smtpd_recipient_restrictions": (
            f"permit_mynetworks, reject_unauth_destination, check_policy_service unix:{policy}"
        ),
        # Second policy request (U37): always DUNNO, gives the queue ID.
        "smtpd_end_of_data_restrictions": (
            f"check_policy_service {{ unix:{policy}, default_action=DUNNO }}"
        ),
        "smtpd_milters": MILTER,
        # Local submissions (sendmail) are not scanned.
        "non_smtpd_milters": "",
        # rspamd down = mail flows unscanned rather than stops (D16).
        "milter_default_action": "accept",
        "milter_protocol": "6",
        "message_size_limit": str(config.postfix.message_size_limit),
    }
    if config.postfix.tls_cert is not None and config.postfix.tls_key is not None:
        keys["smtpd_tls_cert_file"] = str(config.postfix.tls_cert)
        keys["smtpd_tls_key_file"] = str(config.postfix.tls_key)
    return keys


def normalize(value: str) -> list[str]:
    """Tokens of a value: Postfix treats commas and whitespace alike and
    ``postconf`` joins continuation lines."""
    return re.sub(r"([{}])", r" \1 ", value.replace(",", " ")).split()


@dataclass(frozen=True)
class Change:
    key: str
    current: str | None  # None = postconf does not know the key
    desired: str

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "current": self.current, "desired": self.desired}


def diff(current: dict[str, str | None], desired: dict[str, str]) -> list[Change]:
    return [
        Change(key, current.get(key), value)
        for key, value in desired.items()
        if current.get(key) is None or normalize(current[key] or "") != normalize(value)
    ]


@dataclass
class Postconf:
    """The Postfix commands :func:`apply` needs; tests replace ``run``."""

    main_cf: Path = MAIN_CF
    postconf: str = "postconf"
    postfix: str = "postfix"
    reload_cmd: tuple[str, ...] = ("systemctl", "reload", "postfix")
    run: Runner = field(default=subprocess.run)

    def _run(self, argv: list[str]) -> subprocess.CompletedProcess:
        try:
            return self.run(argv, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise PostfixError(f"{argv[0]}: {exc}") from None

    def get(self, keys: Iterable[str]) -> dict[str, str | None]:
        """Effective values (defaults included); unknown keys are absent."""
        keys = list(keys)
        result = self._run([self.postconf, *keys])
        values: dict[str, str | None] = {}
        for line in result.stdout.splitlines():
            name, sep, value = line.partition(" = ")
            if not sep:
                name, sep, value = line.partition(" =")
            if sep and name.strip() in keys:
                values[name.strip()] = value.strip()
        if result.returncode != 0 and not values:
            raise PostfixError(f"postconf failed: {(result.stderr or '').strip()}")
        return values

    def set(self, values: dict[str, str]) -> None:
        result = self._run([self.postconf, "-e", *(f"{k}={v}" for k, v in values.items())])
        if result.returncode != 0:
            raise PostfixError(f"postconf -e failed: {(result.stderr or '').strip()}")

    def check(self) -> tuple[bool, str]:
        result = self._run([self.postfix, "check"])
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        return result.returncode == 0, output

    def reload(self) -> None:
        result = self._run(list(self.reload_cmd))
        if result.returncode != 0:
            raise PostfixError(f"{' '.join(self.reload_cmd)} failed: "
                               f"{(result.stderr or '').strip()}")


def check(config: Config, pc: Postconf) -> list[Change]:
    """What ``apply`` would change (``check``, ``doctor``)."""
    desired = desired_keys(config, lookup_hosts(config.lookup_file))
    return diff(pc.get(desired), desired)


@dataclass
class ApplyResult:
    changes: list[Change]
    backup: Path | None


def apply(config: Config, pc: Postconf, *, now: datetime | None = None) -> ApplyResult:
    """Back up main.cf, ``postconf -e`` the differing keys, ``postfix check``,
    reload. A failure after the backup puts it back and raises."""
    desired = desired_keys(config, lookup_hosts(config.lookup_file))
    changes = diff(pc.get(desired), desired)
    if not changes:
        return ApplyResult([], None)
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = pc.main_cf.with_name(BACKUP_PREFIX + stamp)
    shutil.copy2(pc.main_cf, backup)
    try:
        pc.set({c.key: c.desired for c in changes})
        ok, output = pc.check()
        if not ok:
            raise PostfixError(f"postfix check failed: {output or '(no output)'}")
    except PostfixError as exc:
        shutil.copy2(backup, pc.main_cf)
        raise PostfixError(f"{exc} — {pc.main_cf} restored from {backup}") from None
    pc.reload()
    return ApplyResult(changes, backup)


def domains_out_of_sync(hosts: Iterable[str], pc: Postconf) -> tuple[int, int] | None:
    """(lookup hosts missing in Postfix, Postfix domains not in the lookup);
    ``None`` when they agree. lookup-sync logs it, never reloads (U36)."""
    current = pc.get(["virtual_mailbox_domains"]).get("virtual_mailbox_domains") or ""
    postfix = {d.lower() for d in normalize(current)}
    lookup = {h.strip().lower() for h in hosts if h.strip()}
    missing, extra = len(lookup - postfix), len(postfix - lookup)
    return (missing, extra) if missing or extra else None
