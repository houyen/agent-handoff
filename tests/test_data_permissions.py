"""Tests for POSIX data-folder and database file permissions."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff.store import Store


@unittest.skipUnless(os.name == "posix", "POSIX permissions only")
class DataPermissionsTests(unittest.TestCase):
    def test_new_store_sets_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "board-home"
            store = Store(home)
            try:
                for directory in (home, store.blob_dir, store.tmp_dir):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

                self.assertEqual(stat.S_IMODE(store.db_path.stat().st_mode), 0o600)
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{store.db_path}{suffix}")
                    if sidecar.exists():
                        self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)
            finally:
                store.close()

    def test_existing_open_permissions_are_tightened_on_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "board-home"
            store = Store(home)
            store.close()

            service_json = home / "service.json"
            service_json.write_text("{}", encoding="utf-8")

            for directory in (home, store.blob_dir, store.tmp_dir):
                os.chmod(directory, 0o755)
            for file_path in (
                store.db_path,
                Path(f"{store.db_path}-wal"),
                Path(f"{store.db_path}-shm"),
                service_json,
            ):
                if file_path.exists():
                    os.chmod(file_path, 0o644)

            reopened = Store(home)
            try:
                for directory in (home, reopened.blob_dir, reopened.tmp_dir):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                for file_path in (
                    reopened.db_path,
                    Path(f"{reopened.db_path}-wal"),
                    Path(f"{reopened.db_path}-shm"),
                    service_json,
                ):
                    if file_path.exists():
                        self.assertEqual(stat.S_IMODE(file_path.stat().st_mode), 0o600)
            finally:
                reopened.close()


if __name__ == "__main__":
    unittest.main()
