"""rspamd in front of the router (#208 D15–D22): its configuration and its
history for ``trace``.

Configuration (U31): the router owns the files of ``deploy/rspamd/local.d/``
and nothing else. ``shpd-mail install``/``upgrade`` copy them to
``/etc/rspamd/local.d/`` (:func:`install_files`), ``doctor`` compares them
(:func:`compare`). Other files there and everything in ``override.d/`` belong
to the administrator. ``antivirus.conf`` is the one file that depends on
``config.yaml``: with ``antispam.antivirus: false`` it only says
``enabled = false``.

History (U38):
The controller listens on ``127.0.0.1:11334``; requests from localhost need
no password (``secure_ip``). Its history is short (``history_redis``
``nrows``, 200 by default) and has no Postfix queue ID (rspamd 3.8), so a
message is found by envelope sender, recipient, time and size. A message stopped
by the GTUBE test pattern is never written to the history at all.

The controller being down is never an error of the caller: :meth:`History.rows`
returns ``None`` and :attr:`History.error` says why.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx

CONTROLLER_URL = "http://127.0.0.1:11334"

#: Where rspamd merges our files into its own configuration.
TARGET_DIR = Path("/etc/rspamd/local.d")
ANTIVIRUS_FILE = "antivirus.conf"
_FILE_MODE = 0o644


# ---------------------------------------------------------------------------
# configuration files (U31)
# ---------------------------------------------------------------------------


def managed_names(source_dir: Path) -> list[str]:
    """The files the router owns: exactly those in the repository."""
    return sorted(p.name for p in Path(source_dir).iterdir() if p.is_file())


def _antivirus_disabled(original: bytes) -> bytes:
    """Keep the ownership comment at the top, switch the module off."""
    header = []
    for line in original.decode().splitlines(keepends=True):
        if not line.startswith("#"):
            break
        header.append(line)
    return ("".join(header)
            + "\n# antispam.antivirus: false in config.yaml (#208 U34).\n"
            + "enabled = false;\n").encode()


def expected_files(source_dir: Path, *, antivirus: bool) -> dict[str, bytes]:
    files = {name: (Path(source_dir) / name).read_bytes() for name in managed_names(source_dir)}
    if not antivirus and ANTIVIRUS_FILE in files:
        files[ANTIVIRUS_FILE] = _antivirus_disabled(files[ANTIVIRUS_FILE])
    return files


def compare(source_dir: Path, target_dir: Path = TARGET_DIR, *,
            antivirus: bool) -> dict[str, str]:
    """``ok``, ``missing`` or ``differs`` for every managed file."""
    result = {}
    for name, content in expected_files(source_dir, antivirus=antivirus).items():
        try:
            current = (Path(target_dir) / name).read_bytes()
        except FileNotFoundError:
            result[name] = "missing"
            continue
        result[name] = "ok" if current == content else "differs"
    return result


def install_files(source_dir: Path, target_dir: Path = TARGET_DIR, *,
                  antivirus: bool) -> list[str]:
    """Write the files that differ (temp file + rename); return their names."""
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    changed = []
    for name, content in expected_files(source_dir, antivirus=antivirus).items():
        target = target_dir / name
        try:
            if target.read_bytes() == content:
                continue
        except FileNotFoundError:
            pass
        fd, tmp = tempfile.mkstemp(dir=target_dir, prefix=f".{name}.")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.chmod(tmp, _FILE_MODE)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        changed.append(name)
    return changed


# ---------------------------------------------------------------------------
# history (U38)
# ---------------------------------------------------------------------------

#: Symbols that name a virus found by the antivirus module (antivirus.conf).
VIRUS_SYMBOLS = ("CLAM_VIRUS",)
#: How many of the highest scoring symbols ``trace`` shows for spam.
TOP_SYMBOLS = 5


class HistorySource(Protocol):
    error: str | None

    def rows(self) -> list[dict[str, Any]] | None: ...


@dataclass
class History:
    """``GET /history`` of the rspamd controller, fetched once and cached."""

    url: str = CONTROLLER_URL
    timeout: float = 3.0
    client: httpx.Client | None = None
    error: str | None = None
    _rows: list[dict[str, Any]] | None = field(default=None, init=False, repr=False)
    _fetched: bool = field(default=False, init=False, repr=False)

    def rows(self) -> list[dict[str, Any]] | None:
        if self._fetched:
            return self._rows
        self._fetched = True
        http = self.client or httpx.Client(timeout=self.timeout)
        try:
            response = http.get(self.url.rstrip("/") + "/history")
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            return None
        finally:
            if self.client is None:
                http.close()
        rows = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            self.error = "unexpected answer of /history"
            return None
        self._rows = [r for r in rows if isinstance(r, dict)]
        return self._rows


@dataclass(frozen=True)
class Scan:
    """What rspamd decided about one message (for ``trace``)."""

    action: str
    score: float | None
    required_score: float | None
    viruses: list[str]
    symbols: list[str]  # top spam symbols, "NAME(score)"
    unix_time: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action, "score": self.score, "required_score": self.required_score,
            "viruses": self.viruses, "symbols": self.symbols, "unix_time": self.unix_time,
        }


def find(
    rows: list[dict[str, Any]], *, sender: str | None, recipients: set[str], at: datetime,
    window: timedelta, size: int | None = None,
) -> Scan | None:
    """The history row of a message: same envelope sender, one of its
    recipients, within ``window`` of ``at``; the closest in time wins.

    ``size`` (END-OF-MESSAGE of the policy) equals the ``size`` rspamd
    records — it tells apart messages of one sender sent in the same
    second, which time alone cannot."""
    sender_l = (sender or "").lower()
    rcpts = {r.lower() for r in recipients if r}
    best: tuple[float, dict[str, Any]] | None = None
    for row in rows:
        try:
            ts = datetime.fromtimestamp(float(row.get("unix_time")), UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        delta = abs((ts - at).total_seconds())
        if delta > window.total_seconds():
            continue
        if (row.get("sender_smtp") or "").lower() != sender_l:
            continue
        row_rcpts = row.get("rcpt_smtp") or []
        if isinstance(row_rcpts, str):
            row_rcpts = [row_rcpts]
        if rcpts and not rcpts & {str(r).lower() for r in row_rcpts}:
            continue
        if size is not None and isinstance(row.get("size"), int) and row["size"] != size:
            continue
        if best is None or delta < best[0]:
            best = (delta, row)
    return _scan(best[1]) if best else None


def _number(value: Any) -> float | None:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _scan(row: dict[str, Any]) -> Scan:
    symbols = row.get("symbols") if isinstance(row.get("symbols"), dict) else {}
    viruses: list[str] = []
    scored: list[tuple[float, str]] = []
    for name, sym in symbols.items():
        sym = sym if isinstance(sym, dict) else {}
        options = [str(o) for o in sym.get("options") or []]
        if name.startswith(VIRUS_SYMBOLS) and not name.endswith("_FAIL"):
            viruses.extend(options or [name])
            continue
        score = _number(sym.get("score")) or 0.0
        if score > 0:
            scored.append((score, name))
    scored.sort(key=lambda s: (-s[0], s[1]))
    unix_time = row.get("unix_time")
    return Scan(
        action=str(row.get("action") or "?"),
        score=_number(row.get("score")),
        required_score=_number(row.get("required_score")),
        viruses=viruses,
        symbols=[f"{name}({score:g})" for score, name in scored[:TOP_SYMBOLS]],
        unix_time=int(unix_time) if isinstance(unix_time, (int, float)) else None,
    )
