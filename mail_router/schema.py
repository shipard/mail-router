"""Versioned SQLite schemas (``queue.db``, ``journal.db``).

The version lives in ``PRAGMA user_version``. A migration list is ordered:
migration ``i`` (0-based) brings the database from version ``i`` to
``i + 1``, so the schema version known to the code is ``len(migrations)``.
Migrations only add (``CREATE TABLE``, ``CREATE INDEX``,
``ALTER TABLE … ADD COLUMN``); existing data never changes shape.

The first process that opens an out-of-date database migrates it under
``BEGIN IMMEDIATE``; others block on the lock, re-read the version and find
nothing to do. A database newer than the code is refused
(:class:`SchemaTooNew`) — that happens after an ``upgrade`` was rolled back.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

#: One migration = statements run in order inside one transaction.
#: ``executescript`` cannot be used: it commits before it starts.
Migration = Sequence[str]


class SchemaTooNew(Exception):
    """The database was written by a newer mail-router."""

    def __init__(self, name: str, found: int, known: int) -> None:
        self.name = name
        self.found = found
        self.known = known
        super().__init__(
            f"{name}: schema version {found} is newer than this code knows ({known}); "
            "the code was downgraded — upgrade again"
        )


def connect(path: str | Path, *, timeout: float = 30.0) -> sqlite3.Connection:
    """Open (and create) a database the way every process does: autocommit
    mode, WAL, rows as :class:`sqlite3.Row`, foreign keys on."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path, isolation_level=None, check_same_thread=False, timeout=timeout,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection, migrations: Sequence[Migration], *, name: str) -> int:
    """Bring the database to ``len(migrations)``; return the resulting version.

    Version 0 is both "empty file" and "created before versioning existed":
    migration 1 must therefore use ``IF NOT EXISTS`` so that it is a no-op on
    a database that already has the original tables.
    """
    known = len(migrations)
    version = user_version(conn)
    if version == known:
        return version
    if version > known:
        raise SchemaTooNew(name, version, known)
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = user_version(conn)  # another process may have migrated meanwhile
        if version > known:
            raise SchemaTooNew(name, version, known)
        for index in range(version, known):
            for statement in migrations[index]:
                conn.execute(statement)
        # PRAGMA does not take parameters; ``known`` is an int.
        conn.execute(f"PRAGMA user_version={known}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return known


def inspect(path: str | Path, *, known: int) -> dict[str, Any]:
    """Read-only look at a database for ``doctor``: never creates the file
    and never migrates. ``state`` is ``missing``, ``current``, ``old``
    (migrated by the next process start) or ``too_new`` (FAIL)."""
    path = Path(path)
    info: dict[str, Any] = {"path": str(path), "known": known, "version": None}
    if not path.exists():
        info["state"] = "missing"
        return info
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            info["version"] = user_version(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        info["state"] = "error"
        info["error"] = str(exc)
        return info
    version = info["version"]
    info["state"] = "current" if version == known else ("old" if version < known else "too_new")
    return info
