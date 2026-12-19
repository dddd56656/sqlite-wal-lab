"""Shared SQLite connection, PRAGMA, and transient-busy retry helpers."""

from __future__ import annotations

import platform
import random
import sqlite3
import sys
import time
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")

_BUSY_MARKERS = ("locked", "busy")


def is_busy_error(exc: BaseException) -> bool:
    """Return True if an exception represents SQLITE_BUSY or SQLITE_LOCKED."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _BUSY_MARKERS)


def connect_sqlite(
    db_path: str | Path,
    *,
    journal_mode: str = "WAL",
    synchronous: str = "FULL",
    busy_timeout_ms: int = 5000,
    foreign_keys: bool = True,
    apply_journal_mode: bool = False,
) -> sqlite3.Connection:
    """Open an autocommit SQLite connection with explicit PRAGMA settings.

    Uses ``isolation_level=None`` so every transaction boundary (``BEGIN``,
    ``BEGIN IMMEDIATE``, ``COMMIT``, ``ROLLBACK``) is explicit and consistent
    across Python 3.10+.
    """
    conn = sqlite3.connect(
        str(db_path),
        timeout=5.0,
        isolation_level=None,
        check_same_thread=True,
    )
    conn.row_factory = sqlite3.Row
    # Use a brief bootstrap timeout so concurrent connection setup does not fail
    # before the workload starts; enforce the caller's exact busy_timeout last.
    conn.execute("PRAGMA busy_timeout = 5000")
    if apply_journal_mode:
        cur_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).upper()
        if cur_mode != journal_mode.upper():
            conn.execute(f"PRAGMA journal_mode = {journal_mode}")
    conn.execute(f"PRAGMA synchronous = {synchronous}")
    conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    return conn


def init_db_pragmas(
    db_path: str | Path,
    *,
    journal_mode: str = "WAL",
    synchronous: str = "FULL",
    busy_timeout_ms: int = 5000,
    schema_sql: str = "",
) -> None:
    """Initialize database journal mode and optional schema on a fresh file."""
    conn = connect_sqlite(
        db_path,
        journal_mode=journal_mode,
        synchronous=synchronous,
        busy_timeout_ms=busy_timeout_ms,
        apply_journal_mode=True,
    )
    try:
        if schema_sql:
            conn.executescript(schema_sql)
    finally:
        conn.close()


def rollback_quietly(conn: sqlite3.Connection) -> None:
    """Roll back an active transaction without masking the primary error."""
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def retry_on_busy(
    fn: Callable[[], T],
    *,
    max_retries: int = 60,
    base_delay_s: float = 0.001,
    max_delay_s: float = 0.025,
    on_retry: Callable[[], None] | None = None,
) -> T:
    """Retry a callable on transient SQLITE_BUSY/SQLITE_LOCKED errors."""
    attempt = 0
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc) or attempt >= max_retries:
                raise
            attempt += 1
            if on_retry is not None:
                on_retry()
            delay = min(max_delay_s, base_delay_s * (1.5 ** min(attempt, 10)))
            time.sleep(delay * random.uniform(0.5, 1.5))


def runtime_env() -> dict[str, str]:
    """Capture non-sensitive environment metadata for reports."""
    return {
        "python_version": sys.version.split()[0],
        "sqlite_version": sqlite3.sqlite_version,
        "platform": platform.platform(),
        "machine": platform.machine() or "unknown",
    }
