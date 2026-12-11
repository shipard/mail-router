"""Oneshot pull of lookup.json from the hosting API (D4).

Fetches ``GET {lookup_sync.url}`` with the router's ``shpd_hk_`` key and,
when the content changed (ETag mismatch), atomically replaces the local
lookup file (temp file in the same directory + ``os.replace`` — the
existing mtime watch in :class:`mail_router.lookup.LookupTable` picks the
change up without restarts).

Safety rules (the lookup file feeds the live mail path):

* the response is validated *before* the file is touched — a torn or
  invalid payload never overwrites a working lookup file,
* network / HTTP errors log a warning and exit 0 — the router keeps
  running on the stale lookup, mail is not lost,
* a non-zero exit is reserved for local I/O failures (the systemd
  oneshot turns that into a visible unit failure).

The last seen ETag is persisted next to the lookup file
(``{lookup_file}.etag``) so an unchanged lookup costs a 304 round trip.

Every 200 that was written and every 304 records the time of the last
successful check in the state directory (``lookup-sync.json`` next to
``queue_db``, #208 U25) — the lookup mtime changes only with the content,
so it cannot say whether the hosting still answers. The report and
``status`` read it; a failed write is a warning, never a failed sync.

After writing a new lookup, its ``hosts`` are compared with Postfix's
``virtual_mailbox_domains``; a difference is the warning
``postfix_domains_out_of_sync`` (#208 U36). Postfix is never reloaded here.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .config import Config
from .lookup import LookupInvalid, validate_lookup
from .postfix import Postconf, PostfixError, domains_out_of_sync
from .status import sync_state_path

log = logging.getLogger("mail_router.lookup_sync")

#: Written file mode — the sync runs as the same user as the daemons.
_LOOKUP_FILE_MODE = 0o600


def _read_etag(etag_file: Path) -> str | None:
    try:
        value = etag_file.read_text().strip()
        return value or None
    except OSError:
        return None


def _write_atomic(target: Path, content: str, mode: int = _LOOKUP_FILE_MODE) -> None:
    """Temp file in the same directory + os.replace — never a torn file.

    Same-directory matters twice: os.replace must not cross filesystems,
    and the systemd unit only whitelists the lookup directory for writes.
    """
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _record_ok(config: Config) -> None:
    """U25: time of the last 200/304. Failing here must not fail the sync."""
    path = sync_state_path(config)
    now = datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        _write_atomic(path, json.dumps({"lastOkAt": now}) + "\n", mode=0o644)
    except OSError as exc:
        log.warning("lookup_sync_state_write_failed", extra={"path": str(path), "err": str(exc)})


def sync_once(config: Config, *, client: httpx.Client | None = None,
              postconf: Postconf | None = None) -> int:
    """One fetch-validate-write cycle. Returns the process exit code."""
    sync = config.lookup_sync
    if sync is None:
        log.error("lookup_sync_not_configured")
        return 2

    lookup_file = config.lookup_file
    etag_file = Path(str(lookup_file) + ".etag")

    headers = {
        "Authorization": f"Bearer {sync.api_key}",
        "Accept": "application/json",
    }
    etag = _read_etag(etag_file)
    if etag is not None:
        headers["If-None-Match"] = etag

    own_client = client is None
    http = client or httpx.Client(timeout=sync.timeout)
    try:
        response = http.get(sync.url, headers=headers)
    except httpx.TimeoutException as exc:
        log.warning("lookup_sync_failed", extra={"reason": "timeout", "err": str(exc)})
        return 0
    except httpx.HTTPError as exc:
        log.warning("lookup_sync_failed", extra={"reason": "http_error", "err": str(exc)})
        return 0
    finally:
        if own_client:
            http.close()

    if response.status_code == 304:
        log.info("lookup_sync_unchanged")
        _record_ok(config)
        return 0

    if response.status_code != 200:
        log.warning("lookup_sync_failed", extra={
            "reason": "unexpected_status",
            "status": response.status_code,
            "body": response.text[:500],
        })
        return 0

    try:
        payload = validate_lookup(json.loads(response.text))
    except json.JSONDecodeError as exc:
        log.warning("lookup_sync_failed", extra={"reason": "invalid_json", "err": str(exc)})
        return 0
    except LookupInvalid as exc:
        log.warning("lookup_sync_failed", extra={"reason": "invalid_payload", "err": str(exc)})
        return 0

    if not payload["data_sources"]:
        # Valid state (fresh hosting with no active DS yet), but worth a
        # warning — an unexpected wipe would silently reject all mail.
        log.warning("lookup_sync_empty_data_sources")

    body = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        _write_atomic(lookup_file, body)
        _write_atomic(etag_file, (response.headers.get("ETag") or "") + "\n")
    except OSError as exc:
        log.error("lookup_sync_write_failed", extra={"path": str(lookup_file), "err": str(exc)})
        return 1

    log.info("lookup_sync_updated", extra={
        "hosts": payload["hosts"],
        "ds_count": len(payload["data_sources"]),
        "etag": response.headers.get("ETag"),
    })
    _record_ok(config)
    _check_postfix_domains(payload["hosts"], postconf)
    return 0


def _check_postfix_domains(hosts: list[str], postconf: Postconf | None) -> None:
    """U36: a new lookup may bring domains Postfix does not accept yet. Only
    a warning — Postfix is reloaded by `shpd-mail postfix apply`, never here."""
    try:
        out = domains_out_of_sync(hosts, postconf or Postconf())
    except PostfixError as exc:
        log.debug("postfix_domains_unknown", extra={"err": str(exc)})
        return
    if out is not None:
        log.warning("postfix_domains_out_of_sync", extra={
            "missing_in_postfix": out[0], "extra_in_postfix": out[1],
        })
