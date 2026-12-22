"""SQLite connections: opening, migrating, and running work on a connection's own thread."""

import asyncio
import re
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path

from vante.store import _merging
from vante.store.models import StoreError

BUSY_TIMEOUT_SECONDS = 5.0
"""How long a connection waits on SQLite locks (for example while a WAL checkpoint runs)."""

_MIGRATION_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")


class StoreVersionError(StoreError):
    """The database was written by a newer vante, so this one can't safely use it."""


def _migrations() -> list[tuple[int, str]]:
    """The migration scripts in order, as (version, SQL). Versions run 1, 2, 3 without gaps."""
    found = []
    for entry in resources.files("vante.store.migrations").iterdir():
        match = _MIGRATION_NAME.fullmatch(entry.name)
        if match is not None:
            found.append((int(match[1]), entry.read_text(encoding="utf-8")))
    found.sort()
    if [version for version, _ in found] != list(range(1, len(found) + 1)):
        raise RuntimeError("store migrations must be numbered 0001, 0002, ... without gaps")
    return found


def connect(path: Path) -> sqlite3.Connection:
    """Open a connection with vante's settings, without migrating."""
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def checkpoint_wal(path: Path) -> None:
    """Flush and truncate `path`'s write-ahead log if the database exists (ADR-0004)."""
    if not path.is_file():
        return
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the database up to the newest schema, in one transaction.

    WAL mode lets read-only commands read alongside the single writer; LangGraph
    checkpoints live in their own `checkpoints.db` (ADR-0004, ADR-0018). A database
    whose version is newer than this code knows is refused.
    """
    # SQLite answers with the mode it ended up in; it stays in its old mode when
    # WAL isn't possible, for example on some network filesystems.
    mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        raise StoreError(
            f"vante.db can't use WAL journaling (SQLite stayed in {mode!r} mode); "
            "keep the project on a local filesystem"
        )
    migrations = _migrations()
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > len(migrations):
            raise StoreVersionError(
                f"the database has schema version {current}, but this vante only knows "
                f"versions up to {len(migrations)}; upgrade vante to open it"
            )
        for version, sql in migrations[current:]:
            for statement in _statements(sql):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version:d}")
        if current < 9:
            # After every schema step, because it merges entities with the current code.
            _merging.migrate_account_aliases(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _statements(script: str) -> list[str]:
    """Split a SQL script into statements.

    `executescript` would commit before running, so a migration couldn't be
    applied in the same transaction that checked the schema version.
    """
    statements: list[str] = []
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statements.append(pending)
            pending = ""
    if pending.strip() and not all(
        line.strip().startswith("--") or not line.strip() for line in pending.splitlines()
    ):
        raise RuntimeError(f"incomplete SQL statement in a migration: {pending!r}")
    return statements


class Worker:
    """One SQLite connection that only ever runs on its own thread.

    Work is queued and runs one call at a time, so a worker is also a
    serializer: everything submitted to it happens in submission order.
    """

    def __init__(self, path: Path, name: str) -> None:
        self._path = path
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._conn: sqlite3.Connection | None = None
        self._stopped = False

    async def start(self, *, migrate_schema: bool) -> None:
        def open_connection() -> None:
            conn = connect(self._path)
            try:
                if migrate_schema:
                    migrate(conn)
            except BaseException:
                conn.close()
                raise
            self._conn = conn

        await self._submit(open_connection)

    async def run[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        """Run `work` with the connection on the worker's thread."""

        def call() -> T:
            if self._conn is None:
                raise StoreError("the store is closed")
            return work(self._conn)

        return await self._submit(call)

    async def stop(self) -> None:
        def close() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        if self._stopped:
            return
        try:
            await self._submit(close)
        finally:
            self._stopped = True
            self._executor.shutdown(wait=False)

    async def _submit[T](self, call: Callable[[], T]) -> T:
        if self._stopped:
            raise StoreError("the store is closed")
        return await asyncio.get_running_loop().run_in_executor(self._executor, call)
