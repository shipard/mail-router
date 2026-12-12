"""``shipard-mail-router-admin`` — data subcommands behind ``bin/shpd-mail``.

Everything here reads local state (config, lookup, queue) and prints either
a short human summary or ``--json`` for the bash CLI. Nothing here talks to
systemd; only ``lookup-sync-probe`` touches the network (one GET, no write).
Tokens are never printed in full (:func:`mask_token`).
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import __version__, dns, postfix, report, rspamd, tls
from . import journal as journal_schema
from . import queue as queue_schema
from .address import parse_recipient
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, check
from .journal import Journal
from .logging_setup import JsonFormatter
from .logging_setup import configure as configure_logging
from .lookup import LookupTable
from .models import QueueItem
from .policy import evaluate
from .queue import Queue
from .schema import inspect
from .stats import COUNTERS, daily_counts, totals
from .status import Stores as _Stores
from .status import lookup_file_report, lookup_status, queue_summary
from .trace import format_text, parse_since, trace

log = logging.getLogger("mail_router.admin")
#: Administrator actions (queue_retried, queue_dropped). The admin runs from
#: a terminal, so stderr is not the journal: :func:`cli_main` sends these to
#: syslog as ``shipard-mail-router-admin`` (docs/operations.md → Logy).
audit = logging.getLogger("mail_router.admin.audit")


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


def cmd_config_check(args: argparse.Namespace) -> int:
    cfg = check(args.config)
    result: dict[str, Any] = {
        "config": {"path": cfg.path, "errors": cfg.errors, "warnings": cfg.warnings},
    }
    if cfg.config is not None:
        result["lookup"] = lookup_file_report(cfg.config.lookup_file)
        result["report_configured"] = cfg.config.report is not None  # doctor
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
                targets = ", ".join(f"{n} {t}" for t, n in part["targets"].items() if n)
                extra = (f" ({part['ds_count']} DS: {targets or '-'}; "
                         f"hosts: {', '.join(part['hosts']) or '-'})")
            print(f"OK    {name} {part['path']}{extra}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# stats, status-data
# ---------------------------------------------------------------------------


def _queue_summary(config: Config) -> dict[str, Any]:
    queue = Queue(config.queue_db)
    try:
        return queue_summary(queue)
    finally:
        queue.close()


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
    with _Stores(config) as st:
        today = totals(daily_counts(st.queue.conn, st.journal.conn, days=1))
        by_ds = (daily_counts(st.queue.conn, st.journal.conn, days=args.days)
                 if args.by_ds else None)
    if args.json:
        data: dict[str, Any] = {**summary, "today": today}
        if by_ds is not None:
            data["by_ds"] = by_ds
        _print_json(data)
        return 0
    print(f"pending      {summary['pending']}")
    print(f"in_flight    {summary['in_flight']}"
          f"  (stale > 1 min: {summary['in_flight_stale']})")
    print(f"delivered    {summary['delivered']}")
    print(f"dead_letter  {summary['dead_letter']}")
    print(f"oldest pending: {_age(summary['oldest_pending_age'])}")
    print()
    print("today (UTC): " + ", ".join(f"{c} {today[c]}" for c in COUNTERS))
    if by_ds is not None:
        print()
        print(f"{'DAY':<10}  {'DATA SOURCE':<24}" + "".join(f"{c.upper():>12}" for c in COUNTERS))
        for row in by_ds:
            print(f"{row['day']:<10}  {row['ds_id'] or '(unknown)':<24}"
                  + "".join(f"{row[c]:>12}" for c in COUNTERS))
    return 0


def cmd_status_data(args: argparse.Namespace) -> int:
    config = _load(args.config)
    _print_json({
        "version": __version__,
        "queue": _queue_summary(config),
        "lookup": lookup_status(config),
        "report_configured": config.report is not None,
    })
    return 0


def cmd_report_print(args: argparse.Namespace) -> int:
    """``shpd-mail report --print``: the report as it would be sent, nothing
    sent (U29) — for checking that it carries no personal data."""
    config = _load(args.config)
    _print_json(report.build(config))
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
        "target": ds.target if ds else None,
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
        print(f"target          {info['target']}")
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
    """JSON lines; kept for scripts. ``shpd-mail dlq`` uses ``queue list``."""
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


# ---------------------------------------------------------------------------
# trace, queue list / show / retry / drop (#208 etapa 2)
# ---------------------------------------------------------------------------


def _since(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_since(value)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None


#: The rspamd history for ``trace`` (U38); tests replace it.
rspamd_history: Callable[[], rspamd.HistorySource] = rspamd.History


def cmd_trace(args: argparse.Namespace) -> int:
    """Exit 0 also when nothing matches (the answer is "no")."""
    config = _load(args.config)
    since = _since(args.since)
    assert since is not None
    with _Stores(config) as st:
        result = trace(st.queue.conn, st.journal.conn, args.query, since=since,
                       limit=args.limit, antispam=rspamd_history())
    if args.json:
        _print_json([t.as_dict() for t in result])
        return 0
    if not result:
        print(f"nothing for {args.query!r} since {since:%Y-%m-%d %H:%M} UTC "
              "(router journal; Postfix itself: --postfix)")
        return 0
    print("\n".join(format_text(result)).rstrip())
    return 0


def _item_dict(item: QueueItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "state": item.state,
        "received_at": item.received_at.isoformat(),
        "sender": item.sender_email,
        "recipient": item.recipient_email,
        "ds_id": item.ds_id,
        "mailbox": item.mailbox,
        "message_id": item.message_id,
        "size": item.size,
        "postfix_queue_id": item.postfix_queue_id,
        "attempt_count": item.attempt_count,
        "next_attempt_at": item.next_attempt_at.isoformat() if item.next_attempt_at else None,
        "last_error": item.last_error,
        "delivered_at": item.delivered_at.isoformat() if item.delivered_at else None,
        "delivered_message_id": item.delivered_message_id,
        "dead_letter_reason": item.dead_letter_reason,
        "picked_at": item.picked_at.isoformat() if item.picked_at else None,
        "content_pruned_at": (item.content_pruned_at.isoformat()
                              if item.content_pruned_at else None),
    }


def _fmt_ts(dt: datetime | None) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S") if dt else "-"


def _ds(item: QueueItem) -> str:
    return item.ds_id + (f"/{item.mailbox}" if item.mailbox else "")


def cmd_queue_list(args: argparse.Namespace) -> int:
    config = _load(args.config)
    queue = Queue(config.queue_db)
    try:
        items = queue.list_items(state=args.state, ds_id=args.ds, since=_since(args.since),
                                 limit=args.limit)
    finally:
        queue.close()
    if args.json:
        _print_json([_item_dict(i) for i in items])
        return 0
    if not items:
        print("no queue items match")
        return 0
    print(f"{'ID':>6}  {'RECEIVED (UTC)':<19}  {'STATE':<11}  {'DATA SOURCE':<24}  "
          f"{'RETRY':>5}  SENDER → RECIPIENT")
    for i in items:
        note = i.dead_letter_reason if i.state == "dead_letter" else i.last_error
        line = (f"{i.id:>6}  {_fmt_ts(i.received_at)}  {i.state:<11}  {_ds(i):<24}  "
                f"{i.attempt_count:>5}  {i.sender_email or '<>'} → {i.recipient_email}")
        print(line + (f"  [{note}]" if note else ""))
    return 0


def cmd_queue_show(args: argparse.Namespace) -> int:
    config = _load(args.config)
    queue = Queue(config.queue_db)
    try:
        item = queue.get(args.id)
        attempts = queue.attempts(args.id) if item else []
    finally:
        queue.close()
    if item is None:
        print(f"queue item #{args.id} does not exist", file=sys.stderr)
        return 1
    if args.eml:
        # The only place that ever prints message content (#208 U15).
        if item.content_pruned_at is not None or not item.raw_eml:
            print(f"content of #{item.id} was erased {_fmt_ts(item.content_pruned_at)} "
                  "(queue.prune_delivered_days)", file=sys.stderr)
            return 1
        sys.stdout.buffer.write(item.raw_eml)
        sys.stdout.buffer.flush()
        return 0
    data = _item_dict(item)
    data["attempts"] = [
        {"started_at": a.started_at.isoformat(), "finished_at": a.finished_at.isoformat(),
         "status_code": a.status_code, "outcome": a.outcome, "error": a.error,
         "idempotent_replay": a.idempotent_replay, "target": a.target}
        for a in attempts
    ]
    if args.json:
        _print_json(data)
        return 0
    for key, value in data.items():
        if key == "attempts":
            continue
        print(f"{key:<21} {value if value is not None else '-'}")
    print(f"{'content':<21} "
          + ("erased" if item.content_pruned_at else f"{item.size or len(item.raw_eml)} B"
             " (shpd-mail queue show --eml)"))
    print()
    if not attempts:
        print("no delivery attempts")
    for a in attempts:
        status = f"HTTP {a.status_code}" if a.status_code else "no response"
        took = (a.finished_at - a.started_at).total_seconds()
        replay = "  (idempotent replay)" if a.idempotent_replay else ""
        target = f"  → {a.target}" if a.target else ""
        print(f"attempt {_fmt_ts(a.started_at)}  {took:>5.1f} s  {status:<11}  {a.outcome}"
              + target + (f"  {a.error}" if a.error else "") + replay)
    return 0


def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        print("not a terminal: add --yes to confirm", file=sys.stderr)
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _targets(queue: Queue, args: argparse.Namespace, verb: str) -> list[int] | None:
    """Ids to act on, or None when nothing should change (exit code set by
    the caller). Single id: must be a dead letter. ``--ds``: count first,
    change only with --yes (#208 U14)."""
    if (args.id is None) == (args.ds is None):
        print(f"queue {verb}: give either <id> or --ds ID", file=sys.stderr)
        raise SystemExit(2)
    if args.ds is not None:
        ids = queue.dead_letter_ids(args.ds)
        print(f"{len(ids)} dead letter(s) for data source {args.ds}")
        if ids and not args.yes:
            print(f"nothing changed; to {verb} them: shpd-mail queue {verb} --ds {args.ds} --yes")
            return None
        return ids
    item = queue.get(args.id)
    if item is None:
        print(f"queue item #{args.id} does not exist", file=sys.stderr)
        raise SystemExit(1)
    if item.state != "dead_letter":
        print(f"queue item #{item.id} is {item.state}, not dead_letter — "
              f"queue {verb} works on dead letters only", file=sys.stderr)
        raise SystemExit(1)
    return [item.id]


def cmd_queue_retry(args: argparse.Namespace) -> int:
    config = _load(args.config)
    queue = Queue(config.queue_db)
    try:
        ids = _targets(queue, args, "retry")
        if not ids:
            return 0
        items = {i: queue.get(i) for i in ids}
        done = queue.retry_dead_letters(ids)
    finally:
        queue.close()
    for item_id in done:
        item = items[item_id]
        audit.info("queue_retried", extra={
            "id": item_id, "ds_id": item.ds_id if item else None,
            "reason": item.dead_letter_reason if item else None,
        })
    print(f"{len(done)} item(s) back in pending; the worker delivers them within "
          "worker.poll_interval")
    return 0


def cmd_queue_drop(args: argparse.Namespace) -> int:
    config = _load(args.config)
    queue = Queue(config.queue_db)
    try:
        ids = _targets(queue, args, "drop")
        if not ids:
            return 0
        if args.id is not None:
            item = queue.get(args.id)
            assert item is not None
            if not _confirm(f"Delete dead letter #{item.id} for {_ds(item)} "
                            f"({item.dead_letter_reason}) for good?", args.yes):
                print("nothing changed")
                return 1
        dropped = queue.drop_dead_letters(ids)
    finally:
        queue.close()
    for item in dropped:
        audit.info("queue_dropped", extra={
            "id": item.id, "ds_id": item.ds_id, "reason": item.dead_letter_reason,
        })
    print(f"{len(dropped)} dead letter(s) deleted")
    return 0


# ---------------------------------------------------------------------------
# schema-info, schema-migrate
# ---------------------------------------------------------------------------


def _schema_report(config: Config) -> dict[str, Any]:
    return {
        "queue": inspect(config.queue_db, known=queue_schema.SCHEMA_VERSION),
        "journal": inspect(config.journal.db, known=journal_schema.SCHEMA_VERSION),
    }


def cmd_schema_info(args: argparse.Namespace) -> int:
    """Read-only (doctor): never creates or migrates a database."""
    config = _load(args.config)
    report = _schema_report(config)
    if args.json:
        _print_json(report)
    else:
        for name, info in report.items():
            print(f"{name:<8} {info['path']}  version {info['version']} "
                  f"(code knows {info['known']}): {info['state']}")
    return 1 if any(i["state"] in ("too_new", "error") for i in report.values()) else 0


def cmd_schema_migrate(args: argparse.Namespace) -> int:
    """Migrate both databases now (upgrade runs it before the restart)."""
    config = _load(args.config)
    with _Stores(config) as st:
        print(f"queue.db   schema version {st.queue.schema_version}")
        print(f"journal.db schema version {st.journal.schema_version}")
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
        counts.update(journal.prune(retention_days))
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
    print(f"DATA records del {counts['eod_records_deleted']:>6}  "
          f"(older than {retention_days} days)")
    return 0


# ---------------------------------------------------------------------------
# rspamd configuration (#208 U31) — install as root, compare read-only
# ---------------------------------------------------------------------------


def cmd_rspamd_files(args: argparse.Namespace) -> int:
    """Exit 1 when a managed file is missing or differs."""
    config = _load(args.config)
    states = rspamd.compare(args.source, args.target, antivirus=config.antispam.antivirus)
    if args.json:
        _print_json({"antivirus": config.antispam.antivirus, "target": str(args.target),
                     "files": states})
    else:
        for name, state in states.items():
            print(f"{state:<8} {args.target}/{name}")
    return 0 if all(s == "ok" for s in states.values()) else 1


def cmd_rspamd_install(args: argparse.Namespace) -> int:
    config = _load(args.config)
    changed = rspamd.install_files(args.source, args.target,
                                   antivirus=config.antispam.antivirus)
    if changed:
        audit.info("rspamd_config_installed", extra={"files": changed})
    _print_json({"antivirus": config.antispam.antivirus, "changed": changed})
    return 0


# ---------------------------------------------------------------------------
# shpd-mail postfix check | apply (#208 D17, U35)
# ---------------------------------------------------------------------------

#: The Postfix commands; tests replace it.
postconf_factory: Callable[[], postfix.Postconf] = postfix.Postconf


def _fmt_value(value: str | None) -> str:
    return "(unknown key)" if value is None else (value or "(empty)")


def cmd_postfix_check(args: argparse.Namespace) -> int:
    """Exit 0 = main.cf matches, 1 = it differs, 2 = cannot tell."""
    config = _load(args.config)
    try:
        changes = postfix.check(config, postconf_factory())
    except postfix.PostfixError as exc:
        if args.json:
            _print_json({"ok": False, "changes": [], "error": str(exc)})
        else:
            print(f"postfix check: {exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json({"ok": not changes, "changes": [c.as_dict() for c in changes],
                     "error": None})
    elif changes:
        for c in changes:
            print(f"{c.key}: {_fmt_value(c.current)} → {_fmt_value(c.desired)}")
    else:
        print("main.cf: every managed key has its value")
    return 1 if changes else 0


