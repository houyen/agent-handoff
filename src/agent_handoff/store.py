"""SQLite storage: connection, migrations, transactions and the idempotency ledger."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

from .errors import DatabaseUpgradeBlocked, EventConflict
from .file_lock import file_lock
from .process_lock import DispatcherBusy, DispatcherLock

SCHEMA_VERSION = 13
SCHEMA_PATH = Path(__file__).with_name("schema.sql")  # version 1 baseline
MIGRATIONS_DIR = Path(__file__).with_name("migrations")  # NNN_name.sql, applied in order above version 1


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def host_action_pending(conn: sqlite3.Connection, kind: str, attempt_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM settings WHERE key = ? AND value > ?",
        (f"host-action:{kind}:{attempt_id}", utc_now()),
    ).fetchone() is not None


class Store:
    """Owns the database file and the content-addressed blob directory under one home folder."""

    def __init__(self, home: Path | str, shared_across_threads: bool = False, write_lock=None):
        self._write_lock = write_lock if write_lock is not None else nullcontext()
        self.home = Path(home).expanduser().resolve()
        self.db_path = self.home / "board.sqlite3"
        self.blob_dir = self.home / "blobs"
        self.tmp_dir = self.home / "tmp"
        for directory in (self.home, self.blob_dir, self.tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: transactions are explicit (BEGIN IMMEDIATE) in `transaction()`.
        # The service shares one connection across handler threads and serializes calls with its own lock.
        self._conn = sqlite3.connect(
            self.db_path, isolation_level=None, timeout=5.0, check_same_thread=not shared_across_threads
        )
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._migrate()
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._tighten_posix_permissions()
        except BaseException:
            self._conn.close()
            raise

    def _tighten_posix_permissions(self) -> None:
        if os.name != "posix":
            return
        for directory in (self.home, self.blob_dir, self.tmp_dir):
            if directory.exists():
                os.chmod(directory, 0o700)
        for file_path in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
            self.home / "service.json",
        ):
            try:
                os.chmod(file_path, 0o600)
            except FileNotFoundError:
                pass

    def close(self) -> None:
        self._conn.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def _schema_version(self) -> int:
        current = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {current} is newer than this code supports ({SCHEMA_VERSION})"
            )
        return current

    def _migrate(self) -> None:
        if self._schema_version() == SCHEMA_VERSION:
            return
        with file_lock(self.db_path):  # processes that start at once take turns; the later ones find it done
            current = self._schema_version()
            if current == SCHEMA_VERSION:
                return
            if current == 0:
                self._apply_migrations(current)
                return
            # A service that dispatches holds this lock and may run older code, which cannot read a newer database.
            try:
                with DispatcherLock(self.home):
                    self._apply_migrations(current)
            except DispatcherBusy:
                raise DatabaseUpgradeBlocked(
                    f"the board database needs an upgrade from version {current} to {SCHEMA_VERSION}, but a running "
                    "service still uses it; restart the service, which upgrades the database itself"
                ) from None

    def _apply_migrations(self, current: int) -> None:
        if current == 0:
            self._conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            self._conn.execute("PRAGMA user_version=1")
            current = 1
        for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name[:3])
            if version <= current:
                continue
            # One script = one transaction: the DDL and the version bump commit together or not at all.
            script = f"BEGIN;\n{path.read_text(encoding='utf-8')}\nPRAGMA user_version={version};\nCOMMIT;"
            self._conn.executescript(script)
            current = version

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Write transaction. BEGIN IMMEDIATE takes the write lock up front, so check-then-insert is safe."""
        with self._write_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    @contextmanager
    def host_action(self, kind: str, attempt_id: str, eligible: Callable[[], bool]) -> Iterator[bool]:
        """Publish an irreversible action before releasing the writer gate to call the host."""
        key = f"host-action:{kind}:{attempt_id}"
        with self.transaction() as conn:
            started = not host_action_pending(conn, kind, attempt_id) and eligible()
            if started:
                # Outlive Orca's longest removal timeout, but allow retry after a crash.
                expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds")
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, expires, utc_now()),
                )
        try:
            yield started
        finally:
            if started:
                with self.transaction() as conn:
                    conn.execute("DELETE FROM settings WHERE key = ? AND value = ?", (key, expires))

    def clear_stale_worktree_actions(self) -> None:
        """While holding the dispatcher lock, restore copies the previous owner never removed."""
        with self.transaction() as conn:
            marked = conn.execute(
                "SELECT w.attempt_id, w.path, s.key FROM attempt_worktrees w JOIN settings s"
                " ON s.key = 'host-action:worktree:' || w.attempt_id WHERE w.state != 'removed'"
            ).fetchall()
            for row in marked:
                if Path(row["path"]).is_dir():
                    conn.execute(
                        "DELETE FROM settings WHERE key = ? OR key GLOB ?",
                        (row["key"], f"check-checkout:{row['attempt_id']}:*"),
                    )

    def execute_write(self, sql: str, parameters: tuple) -> None:
        """Serialize a single statement with the service's other writers."""
        with self._write_lock:
            self._conn.execute(sql, parameters)

    def run_idempotent(self, event_id: str | None, kind: str, operation: Callable[[], dict]) -> dict:
        """Run `operation` inside one transaction. A repeated event id returns the first stored result."""
        with self.transaction() as conn:
            if event_id is not None:
                row = conn.execute(
                    "SELECT kind, result_json FROM events WHERE event_id = ?", (event_id,)
                ).fetchone()
                if row is not None:
                    if row["kind"] != kind:
                        raise EventConflict(
                            f"event id {event_id!r} was already used for {row['kind']!r}, not {kind!r}"
                        )
                    return json.loads(row["result_json"])
            result = operation()
            if event_id is not None:
                conn.execute(
                    "INSERT INTO events (event_id, kind, result_json, created_at) VALUES (?, ?, ?, ?)",
                    (event_id, kind, json.dumps(result, sort_keys=True), utc_now()),
                )
            return result
