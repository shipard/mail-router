from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from .address import is_valid_ds_id
from .models import TARGET_SHPD, TARGETS, DsConfig

log = logging.getLogger(__name__)


class LookupInvalid(Exception):
    """The document is not a usable lookup.json. ``errors`` holds every problem."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def lookup_problems(payload: object) -> tuple[list[str], list[str]]:
    """Validate a parsed lookup.json document — the one implementation used by
    :class:`LookupTable`, lookup-sync and ``config-check``.

    Returns ``(errors, warnings)``. Errors would break (or silently corrupt)
    the live lookup; warnings are working but suspicious content. Keys other
    than ``hosts`` and ``data_sources`` (e.g. ``_comment``) are allowed.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(payload, dict):
        return ["top-level value is not an object"], warnings

    hosts = payload.get("hosts")
    if not isinstance(hosts, list) or not all(isinstance(h, str) and h.strip() for h in hosts):
        errors.append("hosts: must be a list of non-empty strings")
    elif not hosts:
        warnings.append("hosts: empty — every recipient is rejected")

    data_sources = payload.get("data_sources")
    if not isinstance(data_sources, dict):
        errors.append("data_sources: must be an object")
        return errors, warnings
    if not data_sources:
        warnings.append("data_sources: empty — every recipient is rejected")
    for key, entry in data_sources.items():
        if not isinstance(entry, dict):
            errors.append(f"data_sources.{key}: must be an object")
            continue
        for name in ("api_url", "api_token"):
            value = entry.get(name)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"data_sources.{key}.{name}: must be a non-empty string")
        token = entry.get("api_token")
        if isinstance(token, str) and "XXXX" in token:
            warnings.append(f"data_sources.{key}.api_token: template placeholder, fill in")
        target = entry.get("target", TARGET_SHPD)
        if target not in TARGETS:
            errors.append(f"data_sources.{key}.target: must be one of "
                          f"{', '.join(TARGETS)} (got {target!r})")
        url = entry.get("api_url")
        if isinstance(url, str) and url.strip() and not url.startswith(("https://", "http://")):
            warnings.append(f"data_sources.{key}.api_url: not an http(s) URL")
        if not is_valid_ds_id(key.lower()):
            warnings.append(f"data_sources.{key}: not a valid data source id, unreachable")
    return errors, warnings


def validate_lookup(payload: object) -> dict:
    """Return the payload when it is usable, raise :class:`LookupInvalid` otherwise."""
    errors, _ = lookup_problems(payload)
    if errors:
        raise LookupInvalid(errors)
    assert isinstance(payload, dict)
    return payload


class LookupTable:
    """Thread-safe view over /etc/shipard-mail-router/lookup.json.

    Reloads the file on demand using mtime — cheap enough to call on every
    request. The alternative (inotify) would add a dep for marginal benefit.
    """

    def __init__(self, path: str | Path, *, auto_reload: bool = True) -> None:
        self._path = Path(path)
        self._auto_reload = auto_reload
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._hosts: frozenset[str] = frozenset()
        self._data_sources: dict[str, DsConfig] = {}
        self._load()

    @property
    def allowed_domains(self) -> set[str]:
        if self._auto_reload:
            self._maybe_reload()
        return set(self._hosts)

    def resolve(self, ds_id: str) -> DsConfig | None:
        if self._auto_reload:
            self._maybe_reload()
        return self._data_sources.get(ds_id.lower())

    def _maybe_reload(self) -> None:
        try:
            mtime = self._path.stat().st_mtime
        except FileNotFoundError:
            return
        if mtime != self._mtime:
            with self._lock:
                if mtime != self._mtime:
                    self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text())
        except json.JSONDecodeError as exc:
            log.error("lookup_invalid", extra={"path": str(self._path), "errors": [str(exc)]})
            raise
        except FileNotFoundError:
            log.warning("lookup_file_missing", extra={"path": str(self._path)})
            self._hosts = frozenset()
            self._data_sources = {}
            self._mtime = None
            return

        try:
            validate_lookup(raw)
        except LookupInvalid as exc:
            # Same control flow as before validation existed: the error
            # propagates (startup fails, policy answers DEFER_IF_PERMIT) and
            # the next request retries the load. Never half-applied.
            log.error("lookup_invalid", extra={"path": str(self._path), "errors": exc.errors})
            raise

        hosts = frozenset(h.lower() for h in raw["hosts"])
        data: dict[str, DsConfig] = {}
        for key, entry in raw["data_sources"].items():
            data[key.lower()] = DsConfig(
                ds_id=key.lower(),
                api_url=entry["api_url"].rstrip("/"),
                api_token=entry["api_token"],
                target=entry.get("target", TARGET_SHPD),
            )
        self._hosts = hosts
        self._data_sources = data
        try:
            self._mtime = self._path.stat().st_mtime
        except FileNotFoundError:
            self._mtime = None
        log.info(
            "lookup_loaded",
            extra={"hosts": sorted(hosts), "ds_count": len(data)},
        )
