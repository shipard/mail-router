"""Local state shared by ``shpd-mail status`` / ``config-check`` (admin) and
the hosting report (#208 U25, §5.3a): queue counters, lookup file health
and the last successful lookup-sync. Read-only, no network, no addresses.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Config
from .journal import Journal
from .lookup import lookup_problems
from .models import TARGET_SHPD, TARGETS
from .queue import Queue

#: lookup-sync state (U25), in the state directory next to ``queue_db``.
#: The lookup directory (/etc) is configuration; this is runtime state.
SYNC_STATE_NAME = "lookup-sync.json"


class Stores:
    """Queue and journal for read-mostly admin verbs and the report;
    migrates like any process that opens them (#208 U12)."""

    def __init__(self, config: Config) -> None:
        self.queue = Queue(config.queue_db)
        try:
            self.journal = Journal(config.journal.db)
        except BaseException:
            self.queue.close()
            raise

    def __enter__(self) -> Stores:
        return self

    def __exit__(self, *exc: object) -> None:
        self.journal.close()
        self.queue.close()


def sync_state_path(config: Config) -> Path:
    return config.queue_db.parent / SYNC_STATE_NAME


def read_last_sync_ok(config: Config) -> str | None:
    """``lastOkAt`` of the last 200 or 304 from the hosting, None = never
    (or unreadable — the report then says "never", the hosting warns)."""
    try:
        value = json.loads(sync_state_path(config).read_text()).get("lastOkAt")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def lookup_file_report(path: Path) -> dict[str, Any]:
    """Validation of the lookup file for ``config-check`` (errors, warnings,
    hosts, ds_count, targets = entries per delivery target)."""
    report: dict[str, Any] = {"path": str(path), "errors": [], "warnings": []}
    try:
        raw = json.loads(path.read_text())
    except OSError as exc:
        report["errors"].append(f"cannot read file: {exc.strerror or exc}")
        return report
    except json.JSONDecodeError as exc:
        report["errors"].append(f"invalid JSON: {exc}")
        return report
    errors, warnings = lookup_problems(raw)
    report["errors"] += errors
    report["warnings"] += warnings
    if not errors:
        report["hosts"] = raw["hosts"]
        report["ds_count"] = len(raw["data_sources"])
        report["targets"] = {
            t: sum(1 for e in raw["data_sources"].values() if e.get("target", TARGET_SHPD) == t)
            for t in TARGETS
        }
    return report


def queue_summary(queue: Queue) -> dict[str, Any]:
    """Counts per state plus ``in_flight_stale`` and ``oldest_pending_age``."""
    counts = queue.stats()
    states = ("pending", "in_flight", "delivered", "dead_letter")
    return {**{s: counts.get(s, 0) for s in states}, **queue.health()}


def lookup_status(config: Config) -> dict[str, Any]:
    path = config.lookup_file
    report = lookup_file_report(path)
    data: dict[str, Any] = {
        "path": str(path),
        "valid": not report["errors"],
        "errors": report["errors"],
        "warnings": report["warnings"],
        "hosts": report.get("hosts", []),
        "ds_count": report.get("ds_count", 0),
        "mtime": None,
        "etag": None,
        "sync_configured": config.lookup_sync is not None,
        "last_sync_ok_at": read_last_sync_ok(config),
    }
    with contextlib.suppress(OSError):
        data["mtime"] = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
    with contextlib.suppress(OSError):
        data["etag"] = Path(str(path) + ".etag").read_text().strip() or None
    return data
