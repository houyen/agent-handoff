import sqlite3
import tempfile
import unittest
from pathlib import Path

from support import SRC  # noqa: F401
import agent_handoff.store as st
from agent_handoff.store import SCHEMA_VERSION, Store


class BaseModeMigrationTest(unittest.TestCase):
    def test_a_version_5_database_upgrades_and_old_rows_read_as_head(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        home = Path(holder.name) / "old"
        home.mkdir()
        conn = sqlite3.connect(home / "board.sqlite3")
        conn.executescript(st.SCHEMA_PATH.read_text())
        conn.execute("PRAGMA user_version=1")
        for path in sorted(st.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name[:3])
            if version <= 5:
                conn.executescript(f"BEGIN;\n{path.read_text()}\nPRAGMA user_version={version};\nCOMMIT;")
        conn.execute("INSERT INTO repos (repo_id, display_name, kind, created_at) VALUES ('r','r','git','t')")
        conn.execute("INSERT INTO tasks (task_id, repo_id, title, created_at, updated_at) VALUES ('T-1','r','t','t','t')")
        conn.execute("INSERT INTO steps (step_id, task_id, position, title, role, created_at) VALUES ('S','T-1',1,'s','implementer','t')")
        conn.execute("INSERT INTO dispatch_intents (intent_key, task_id, step_id, status, input_json, created_at, updated_at)"
                     " VALUES ('I','T-1','S','ready','{}','t','t')") if False else None
        conn.close()
        store = Store(home)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        columns = {r[1]: r for r in store.conn.execute("PRAGMA table_info(attempt_worktrees)")}
        self.assertIn("base_mode", columns)
        self.assertEqual(columns["base_mode"][4], "'head'")  # the default old rows get

    def test_only_known_base_modes_are_accepted(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        store = Store(Path(holder.name) / "h")
        self.addCleanup(store.close)
        with self.assertRaises(sqlite3.IntegrityError):
            store.conn.execute("PRAGMA foreign_keys=OFF")
            store.conn.execute(
                "INSERT INTO attempt_worktrees (attempt_id,name,path,repo_path,base_commit,state,created_at,updated_at,base_mode)"
                " VALUES ('a','n','p','r','b','created','t','t','bogus')")