def cmd_postfix_apply(args: argparse.Namespace) -> int:
    config = _load(args.config)
    try:
        result = postfix.apply(config, postconf_factory())
    except postfix.PostfixError as exc:
        audit.error("postfix_apply_failed", extra={"err": str(exc)})
        print(f"postfix apply: {exc}", file=sys.stderr)
        return 1
    if not result.changes:
        print("main.cf: every managed key has its value, nothing to do")
        return 0
    for c in result.changes:
        print(f"{c.key}: {_fmt_value(c.current)} → {_fmt_value(c.desired)}")
    print(f"backup: {result.backup}")
    print("postfix check OK, postfix reloaded")
    audit.info("postfix_applied", extra={"keys": [c.key for c in result.changes],
                                          "backup": str(result.backup)})
    return 0


# ---------------------------------------------------------------------------
# services, TLS and DNS for status / doctor (#208 D20, D21, U39–U41)
# ---------------------------------------------------------------------------


def cmd_services(args: argparse.Namespace) -> int:
    """The machine services the report sends, with their state — status and
    doctor show exactly these (U39)."""
    config = _load(args.config)
    rows = [
        {"name": name, "unit": unit, "state": report.systemctl_is_active(unit),
         "effect": effect}
        for name, (unit, effect) in report.antispam_services(config).items()
    ]
    if args.json:
        _print_json(rows)
    else:
        for r in rows:
            print(f"{r['name']:<10} {r['unit']:<28} {r['state']}")
    return 0


