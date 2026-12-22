"""Tests for restoring a backup from an older database schema version."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import store as store_mod
from agent_handoff.backup import create_backup, restore_backup
from agent_handoff.board import Board


class BackupUpgradeTests(unittest.TestCase):
    def test_restore_older_schema_backup_upgrades_to_current_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            old_home = tmp_path / "old-home"
            new_home = tmp_path / "new-home"
            backup_path = tmp_path / "backup"
            v4_migrations = tmp_path / "migrations-v4"
            v4_migrations.mkdir()
            for path in sorted(store_mod.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
                if int(path.name[:3]) <= 4:
                    shutil.copy2(path, v4_migrations / path.name)

            sample_file = tmp_path / "note.txt"
            sample_file.write_text("hello from v4\n", encoding="utf-8")

            with (
                patch.object(store_mod, "SCHEMA_VERSION", 4),
                patch.object(store_mod, "MIGRATIONS_DIR", v4_migrations),
            ):
                old_board = Board(old_home)
                try:
                    version = old_board.store.conn.execute("PRAGMA user_version").fetchone()[0]
                    self.assertEqual(version, 4)
                    old_instance_id = old_board.instance_id()
                    task = old_board.create_task(tmp_path, "Legacy task")
                    artifact = old_board.add_artifact(
                        task_id=task["task_id"],
                        source_path=sample_file,
                        kind="data_file",
                    )
                    old_board.set_dispatch_enabled(False)
                    create_backup(old_board, backup_path)
                finally:
                    old_board.close()

            restore_backup(backup_path, new_home)

            upgraded_board = Board(new_home)
            try:
                version = upgraded_board.store.conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, store_mod.SCHEMA_VERSION)
                self.assertEqual(upgraded_board.instance_id(), old_instance_id)
                restored_artifact = upgraded_board.store.conn.execute(
                    "SELECT artifact_id FROM artifacts WHERE artifact_id = ?",
                    (artifact["artifact_id"],),
                ).fetchone()
                self.assertIsNotNone(restored_artifact)
                self.assertEqual(restored_artifact["artifact_id"], artifact["artifact_id"])
                export_dir = tmp_path / "exported"
                export_dir.mkdir()
                exported = upgraded_board.export_artifact(artifact["artifact_id"], 1, export_dir)
                self.assertEqual(Path(exported["path"]).read_text(encoding="utf-8"), "hello from v4\n")
            finally:
                upgraded_board.close()


if __name__ == "__main__":
    unittest.main()
