"""Oneshot report of state and daily counts to the hosting (#208 D9–D14).

Contract: ``shipard:docs/hosting.md`` §5.3a — ``POST /_hosting/mail/report``
with the router key (``shpd_hk_``, the same one lookup-sync uses). The
direction stays push from the router; the hosting never calls it.

What goes out is aggregated state only: version, unit states, queue
counters, lookup health and daily counts (:func:`mail_router.stats.report_counts`).
No addresses, Message-IDs, subjects or the foreign data-source key of a
refused address (CLAUDE.md → osobní údaje).

Failure handling (U28) — the report never touches the mail path:

* network errors, 5xx and 404 (hosting without the endpoint yet) log a
  warning and exit 0,
* 401, 413, 422 (and any other 4xx) log an error with the code and
  ``details`` and exit 1, so the unit failure shows in ``status``/``doctor``,
* the key is never logged, not even a prefix.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .config import Config
from .stats import report_counts
from .status import Stores, lookup_status, queue_summary, read_last_sync_ok

log = logging.getLogger("mail_router.report")

FORMAT = "shpd.mailRouter.report.v1"

#: Commit of the installation, written by ``shpd-mail install``/``upgrade``
#: (U26): the service user cannot run git over root's checkout.
REVISION_FILE = Path(os.environ.get("SHIPARD_MAIL_ROUTER_REVISION",
                                    "/opt/shipard-mail-router/revision"))

UNIT_PREFIX = "shipard-mail-router-"

#: Shapes the hosting accepts (RouterReport): anything else is sent as
#: unknown / null rather than failing the whole report with 422.
_REVISION_RE = re.compile(r"\A[A-Za-z0-9._-]{1,64}\Z")
_STATE_RE = re.compile(r"\A[a-z-]{1,32}\Z")

UnitState = Callable[[str], str]


def _utc_z(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_revision(path: Path = REVISION_FILE) -> str | None:
    try:
        value = path.read_text().strip()
    except OSError:
        return None
    return value if _REVISION_RE.match(value) else None


def systemctl_is_active(unit: str) -> str:
    """The word ``systemctl is-active`` prints (U27); ``unknown`` on failure."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    state = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    return state if _STATE_RE.match(state) else "unknown"


#: Services in front of the router (#208 D20, U39): short name → unit, and
#: what it means for mail when it is not running (status, doctor).
ANTISPAM_SERVICES: dict[str, tuple[str, str]] = {
    "postfix": ("postfix.service", "no mail is received"),
    "rspamd": ("rspamd.service", "mail passes without the spam and virus check"),
    "redis": ("redis-server.service", "rspamd runs without its cache and history"),
    "unbound": ("unbound.service", "rspamd DNS checks (RBL, SPF) fail"),
}
ANTIVIRUS_SERVICES: dict[str, tuple[str, str]] = {
    "clamd": ("clamav-daemon.service", "attachments are not scanned for viruses"),
    "freshclam": ("clamav-freshclam.service", "virus signatures are not updated"),
}


def antispam_services(config: Config) -> dict[str, tuple[str, str]]:
    """The machine services the report, ``status`` and ``doctor`` watch;
    ClamAV only with ``antispam.antivirus`` on."""
    result = dict(ANTISPAM_SERVICES)
    if config.antispam.antivirus:
        result.update(ANTIVIRUS_SERVICES)
    return result


def service_units(config: Config) -> dict[str, str]:
    """Short name (§5.3a, without ``.service``) → systemd unit."""
    units = {name: f"{UNIT_PREFIX}{name}.service" for name in ("policy", "receiver", "worker")}
    if config.lookup_sync is not None:
        units["lookup-sync.timer"] = f"{UNIT_PREFIX}lookup-sync.timer"
    units["prune.timer"] = f"{UNIT_PREFIX}prune.timer"
    units.update({name: unit for name, (unit, _) in antispam_services(config).items()})
    return units


def services(config: Config, unit_state: UnitState = systemctl_is_active) -> dict[str, str]:
    """Names as §5.3a has them; the lookup-sync timer only when configured.
    The list is open (D20): the hosting watches every name it gets."""
    return {name: unit_state(unit) for name, unit in service_units(config).items()}