def cmd_mail_checks(args: argparse.Namespace) -> int:
    """TLS certificate and DNS (doctor, as root: the certificate may be
    readable by root only). Lines of OK / WARN / FAIL."""
    config = _load(args.config)
    try:
        hostname = postfix.Postconf().get(["myhostname"]).get("myhostname")
    except postfix.PostfixError:
        hostname = None
    findings = tls.check(config.postfix.tls_cert, hostname)
    try:
        hosts = postfix.lookup_hosts(config.lookup_file)
    except postfix.PostfixError as exc:
        findings.append(("WARN", f"DNS not checked: {exc}"))
    else:
        findings.extend(dns.check(hosts, hostname))
    if args.json:
        _print_json([list(f) for f in findings])
    else:
        for level, text in findings:
            print(f"{level:<5} {text}")
    return 1 if any(level == "FAIL" for level, _ in findings) else 0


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

    p = sub.add_parser("stats", help="queue counts, today's numbers, per data source")
    p.add_argument("--json", action="store_true")
    p.add_argument("--by-ds", action="store_true", help="daily counts per data source")
    p.add_argument("--days", type=int, default=7, help="with --by-ds (default 7)")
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

    p = sub.add_parser("report-print", help="build the hosting report and print it, send nothing")
    p.set_defaults(func=cmd_report_print)

    p = sub.add_parser("trace", help="what happened to a message (journal + queue)")
    p.add_argument("query", help="address, <message-id>, data source id, client IP, "
                                 "Postfix queue ID")
    p.add_argument("--since", default="24h", help="30m, 24h, 7d or an ISO date (default 24h)")
    p.add_argument("--limit", type=int, default=20, help="transactions (default 20)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_trace)

    p = sub.add_parser("queue", help="queue items: list, show, retry, drop")
    qsub = p.add_subparsers(dest="queue_cmd", required=True)
    ps = qsub.add_parser("list", help="queue rows with metadata, no content")
    ps.add_argument("--state", choices=("pending", "in_flight", "delivered", "dead_letter"))
    ps.add_argument("--ds", help="data source id")
    ps.add_argument("--since", default=None, help="30m, 24h, 7d or an ISO date")
    ps.add_argument("--limit", type=int, default=50)
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_queue_list)
    ps = qsub.add_parser("show", help="metadata and attempt history of one item")
    ps.add_argument("id", type=int)
    ps.add_argument("--eml", action="store_true", help="raw message to stdout")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_queue_show)
    for verb, func, text in (("retry", cmd_queue_retry, "dead letter → pending"),
                             ("drop", cmd_queue_drop, "delete a dead letter")):
        ps = qsub.add_parser(verb, help=text)
        ps.add_argument("id", type=int, nargs="?")
        ps.add_argument("--ds", help="every dead letter of this data source")
        ps.add_argument("--yes", action="store_true", help="confirm (scripts, --ds)")
        ps.set_defaults(func=func)

    p = sub.add_parser("schema-info", help="schema versions of queue.db and journal.db (read-only)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_schema_info)

    p = sub.add_parser("schema-migrate", help="migrate queue.db and journal.db now")
    p.set_defaults(func=cmd_schema_migrate)

    p = sub.add_parser("list-dlq", help="list recent dead-letter items (JSON lines)")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_list_dlq)

    p = sub.add_parser("services", help="state of postfix, rspamd, redis, unbound, ClamAV")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_services)

    p = sub.add_parser("mail-checks", help="TLS certificate and DNS of the domains (doctor)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_mail_checks)

    p = sub.add_parser("postfix-check", help="managed main.cf keys that differ (read-only)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_postfix_check)

    p = sub.add_parser("postfix-apply", help="set the managed main.cf keys, reload (root)")
    p.set_defaults(func=cmd_postfix_apply)

    for verb, func, text in (
        ("rspamd-files", cmd_rspamd_files, "compare the managed rspamd files (read-only)"),
        ("rspamd-install", cmd_rspamd_install, "write the managed rspamd files (root)"),
    ):
        p = sub.add_parser(verb, help=text)
        p.add_argument("--source", type=Path, required=True,
                       help="deploy/rspamd/local.d of the installation")
        p.add_argument("--target", type=Path, default=rspamd.TARGET_DIR)
        if verb == "rspamd-files":
            p.add_argument("--json", action="store_true")
        p.set_defaults(func=func)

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


def _audit_to_syslog() -> None:
    audit.setLevel(logging.INFO)
    audit.propagate = False
    if os.path.exists("/dev/log"):
        handler: logging.Handler = logging.handlers.SysLogHandler(address="/dev/log")
        handler.ident = "shipard-mail-router-admin: "
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    audit.addHandler(handler)


def cli_main() -> int:
    """Console entry point: :func:`main` plus administrator actions in the
    journal (``journalctl -t shipard-mail-router-admin``)."""
    _audit_to_syslog()
    return main()
