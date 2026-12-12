from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path

import httpx

from . import __version__
from .alerts import Alerter
from .client import LegacyClient, ShpdClient
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, check
from .journal import Journal, JournalBuffer
from .logging_setup import configure as configure_logging
from .lookup import LookupTable
from .lookup_sync import sync_once
from .policy import PolicyServer
from .queue import Queue
from .receiver import LMTPReceiver
from .report import send_once as send_report
from .schema import SchemaTooNew
from .worker import Worker

log = logging.getLogger("mail_router.cli")


def _parse_args(argv: list[str], desc: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=desc)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser.parse_args(argv)


def _load_config(path: Path) -> Config:
    """Validate before anything starts: an invalid config stops the daemon
    with every problem listed on stderr (journal), exit 1."""
    report = check(path)
    for warning in report.warnings:
        print(f"config warning: {warning}", file=sys.stderr)
    if report.config is None:
        err = ConfigError(report.path, report.errors)
        print(f"config {err.path} is invalid:", file=sys.stderr)
        for line in err.errors:
            print(f"  {line}", file=sys.stderr)
        raise SystemExit(1)
    return report.config


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)


async def _run_policy(config: Config) -> int:
    lookup = LookupTable(config.lookup_file, auto_reload=config.lookup_reload)
    # journal.db is opened lazily by the flush thread: a broken journal
    # must not keep the policy server from answering (#208 U9).
    journal = JournalBuffer(open_journal=lambda: Journal(config.journal.db))
    server = PolicyServer(socket_path=config.policy_socket, lookup=lookup, journal=journal)
    stop = asyncio.Event()
    _install_signal_handlers(asyncio.get_running_loop(), stop)
    await server.start()
    serve_task = asyncio.create_task(server.serve_forever())
    flush_task = asyncio.create_task(journal.run(stop))
    await stop.wait()
    serve_task.cancel()
    await server.stop()
    # Final flush; a stuck disk must not keep the unit from stopping.
    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
        await asyncio.wait_for(flush_task, timeout=5)
    journal.close()
    return 0


async def _run_receiver(config: Config) -> int:
    lookup = LookupTable(config.lookup_file, auto_reload=config.lookup_reload)
    queue = Queue(config.queue_db)
    receiver = LMTPReceiver(
        socket_path=config.lmtp_socket,
        queue=queue,
        lookup=lookup,
    )
    stop = asyncio.Event()
    _install_signal_handlers(asyncio.get_running_loop(), stop)
    await receiver.start()
    serve_task = asyncio.create_task(receiver.serve_forever())
    await stop.wait()
    serve_task.cancel()
    await receiver.stop()
    queue.close()
    return 0


async def _run_worker(config: Config) -> int:
    lookup = LookupTable(config.lookup_file, auto_reload=config.lookup_reload)
    queue = Queue(config.queue_db)
    # One connection pool for both delivery targets.
    http = httpx.AsyncClient(timeout=config.worker.http_timeout)
    clients = {c.target: c for c in (ShpdClient(client=http), LegacyClient(client=http))}
    alerter = Alerter(config.alerts)
    worker = Worker(
        queue=queue,
        lookup=lookup,
        clients=clients,
        alerter=alerter,
        config=config.worker,
        queue_size_threshold=config.alerts.queue_size_threshold,
    )
    stop = asyncio.Event()

    def _on_signal() -> None:
        worker.stop()
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _on_signal)

    try:
        await worker.run_forever()
    finally:
        await http.aclose()
        queue.close()
    return 0


def run_policy(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:], "Shipard mail-router policy server")
    config = _load_config(args.config)
    configure_logging(config.log_level)
    return asyncio.run(_run_policy(config))


def _run_with_queue(coro) -> int:  # noqa: ANN001
    """A database newer than the code (rolled-back upgrade) stops the daemon
    with one readable line instead of a traceback (#208 U12)."""
    try:
        return asyncio.run(coro)
    except SchemaTooNew as exc:
        log.error("schema_too_new", extra={"db": exc.name, "found": exc.found,
                                           "known": exc.known})
        print(str(exc), file=sys.stderr)
        return 1


def run_receiver(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:], "Shipard mail-router LMTP receiver")
    config = _load_config(args.config)
    configure_logging(config.log_level)
    return _run_with_queue(_run_receiver(config))


def run_worker(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:], "Shipard mail-router delivery worker")
    config = _load_config(args.config)
    configure_logging(config.log_level)
    return _run_with_queue(_run_worker(config))


def run_lookup_sync(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:], "Shipard mail-router lookup sync (oneshot)")
    config = _load_config(args.config)
    configure_logging(config.log_level)
    if config.lookup_sync is None:
        print(
            "lookup-sync is not configured: add a 'lookup_sync:' section "
            "(url, api_key) to config.yaml",
            file=sys.stderr,
        )
        return 2
    return sync_once(config)


def run_report(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:], "Shipard mail-router report to the hosting (oneshot)")
    config = _load_config(args.config)
    configure_logging(config.log_level)
    if config.report is None:
        print(
            "report is not configured: add a 'report:' section "
            "(url, api_key) to config.yaml",
            file=sys.stderr,
        )
        return 2
    return send_report(config)
