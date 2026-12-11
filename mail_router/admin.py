"""``shipard-mail-router-admin`` — data subcommands behind ``bin/shpd-mail``.

Everything here reads local state (config, lookup, queue) and prints either
a short human summary or ``--json`` for the bash CLI. Nothing here talks to
systemd; only ``lookup-sync-probe`` touches the network (one GET, no write).
Tokens are never printed in full (:func:`mask_token`).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .address import parse_recipient
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, check
from .journal import Journal
from .logging_setup import configure as configure_logging
from .lookup import LookupTable, lookup_problems
from .policy import evaluate
from .queue import Queue

log = logging.getLogger("mail_router.admin")


def mask_token(token: str) -> str:
    """``shpd_ak_abcd…`` — never the full value (CLAUDE.md → Tokeny)."""
    keep = min(12, len(token) // 2)
    return token[:keep] + "…"


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _load(path: Path) -> Config:
    try:
        return Config.load(path)
    except ConfigError as exc:
        print(f"config {exc.path} is invalid:", file=sys.stderr)
        for err in exc.errors:
            print(f"  {err}", file=sys.stderr)
        print("run: shpd-mail config-check", file=sys.stderr)
        raise SystemExit(1) from None


# ---------------------------------------------------------------------------
# config-check
# ---------------------------------------------------------------------------


def _lookup_report(path: Path) -> dict[str, Any]:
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
    return report


def cmd_config_check(args: argparse.Namespace) -> int:
    cfg = check(args.config)
    result: dict[str, Any] = {
        "config": {"path": cfg.path, "errors": cfg.errors, "warnings": cfg.warnings},
    }
    if cfg.config is not None:
        result["lookup"] = _lookup_report(cfg.config.lookup_file)
    ok = not cfg.errors and not result.get("lookup", {}).get("errors")
    result["ok"] = ok

    if args.json:
        _print_json(result)
        return 0 if ok else 1

    for name, part in (("config", result["config"]), ("lookup", result.get("lookup"))):
        if part is None:
            print("SKIP  lookup: config is invalid, lookup path unknown")
            continue
        for err in part["errors"]:
            print(f"FAIL  {name}: {err}")
        for warn in part["warnings"]:
            print(f"WARN  {name}: {warn}")
        if not part["errors"]:
            extra = ""
            if name == "lookup":
                extra = f" ({part['ds_count']} DS, hosts: {', '.join(part['hosts']) or '-'})"
            print(f"OK    {name} {part['path']}{extra}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# stats, status-data
# ---------------------------------------------------------------------------


def _queue_summary(config: Config) -> dict[str, Any]:
    queue = Queue(config.queue_db)
    try:
        counts = queue.stats()
        health = queue.health()
    finally:
        queue.close()
    states = ("pending", "in_flight", "delivered", "dead_letter")
    return {**{s: counts.get(s, 0) for s in states}, **health}


def _age(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def cmd_stats(args: argparse.Namespace) -> int:
    config = _load(args.config)
    summary = _queue_summary(config)
    if args.json:
        _print_json(summary)
        return 0
    print(f"pending      {summary['pending']}")
    print(f"in_flight    {summary['in_flight']}"
          f"  (stale > 1 min: {summary['in_flight_stale']})")
    print(f"delivered    {summary['delivered']}")
    print(f"dead_letter  {summary['dead_letter']}")
    print(f"oldest pending: {_age(summary['oldest_pending_age'])}")
    return 0


def _lookup_status(config: Config) -> dict[str, Any]:
    path = config.lookup_file
    report = _lookup_report(path)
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
    }
    with contextlib.suppress(OSError):
        data["mtime"] = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
    with contextlib.suppress(OSError):
        data["etag"] = Path(str(path) + ".etag").read_text().strip() or None
    return data


def cmd_status_data(args: argparse.Namespace) -> int:
    config = _load(args.config)
    _print_json({
        "version": __version__,
        "queue": _queue_summary(config),
        "lookup": _lookup_status(config),
    })
    return 0


# ---------------------------------------------------------------------------
# lookup show, lookup-sync-probe
# ---------------------------------------------------------------------------


def explain_address(address: str, lookup: LookupTable) -> dict[str, Any]:
    """Everything the policy server would consider for one recipient."""
    address = address.strip()
    allowed = lookup.allowed_domains
    domain = address.rsplit("@", 1)[1].lower() if "@" in address else None
    # Parse as if the domain were allowed, to explain the local part too.
    parsed = parse_recipient(address, {domain}) if domain else None
    ds = lookup.resolve(parsed.ds_id) if parsed else None
    verdict = evaluate(address, lookup)
    return {
        "address": address,
        "domain": domain,
        "domain_allowed": domain in allowed if domain else False,
        "allowed_domains": sorted(allowed),
        "ds_id": parsed.ds_id if parsed else None,
        "mailbox": parsed.mailbox if parsed else None,
        "ds_found": ds is not None,
        "api_url": ds.api_url if ds else None,
        "api_token": mask_token(ds.api_token) if ds else None,
        "verdict": verdict.action,
        "reason": verdict.reason,
    }


def cmd_lookup_show(args: argparse.Namespace) -> int:
    config = _load(args.config)
    info = explain_address(args.address, LookupTable(config.lookup_file, auto_reload=False))
    if args.json:
        _print_json(info)
        return 0

    def yn(v: bool) -> str:
        return "yes" if v else "no"

    print(f"address         {info['address']}")
    if info["domain"] is None:
        print("domain          - (no @)")
    else:
        print(f"domain          {info['domain']} (allowed: {yn(info['domain_allowed'])}; "
              f"lookup hosts: {', '.join(info['allowed_domains']) or '-'})")
    if info["ds_id"] is None:
        print("data source     - (local part is not <data source>[+|--<mailbox>])")
    else:
        print(f"data source     {info['ds_id']} (in lookup: {yn(info['ds_found'])})")
        print(f"mailbox         {info['mailbox'] or '-'}")
    if info["ds_found"]:
        print(f"api_url         {info['api_url']}")
        print(f"api_token       {info['api_token']}")
    reason = f" ({info['reason']})" if info["reason"] else ""
    print(f"policy verdict  {info['verdict']}{reason}")
    return 0


def cmd_lookup_sync_probe(args: argparse.Namespace) -> int:
    """One authenticated GET of the lookup URL, nothing written. Exit 0 when
    the hosting answers 200/304, 1 otherwise, 2 when sync is not configured."""
    config = _load(args.config)
    sync = config.lookup_sync
    if sync is None:
        print("lookup_sync is not configured")
        return 2
    started = time.monotonic()
    try:
        response = httpx.get(
            sync.url,
            headers={"Authorization": f"Bearer {sync.api_key}", "Accept": "application/json"},
            timeout=sync.timeout,
        )
    except httpx.HTTPError as exc:
        print(f"{sync.url}: {type(exc).__name__}: {exc}")
        return 1
    elapsed = time.monotonic() - started
    print(f"{sync.url}: HTTP {response.status_code} in {elapsed:.2f}s")
    return 0 if response.status_code in (200, 304) else 1


# ---------------------------------------------------------------------------
# list-dlq, prune-delivered
# ---------------------------------------------------------------------------


def cmd_list_dlq(args: argparse.Namespace) -> int:
    config = _load(args.config)
    queue = Queue(config.queue_db)
    try:
        for item in queue.list_dead_letters(args.limit):
            print(json.dumps({
                "id": item.id,
                "received_at": item.received_at.isoformat(),
                "ds_id": item.ds_id,
                "recipient": item.recipient_email,
                "reason": item.dead_letter_reason,
                "attempts": item.attempt_count,
            }, ensure_ascii=False))
    finally:
        queue.close()
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Daily clean-up (#208 U8): content after queue.prune_delivered_days,
    metadata (queue rows, attempts, verdicts) after journal.retention_days."""
    config = _load(args.config)
    configure_logging(config.log_level)
    content_days = args.days if args.days is not None else config.queue.prune_delivered_days
    retention_days = (args.retention_days if args.retention_days is not None
                      else config.journal.retention_days)
    queue = Queue(config.queue_db)
    try:
        counts = queue.prune(content_days=content_days, retention_days=retention_days)
    finally:
        queue.close()
    journal = Journal(config.journal.db)
    try:
        counts["verdicts_deleted"] = journal.prune(retention_days)
    finally:
        journal.close()
    log.info("queue_pruned", extra={
        **counts, "deleted": counts["rows_deleted"],
        "content_days": content_days, "retention_days": retention_days,
    })
    print(f"content erased   {counts['content_pruned']:>6}  "
          f"(delivered more than {content_days} days ago)")
    print(f"rows deleted     {counts['rows_deleted']:>6}  "
          f"(delivered more than {retention_days} days ago)")
    print(f"attempts deleted {counts['attempts_deleted']:>6}")
    print(f"verdicts deleted {counts['verdicts_deleted']:>6}  "
          f"(older than {retention_days} days)")
    return 0


# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shipard-mail-router-admin",
        description="Shipard mail-router data subcommands (use via shpd-mail)",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("config-check", help="validate config.yaml and lookup.json")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_config_check)

    p = sub.add_parser("stats", help="queue counts and age of the oldest pending item")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("status-data", help="machine-readable data for shpd-mail status")
    p.add_argument("--json", action="store_true", help="accepted for symmetry; output is JSON")
    p.set_defaults(func=cmd_status_data)

    p = sub.add_parser("lookup", help="lookup table inspection")
    lsub = p.add_subparsers(dest="lookup_cmd", required=True)
    ps = lsub.add_parser("show", help="explain how an address is routed (no network)")
    ps.add_argument("address")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_lookup_show)

    p = sub.add_parser("lookup-sync-probe", help="GET the lookup URL once, write nothing")
    p.set_defaults(func=cmd_lookup_sync_probe)

    p = sub.add_parser("list-dlq", help="list recent dead-letter items")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_list_dlq)

    p = sub.add_parser("prune", aliases=["prune-delivered"],
                       help="erase old content, delete old metadata (daily timer)")
    p.add_argument("--days", type=int, default=None,
                   help="content: default queue.prune_delivered_days from config (7)")
    p.add_argument("--retention-days", type=int, default=None,
                   help="metadata: default journal.retention_days from config (30)")
    p.set_defaults(func=cmd_prune)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    return int(args.func(args))
