"""config.yaml → dataclasses, with validation implemented once.

The validation is called from three places (``shipard:docs/services.md`` §5):
daemon start (:meth:`Config.load`), ``config-check`` and ``doctor``
(both via :func:`check`). It collects *all* problems instead of stopping at
the first one, each prefixed with the dotted key path (``worker.backoff``).
Errors make the config unusable; warnings (unknown keys, suspicious but
working values) never do.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(os.environ.get("SHIPARD_MAIL_ROUTER_CONFIG",
                                          "/etc/shipard-mail-router/config.yaml"))

#: Days of counts in one report (§5.3a); mirrored in :mod:`mail_router.stats`.
REPORT_DAYS = 7

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass
class WorkerConfig:
    poll_interval: float = 5.0
    batch_size: int = 10
    max_attempts: int = 4
    http_timeout: float = 30.0
    backoff: list[int] = field(default_factory=lambda: [0, 60, 300, 1800])


@dataclass
class AlertsConfig:
    enabled: bool = True
    smtp_host: str = "localhost"
    smtp_port: int = 25
    from_address: str = "mail-router@localhost"
    to_addresses: list[str] = field(default_factory=list)
    throttle: int = 1800
    queue_size_threshold: int = 100


@dataclass
class LookupSyncConfig:
    """Pull of lookup.json from the hosting API (lookup-sync oneshot)."""

    url: str
    api_key: str
    timeout: float = 10.0


@dataclass
class ReportConfig:
    """Report of state and daily counts to the hosting (#208 D9–D14, U23)."""

    url: str
    api_key: str
    timeout: float = 15.0


@dataclass
class QueueConfig:
    #: Content (raw .eml) of delivered items older than this is erased by the
    #: daily prune timer; the row (metadata) stays for journal.retention_days.
    prune_delivered_days: int = 7


@dataclass
class AntispamConfig:
    """rspamd milter in front of Postfix (#208 D15, D16)."""

    #: ClamAV through rspamd. Off on a small machine: antivirus.conf gets
    #: ``enabled = false`` and clamd/freshclam leave the report and doctor.
    antivirus: bool = True


#: 25 MB, the Postfix ``message_size_limit`` the router sets by default.
DEFAULT_MESSAGE_SIZE_LIMIT = 26_214_400


@dataclass
class PostfixConfig:
    """Values of the Postfix keys ``shpd-mail postfix apply`` manages (D17)."""

    tls_cert: Path | None = None
    tls_key: Path | None = None
    message_size_limit: int = DEFAULT_MESSAGE_SIZE_LIMIT


DEFAULT_JOURNAL_DB = Path("/var/lib/shipard-mail-router/journal.db")


@dataclass
class JournalConfig:
    """Receipt journal (#208 D3): policy verdicts and message metadata."""

    db: Path = DEFAULT_JOURNAL_DB
    #: Verdicts, finished queue rows and attempts older than this are deleted.
    retention_days: int = 30


@dataclass
class Config:
    policy_socket: Path
    lmtp_socket: Path
    queue_db: Path
    lookup_file: Path
    lookup_reload: bool = True
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    queue: QueueConfig = field(default_factory=QueueConfig)
    journal: JournalConfig = field(default_factory=JournalConfig)
    antispam: AntispamConfig = field(default_factory=AntispamConfig)
    postfix: PostfixConfig = field(default_factory=PostfixConfig)
    lookup_sync: LookupSyncConfig | None = None
    report: ReportConfig | None = None
    log_level: str = "INFO"

    @classmethod
    def load(cls, path: str | Path) -> Config:
        """Load and validate; raises :class:`ConfigError` listing every error."""
        report = check(path)
        if report.config is None:
            raise ConfigError(str(path), report.errors)
        return report.config


class ConfigError(Exception):
    """The config file is unusable. ``errors`` holds one line per problem."""

    def __init__(self, path: str, errors: list[str]) -> None:
        self.path = path
        self.errors = errors
        super().__init__(f"{path}: " + "; ".join(errors))


@dataclass
class ConfigReport:
    path: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    config: Config | None = None


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _is_nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


@dataclass
class _Key:
    check: Callable[[Any], bool]
    expected: str
    required: bool = False


def _int(minimum: int, maximum: int | None = None) -> _Key:
    def check(v: Any) -> bool:
        return _is_int(v) and v >= minimum and (maximum is None or v <= maximum)

    rng = f">= {minimum}" if maximum is None else f"{minimum}..{maximum}"
    return _Key(check, f"integer {rng}")


def _positive_number() -> _Key:
    return _Key(lambda v: _is_number(v) and v > 0, "number > 0")


def _str(required: bool = False) -> _Key:
    return _Key(_is_nonempty_str, "non-empty string", required)


def _bool() -> _Key:
    return _Key(lambda v: isinstance(v, bool), "true or false")


TOP_LEVEL: dict[str, _Key] = {
    "policy_socket": _str(required=True),
    "lmtp_socket": _str(required=True),
    "queue_db": _str(required=True),
    "lookup_file": _str(required=True),
    "lookup_reload": _bool(),
    "log_level": _Key(
        lambda v: isinstance(v, str) and v.upper() in LOG_LEVELS,
        "one of " + ", ".join(LOG_LEVELS),
    ),
}

SECTIONS: dict[str, dict[str, _Key]] = {
    "worker": {
        "poll_interval": _positive_number(),
        "batch_size": _int(1),
        "max_attempts": _int(1),
        "http_timeout": _positive_number(),
        "backoff": _Key(
            lambda v: isinstance(v, list) and bool(v) and all(_is_int(x) and x >= 0 for x in v),
            "non-empty list of integers >= 0",
        ),
    },
    "alerts": {
        "enabled": _bool(),
        "smtp_host": _str(),
        "smtp_port": _int(1, 65535),
        "from_address": _str(),
        "to_addresses": _Key(
            lambda v: isinstance(v, list) and all(_is_nonempty_str(x) for x in v),
            "list of e-mail addresses",
        ),
        "throttle": _int(0),
        "queue_size_threshold": _int(0),
    },
    "queue": {
        "prune_delivered_days": _int(1),
    },
    "journal": {
        "db": _str(),
        "retention_days": _int(1),
    },
    "antispam": {
        "antivirus": _bool(),
    },
    "postfix": {
        "tls_cert": _str(),
        "tls_key": _str(),
        "message_size_limit": _int(1_048_576),
    },
    "lookup_sync": {
        "url": _Key(
            lambda v: isinstance(v, str) and v.startswith(("https://", "http://")),
            "http(s) URL",
            required=True,
        ),
        "api_key": _str(required=True),
        "timeout": _positive_number(),
    },
    "report": {
        "url": _Key(
            lambda v: isinstance(v, str) and v.startswith(("https://", "http://")),
            "http(s) URL",
            required=True,
        ),
        "api_key": _str(required=True),
        "timeout": _positive_number(),
    },
}


def _check_keys(
    raw: dict[str, Any], spec: dict[str, _Key], prefix: str, report: ConfigReport,
    *, extra_allowed: set[str] = frozenset(),
) -> None:
    for name, key in spec.items():
        path = prefix + name
        if name not in raw or raw[name] is None:
            if key.required:
                report.errors.append(f"{path}: required key is missing")
            continue
        if not key.check(raw[name]):
            report.errors.append(f"{path}: expected {key.expected}, got {raw[name]!r}")
    for name in raw:
        if name not in spec and name not in extra_allowed:
            report.warnings.append(f"{prefix}{name}: unknown key (ignored)")


def validate(raw: Any, report: ConfigReport) -> None:
    """Fill ``report.errors`` / ``report.warnings`` for a parsed YAML document."""
    if not isinstance(raw, dict):
        report.errors.append("top-level value must be a mapping")
        return
    _check_keys(raw, TOP_LEVEL, "", report, extra_allowed=set(SECTIONS))
    for section, spec in SECTIONS.items():
        value = raw.get(section)
        if value is None:
            continue  # absent or empty section -> defaults (lookup_sync, report -> disabled)
        if not isinstance(value, dict):
            report.errors.append(f"{section}: expected a mapping, got {value!r}")
            continue
        _check_keys(value, spec, section + ".", report)

    alerts = raw.get("alerts")
    if (
        isinstance(alerts, dict)
        and alerts.get("enabled", True) is True
        and not alerts.get("to_addresses")
    ):
        report.warnings.append("alerts.to_addresses: alerts are enabled but nobody receives them")
    if isinstance(alerts, dict) and isinstance(alerts.get("to_addresses"), list):
        for addr in alerts["to_addresses"]:
            if isinstance(addr, str) and addr.lower().endswith("@example.com"):
                report.warnings.append(f"alerts.to_addresses: {addr} is a template placeholder")
    _check_retention(raw, report)
    for name in ("lookup_sync", "report"):
        section = raw.get(name)
        if isinstance(section, dict) and "XXXX" in str(section.get("api_key", "")):
            report.warnings.append(f"{name}.api_key: template placeholder, fill in")
    _check_report_window(raw, report)
    _check_tls_pair(raw, report)


def _check_tls_pair(raw: dict[str, Any], report: ConfigReport) -> None:
    """Postfix needs both files or none (then the TLS keys stay unmanaged)."""
    postfix = raw.get("postfix") if isinstance(raw.get("postfix"), dict) else {}
    if bool(postfix.get("tls_cert")) != bool(postfix.get("tls_key")):
        report.errors.append("postfix.tls_cert, postfix.tls_key: set both or neither")


def _check_retention(raw: dict[str, Any], report: ConfigReport) -> None:
    """Metadata must outlive content: a row without metadata but with the
    .eml would be unreachable by ``trace`` (#208 U8)."""
    queue = raw.get("queue") if isinstance(raw.get("queue"), dict) else {}
    journal = raw.get("journal") if isinstance(raw.get("journal"), dict) else {}
    content = queue.get("prune_delivered_days", QueueConfig.prune_delivered_days)
    retention = journal.get("retention_days", JournalConfig.retention_days)
    if _is_int(content) and _is_int(retention) and retention < content:
        report.errors.append(
            f"journal.retention_days: {retention} is shorter than "
            f"queue.prune_delivered_days ({content}); metadata must outlive content"
        )


def _check_report_window(raw: dict[str, Any], report: ConfigReport) -> None:
    """The report sends 7 days of counts (§5.3a); a shorter retention would
    send zeros for days that already had mail (U23)."""
    if not isinstance(raw.get("report"), dict):
        return
    journal = raw.get("journal") if isinstance(raw.get("journal"), dict) else {}
    retention = journal.get("retention_days", JournalConfig.retention_days)
    if _is_int(retention) and retention < REPORT_DAYS:
        report.errors.append(
            f"journal.retention_days: {retention} is shorter than the report window "
            f"({REPORT_DAYS} days)"
        )


def _build(raw: dict[str, Any]) -> Config:
    """Construct dataclasses from an already validated document."""
    worker_raw = raw.get("worker") or {}
    alerts_raw = raw.get("alerts") or {}
    queue_raw = raw.get("queue") or {}
    journal_raw = raw.get("journal") or {}
    antispam_raw = raw.get("antispam") or {}
    postfix_raw = raw.get("postfix") or {}
    # Optional section: absent -> None, lookup-sync refuses to run.
    # Other processes ignore it entirely.
    sync_raw = raw.get("lookup_sync") or None
    report_raw = raw.get("report") or None
    w, a = WorkerConfig(), AlertsConfig()
    return Config(
        policy_socket=Path(raw["policy_socket"]),
        lmtp_socket=Path(raw["lmtp_socket"]),
        queue_db=Path(raw["queue_db"]),
        lookup_file=Path(raw["lookup_file"]),
        lookup_reload=raw.get("lookup_reload", True),
        worker=WorkerConfig(
            poll_interval=float(worker_raw.get("poll_interval", w.poll_interval)),
            batch_size=worker_raw.get("batch_size", w.batch_size),
            max_attempts=worker_raw.get("max_attempts", w.max_attempts),
            http_timeout=float(worker_raw.get("http_timeout", w.http_timeout)),
            backoff=list(worker_raw.get("backoff", w.backoff)),
        ),
        alerts=AlertsConfig(
            enabled=alerts_raw.get("enabled", a.enabled),
            smtp_host=alerts_raw.get("smtp_host", a.smtp_host),
            smtp_port=alerts_raw.get("smtp_port", a.smtp_port),
            from_address=alerts_raw.get("from_address", a.from_address),
            to_addresses=list(alerts_raw.get("to_addresses") or []),
            throttle=alerts_raw.get("throttle", a.throttle),
            queue_size_threshold=alerts_raw.get("queue_size_threshold", a.queue_size_threshold),
        ),
        queue=QueueConfig(
            prune_delivered_days=queue_raw.get(
                "prune_delivered_days", QueueConfig.prune_delivered_days
            ),
        ),
        journal=JournalConfig(
            db=Path(journal_raw.get("db", DEFAULT_JOURNAL_DB)),
            retention_days=journal_raw.get("retention_days", JournalConfig.retention_days),
        ),
        antispam=AntispamConfig(
            antivirus=antispam_raw.get("antivirus", AntispamConfig.antivirus),
        ),
        postfix=PostfixConfig(
            tls_cert=Path(postfix_raw["tls_cert"]) if postfix_raw.get("tls_cert") else None,
            tls_key=Path(postfix_raw["tls_key"]) if postfix_raw.get("tls_key") else None,
            message_size_limit=postfix_raw.get("message_size_limit",
                                               DEFAULT_MESSAGE_SIZE_LIMIT),
        ),
        lookup_sync=LookupSyncConfig(
            url=sync_raw["url"],
            api_key=sync_raw["api_key"],
            timeout=float(sync_raw.get("timeout", 10)),
        ) if sync_raw is not None else None,
        report=ReportConfig(
            url=report_raw["url"],
            api_key=report_raw["api_key"],
            timeout=float(report_raw.get("timeout", ReportConfig.timeout)),
        ) if report_raw is not None else None,
        log_level=str(raw.get("log_level", "INFO")).upper(),
    )


def check(path: str | Path) -> ConfigReport:
    """Read, parse and validate the config file. Never raises for bad input."""
    report = ConfigReport(path=str(path))
    try:
        text = Path(path).read_text()
    except OSError as exc:
        report.errors.append(f"cannot read file: {exc.strerror or exc}")
        return report
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        report.errors.append(f"invalid YAML: {exc}")
        return report
    validate(raw, report)
    if not report.errors:
        report.config = _build(raw)
    return report
