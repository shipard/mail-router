"""deploy/systemd — dependencies between the target and the three services."""

from __future__ import annotations

from pathlib import Path

import pytest

SYSTEMD = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
TARGET = "shipard-mail-router.target"
SERVICES = [f"shipard-mail-router-{s}.service" for s in ("policy", "receiver", "worker")]


def unit_values(name: str, section: str, key: str) -> list[str]:
    """All space-separated values of `key` in `[section]`, continuations joined."""
    text = (SYSTEMD / name).read_text().replace("\\\n", " ")
    values: list[str] = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            continue
        k, _, v = line.partition("=")
        if current == section and k.strip() == key:
            values.extend(v.split())
    return values


def test_target_wants_services_not_requires():
    # Requires= would stop the target — and through PartOf= policy and
    # receiver — whenever one service (typically the worker) is stopped.
    assert unit_values(TARGET, "Unit", "Requires") == []
    assert unit_values(TARGET, "Unit", "BindsTo") == []
    assert sorted(unit_values(TARGET, "Unit", "Wants")) == sorted(SERVICES)
    assert sorted(unit_values(TARGET, "Unit", "After")) == sorted(SERVICES)


@pytest.mark.parametrize("service", SERVICES)
def test_service_part_of_target(service):
    # Stop and restart of the target still cover all three services.
    assert unit_values(service, "Unit", "PartOf") == [TARGET]
    assert unit_values(service, "Install", "WantedBy") == [TARGET]


ONESHOTS = ["shipard-mail-router-lookup-sync.service", "shipard-mail-router-report.service"]


@pytest.mark.parametrize("unit", ONESHOTS)
def test_oneshots_write_the_state_directory(unit):
    # lookup-sync.json (U25) and the databases the report opens (U28).
    assert "/var/lib/shipard-mail-router" in unit_values(unit, "Service", "ReadWritePaths")
    assert unit_values(unit, "Service", "ProtectSystem") == ["strict"]
    assert unit_values(unit, "Service", "NoNewPrivileges") == ["yes"]


def test_report_timer():
    name = "shipard-mail-router-report.timer"
    assert unit_values(name, "Timer", "OnBootSec") == ["1min"]
    assert unit_values(name, "Timer", "OnUnitActiveSec") == ["5min"]
    assert unit_values(name, "Timer", "RandomizedDelaySec") == ["30s"]


DEPLOY = SYSTEMD.parent


def test_antispam_packages():
    """U30: distribution packages of the antispam, certbot and dig."""
    packages = {line.split("#")[0].strip()
                for line in (DEPLOY / "packages.txt").read_text().splitlines()} - {""}
    assert {"rspamd", "redis-server", "unbound", "clamav-daemon", "clamav-freshclam",
            "certbot", "bind9-dnsutils", "postfix"} <= packages


def test_certbot_deploy_hook():
    """U40: reloads Postfix, executable, marked as owned by the router."""
    hook = DEPLOY / "letsencrypt" / "shpd-mail-postfix"
    text = hook.read_text()
    assert text.startswith("#!/bin/sh\n# spravuje shpd-mail")
    assert "systemctl reload postfix" in text
    assert hook.stat().st_mode & 0o111
