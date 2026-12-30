"""Tests guarding SQLite schema upgrades while another process holds dispatcher.lock."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from support import TempDirTestCase

from agent_handoff import demo, store as store_mod
from agent_handoff.backup import create_backup, restore_backup
from agent_handoff.board import Board
from agent_handoff.errors import BoardError
from agent_handoff.service import AgentHandoffService
from agent_handoff.store import SCHEMA_VERSION, Store

SRC = Path(__file__).resolve().parents[1] / "src"
ENV = dict(os.environ, PYTHONPATH=str(SRC))


def _spawn_python(code: str, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        env=ENV,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "agent_handoff", "--home", str(home), *args],
        capture_output=True,
        text=True,
        env=ENV,
        timeout=30,
    )


def _read_schema_version(db_path: Path) -> int:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


def _copy_migrations_up_to(dest: Path, max_version: int) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    for path in sorted(store_mod.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
        if int(path.name[:3]) <= max_version:
            shutil.copy2(path, dest / path.name)
    return dest


class UpgradeGuardTest(TempDirTestCase):
    HOLDER_SCRIPT = """
        import sys
        from agent_handoff.process_lock import DispatcherLock

        lock = DispatcherLock(sys.argv[1])
        lock.acquire()
        print("held", flush=True)
        sys.stdin.readline()
        lock.release()
        print("released", flush=True)
    """

    def _make_old_board(self, home: Path, version: int = 12, rollback_mode: bool = False) -> str:
        """Create a board database at `version` with one task and return its task_id."""
        migrations = _copy_migrations_up_to(self.tmp / f"migrations-v{version}-{home.name}", version)
        repo_dir = self.tmp / f"repo-{home.name}"
        repo_dir.mkdir(parents=True, exist_ok=True)
        with (
            patch.object(store_mod, "SCHEMA_VERSION", version),
            patch.object(store_mod, "MIGRATIONS_DIR", migrations),
        ):
            board = Board(home)
            try:
                task_id = board.create_task(repo_dir, "Keep this task")["task_id"]
                if rollback_mode:
                    board.store.conn.execute("PRAGMA journal_mode=DELETE")
            finally:
                board.close()
        self.assertEqual(_read_schema_version(home / "board.sqlite3"), version)
        return task_id

    def _hold_lock_in_child(self, home: Path) -> subprocess.Popen:
        proc = _spawn_python(self.HOLDER_SCRIPT, str(home))
        self.addCleanup(self._stop_child, proc)
        line = proc.stdout.readline().strip()
        self.assertEqual(line, "held", proc.stderr.read() if line != "held" else "")
        return proc

    def _release_child_lock(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        assert proc.stdin is not None
        proc.stdin.write("go\n")
        proc.stdin.flush()
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("released", out)

    def _stop_child(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    # ---- Case 1: database needs upgrade and another process holds dispatcher.lock ----------

    def test_refuses_upgrade_when_another_process_holds_dispatcher_lock(self) -> None:
        self._make_old_board(self.home, version=12, rollback_mode=True)
        db_path = self.home / "board.sqlite3"
        before_bytes = db_path.read_bytes()
        before_tables = _table_names(db_path)
        self.assertNotIn("lessons", before_tables)

        self._hold_lock_in_child(self.home)
        with self.assertRaises(BoardError) as raised:
            Store(self.home)

        err = raised.exception
        self.assertEqual(err.code, "database_upgrade_blocked")
        self.assertIn("restart", err.message.lower())

        self.assertEqual(_read_schema_version(db_path), 12)
        self.assertEqual(_table_names(db_path), before_tables)
        self.assertEqual(db_path.read_bytes(), before_bytes)
        self.assertFalse(Path(f"{db_path}-wal").exists())

    def test_cli_prints_json_error_and_nonzero_exit_when_upgrade_blocked(self) -> None:
        task_id = self._make_old_board(self.home, version=12)
        self._hold_lock_in_child(self.home)

        completed = _run_cli(self.home, "task", "show", "--task", task_id)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout.strip(), "")
        payload = json.loads(completed.stderr)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "database_upgrade_blocked")
        self.assertIn("restart", payload["error"]["message"].lower())
        self.assertEqual(_read_schema_version(self.home / "board.sqlite3"), 12)

    def test_running_old_service_survives_new_cli_command_and_upgrade_runs_after_stop(self) -> None:
        migrations_v12 = _copy_migrations_up_to(self.tmp / "migrations-v12-svc", 12)
        task_id = self._make_old_board(self.home, version=12)

        old_service_code = """
            import sys
            from pathlib import Path
            from unittest.mock import patch
            from agent_handoff import store as store_mod
            from agent_handoff.service import AgentHandoffService

            home = Path(sys.argv[1])
            migrations = Path(sys.argv[2])
            task_id = sys.argv[3]
            with (
                patch.object(store_mod, "SCHEMA_VERSION", 12),
                patch.object(store_mod, "MIGRATIONS_DIR", migrations),
            ):
                service = AgentHandoffService(home, dispatcher_factory=lambda b: None, auto_dispatch=True)
                service.start()
                print("started", flush=True)
                sys.stdin.readline()
                with service._operation_board() as board:
                    title = board.get_task(task_id)["title"]
                print(f"still-ok:{title}", flush=True)
                sys.stdin.readline()
                service.stop()
                print("stopped", flush=True)
        """
        svc = _spawn_python(old_service_code, str(self.home), str(migrations_v12), task_id)
        self.addCleanup(self._stop_child, svc)
        self.assertEqual(svc.stdout.readline().strip(), "started")

        # New code tries an ordinary CLI command while the old v12 service runs.
        refused = _run_cli(self.home, "dispatch", "status")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(json.loads(refused.stderr)["error"]["code"], "database_upgrade_blocked")
        self.assertEqual(_read_schema_version(self.home / "board.sqlite3"), 12)

        # The old v12 service can still open further connections without hitting RuntimeError.
        assert svc.stdin is not None
        svc.stdin.write("check\n")
        svc.stdin.flush()
        self.assertEqual(svc.stdout.readline().strip(), "still-ok:Keep this task")

        # Once the old service stops, the new code upgrades the database as usual.
        svc.stdin.write("stop\n")
        svc.stdin.flush()
        out, err = svc.communicate(timeout=15)
        self.assertEqual(svc.returncode, 0, err)
        self.assertIn("stopped", out)

        allowed = _run_cli(self.home, "dispatch", "status")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(_read_schema_version(self.home / "board.sqlite3"), SCHEMA_VERSION)

    # ---- Case 2: no other process holds the lock -> upgrade happens as today ---------------

    def test_upgrades_when_no_process_holds_lock(self) -> None:
        task_id = self._make_old_board(self.home, version=12)
        board = Board(self.home)
        self.addCleanup(board.close)
        self.assertEqual(_read_schema_version(self.home / "board.sqlite3"), SCHEMA_VERSION)
        self.assertEqual(board.get_task(task_id)["title"], "Keep this task")
        self.assertEqual(board.list_lessons(), [])

    def test_upgrades_after_other_process_releases_lock(self) -> None:
        self._make_old_board(self.home, version=12)
        holder = self._hold_lock_in_child(self.home)

        with self.assertRaises(BoardError) as raised:
            Store(self.home)
        self.assertEqual(raised.exception.code, "database_upgrade_blocked")

        self._release_child_lock(holder)

        store = Store(self.home)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_starting_service_upgrades_older_database_when_lock_is_free(self) -> None:
        task_id = self._make_old_board(self.home, version=12)
        service = AgentHandoffService(self.home, dispatcher_factory=lambda b: None, auto_dispatch=True)
        service.start()
        self.addCleanup(service.stop)

        self.assertEqual(_read_schema_version(self.home / "board.sqlite3"), SCHEMA_VERSION)
        self.assertEqual(service.board.get_task(task_id)["title"], "Keep this task")

    # ---- Case 3: no upgrade needed -> commands keep working alongside running service ------

    def test_commands_work_alongside_running_service_when_no_upgrade_needed(self) -> None:
        board = Board(self.home)
        repo_dir = self.tmp / "repo-current"
        repo_dir.mkdir()
        task_id = board.create_task(repo_dir, "Current schema task")["task_id"]
        board.close()

        self._hold_lock_in_child(self.home)

        start = time.monotonic()
        store = Store(self.home)
        store.close()
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)

        completed = _run_cli(self.home, "task", "show", "--task", task_id)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["title"], "Current schema task")

    def test_a_running_process_leaves_a_migration_file_added_later_alone(self) -> None:
        # Pulling new code puts its migration on disk while the old process still opens connections.
        migrations = _copy_migrations_up_to(self.tmp / "migrations-live", SCHEMA_VERSION)
        with patch.object(store_mod, "MIGRATIONS_DIR", migrations):
            Store(self.home).close()
            (migrations / f"{SCHEMA_VERSION + 1:03d}_later.sql").write_text(
                "CREATE TABLE later (x INTEGER);", encoding="utf-8")
            for _ in range(2):
                Store(self.home).close()
        self.assertEqual(_read_schema_version(self.home / "board.sqlite3"), SCHEMA_VERSION)
        self.assertNotIn("later", _table_names(self.home / "board.sqlite3"))

    # ---- Case 4: brand-new home, restore, demo, and service opening further connections ----

    def test_brand_new_home_initializes_even_if_dispatcher_lock_is_held(self) -> None:
        fresh = self.tmp / "brand-new"
        self._hold_lock_in_child(fresh)
        store = Store(fresh)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_restore_from_older_schema_and_demo_keep_working(self) -> None:
        old_home = self.tmp / "old-for-backup"
        backup_dir = self.tmp / "backup"
        restored_home = self.tmp / "restored"
        self._make_old_board(old_home, version=12)

        migrations_v12 = _copy_migrations_up_to(self.tmp / "migrations-v12-bk", 12)
        with (
            patch.object(store_mod, "SCHEMA_VERSION", 12),
            patch.object(store_mod, "MIGRATIONS_DIR", migrations_v12),
        ):
            old_board = Board(old_home)
            try:
                old_board.set_dispatch_enabled(False)
                create_backup(old_board, backup_dir)
            finally:
                old_board.close()

        restore_backup(backup_dir, restored_home)
        self.assertEqual(_read_schema_version(restored_home / "board.sqlite3"), SCHEMA_VERSION)

        demo_home = self.tmp / "demo-home"
        demo.seed_demo(demo_home)
        self.assertEqual(_read_schema_version(demo_home / "board.sqlite3"), SCHEMA_VERSION)

    def test_running_service_opening_further_connections_keeps_working(self) -> None:
        service = AgentHandoffService(self.home, dispatcher_factory=lambda b: None, auto_dispatch=True)
        service.start()
        self.addCleanup(service.stop)

        with service._operation_board() as op_board:
            self.assertEqual(
                op_board.store.conn.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )

    # ---- Case 5: database newer than code is still refused as today ------------------------

    def test_newer_database_still_raises_runtime_error_with_or_without_lock(self) -> None:
        store = Store(self.home)
        store.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
        store.close()

        with self.assertRaisesRegex(RuntimeError, "newer than this code supports"):
            Store(self.home)

        self._hold_lock_in_child(self.home)
        with self.assertRaisesRegex(RuntimeError, "newer than this code supports"):
            Store(self.home)

    # ---- Concurrency & mid-release edge cases ----------------------------------------------

    def test_multiple_processes_starting_at_once_on_older_database_all_succeed(self) -> None:
        # Use v10 so migrations include ALTER TABLE ADD COLUMN (011) and CREATE TABLE (012, 013).
        task_id = self._make_old_board(self.home, version=10)
        go_file = self.tmp / "go"

        worker_code = """
            import sys, time
            from pathlib import Path
            from agent_handoff.board import Board
            from agent_handoff.store import SCHEMA_VERSION

            home = Path(sys.argv[1])
            go = Path(sys.argv[2])
            task_id = sys.argv[3]
            print("ready", flush=True)
            while not go.exists():
                time.sleep(0.005)
            board = Board(home)
            try:
                version = board.store.conn.execute("PRAGMA user_version").fetchone()[0]
                assert version == SCHEMA_VERSION, f"expected {SCHEMA_VERSION}, got {version}"
                assert board.get_task(task_id)["title"] == "Keep this task"
                assert board.list_lessons() == []
            finally:
                board.close()
            print("ok", flush=True)
        """
        workers = [_spawn_python(worker_code, str(self.home), str(go_file), task_id) for _ in range(4)]
        for worker in workers:
            self.addCleanup(self._stop_child, worker)
            self.assertEqual(worker.stdout.readline().strip(), "ready")

        go_file.write_text("start\n", encoding="utf-8")
        for worker in workers:
            out, err = worker.communicate(timeout=30)
            self.assertEqual(worker.returncode, 0, err)
            self.assertEqual(out.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