def _lookup(config: Config) -> dict[str, Any]:
    status = lookup_status(config)
    changed = status["mtime"]
    return {
        "valid": status["valid"],
        "hosts": len(status["hosts"]),
        "dataSources": status["ds_count"],
        "syncConfigured": status["sync_configured"],
        "lastSyncOkAt": read_last_sync_ok(config),
        "changedAt": _utc_z(datetime.fromisoformat(changed)) if changed else None,
    }


def _queue(stores: Stores) -> dict[str, Any]:
    q = queue_summary(stores.queue)
    return {
        "pending": q["pending"],
        "inFlight": q["in_flight"],
        "inFlightStale": q["in_flight_stale"],
        "deadLetter": q["dead_letter"],
        "oldestPendingAge": q["oldest_pending_age"],
    }


def build(
    config: Config,
    now: datetime | None = None,
    *,
    stores: Stores | None = None,
    unit_state: UnitState = systemctl_is_active,
    revision_file: Path = REVISION_FILE,
) -> dict[str, Any]:
    """The whole report body (§5.3a). Opens the databases like the admin
    verbs (:class:`Stores`) unless given; migration is left to whoever
    opens them first, exactly as for any process."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if stores is None:
        with Stores(config) as own:
            return build(config, now, stores=own, unit_state=unit_state,
                         revision_file=revision_file)
    counts = report_counts(stores.queue.conn, stores.journal.conn, now=now)
    return {
        "format": FORMAT,
        "generatedAt": _utc_z(now),
        "router": {
            "version": __version__,
            "revision": read_revision(revision_file),
            # Both databases are migrated together; report the older one.
            "schemaVersion": min(stores.queue.schema_version, stores.journal.schema_version),
        },
        "services": services(config, unit_state),
        "queue": _queue(stores),
        "lookup": _lookup(config),
        "window": counts["window"],
        "dataSources": counts["dataSources"],
        "refusals": counts["refusals"],
    }


def _error_fields(response: httpx.Response) -> dict[str, Any]:
    """``code`` and ``details`` of the hosting's error envelope, if any."""
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return {"body": response.text[:500]}
    if not isinstance(error, dict):
        return {"body": response.text[:500]}
    # "message" is reserved in a LogRecord, hence error_message.
    return {"code": error.get("code"), "error_message": error.get("message"),
            "details": error.get("details")}


def send_once(
    config: Config,
    *,
    client: httpx.Client | None = None,
    now: datetime | None = None,
    unit_state: UnitState = systemctl_is_active,
    revision_file: Path = REVISION_FILE,
) -> int:
    """Build and send one report. Returns the process exit code."""
    rep = config.report
    if rep is None:
        log.error("report_not_configured")
        return 2

    try:
        payload = build(config, now, unit_state=unit_state, revision_file=revision_file)
    except Exception as exc:  # noqa: BLE001 — a broken store is reported, not a traceback
        log.error("report_build_failed", extra={"err": str(exc), "type": type(exc).__name__})
        return 1
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()

    headers = {
        "Authorization": f"Bearer {rep.api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    own_client = client is None
    http = client or httpx.Client(timeout=rep.timeout)
    try:
        response = http.post(rep.url, content=body, headers=headers)
    except httpx.TimeoutException as exc:
        log.warning("report_failed", extra={"reason": "timeout", "err": str(exc)})
        return 0
    except httpx.HTTPError as exc:
        log.warning("report_failed", extra={"reason": "http_error", "err": str(exc)})
        return 0
    finally:
        if own_client:
            http.close()

    status = response.status_code
    if status == 200:
        try:
            data = response.json()
            data = data.get("data", data)  # the API wraps it in {"success", "data"}
            accepted = data.get("accepted") or {}
            unknown = int(data.get("unknownKeys") or 0)
        except (ValueError, AttributeError, TypeError):
            accepted, unknown = {}, 0
        log.info("report_sent", extra={
            "bytes": len(body),
            "data_sources": accepted.get("dataSources"),
            "refusals": accepted.get("refusals"),
        })
        if unknown > 0:
            log.warning("report_unknown_keys", extra={"count": unknown})
        return 0

    if status == 404 or status >= 500:
        log.warning("report_failed", extra={
            "reason": "endpoint_missing" if status == 404 else "server_error",
            "status": status, **_error_fields(response),
        })
        return 0

    log.error("report_rejected", extra={"status": status, "bytes": len(body),
                                        **_error_fields(response)})
    return 1
