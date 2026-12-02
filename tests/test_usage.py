import json
import logging
import tempfile
import unittest
from pathlib import Path

from support import SRC  # noqa: F401  (sets the import path)

from agent_handoff.board import Board
from agent_handoff.usage import EVENTS, UsageLog


class UsageLogTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = Board(Path(self._tmp.name))
        self.addCleanup(self.board.close)
        self.log = self.board.usage

    def rows(self):
        return [dict(r) for r in self.board.store.conn.execute("SELECT * FROM usage_events ORDER BY seq")]

    def test_an_event_is_stored_with_its_columns_and_a_utc_time(self):
        ok = self.log.record("step_added", actor="coordinator", surface="cli", repo_id="r-1", task_id="T-1",
                             step_role="implementer", duration_ms=12, outcome="ok", detail={"count": 2})
        self.assertTrue(ok)
        (row,) = self.rows()
        self.assertEqual((row["event"], row["actor"], row["surface"], row["task_id"], row["step_role"]),
                         ("step_added", "coordinator", "cli", "T-1", "implementer"))
        self.assertEqual(json.loads(row["detail_json"]), {"count": 2})
        self.assertTrue(row["ts"].endswith("+00:00"))

    def test_an_unknown_event_actor_or_surface_is_refused_not_stored(self):
        self.assertFalse(self.log.record("made_up", actor="user", surface="ui"))
        self.assertFalse(self.log.record("step_added", actor="robot", surface="ui"))
        self.assertFalse(self.log.record("step_added", actor="user", surface="telepathy"))
        self.assertEqual(self.rows(), [])

    def test_every_planned_event_name_is_lowercase_code(self):
        for name in EVENTS:
            self.assertRegex(name, r"^[a-z_]+$")

    def test_a_storage_failure_never_reaches_the_caller(self):
        self.board.store.conn.execute("DROP TABLE usage_events")
        with self.assertLogs("agent_handoff.usage", level=logging.WARNING):
            self.assertFalse(self.log.record("step_added", actor="user", surface="ui"))

    def test_free_text_ids_paths_and_secrets_never_reach_the_table(self):
        secret = "Zk3pQ9vT" + "t2LmN8xRw5YhB1cD7fGjK4sA6uEoI0aXq-_"  # fake, built at runtime
        self.log.record("action", actor="user", surface="ui",
                        task_id="/srv/example/project", attempt_id="AT-9 please fix the login",
                        outcome=secret, detail={"path": "/srv/example/project/file.py", "note": "write the report now",
                                                "token": secret, "ok_code": "quota", "n": 3, "Bad Key": 1, "flag": True})
        (row,) = self.rows()
        self.assertIsNone(row["task_id"])
        self.assertIsNone(row["attempt_id"])
        self.assertIsNone(row["outcome"])
        self.assertEqual(json.loads(row["detail_json"]), {"ok_code": "quota", "n": 3, "flag": True})
        self.assertNotIn(secret, json.dumps(row))
        self.assertNotIn("/srv", json.dumps(row))

    def test_acting_sets_the_default_actor_and_surface_only_inside_the_block(self):
        with self.log.acting("coordinator", "cli"):
            self.log.record("step_added")
        self.log.record("step_added")
        self.assertEqual([(r["actor"], r["surface"]) for r in self.rows()], [("coordinator", "cli"), ("system", "system")])

    def test_a_process_default_applies_outside_acting_blocks(self):
        self.log.default = ("coordinator", "cli")
        self.log.record("step_added")
        self.assertEqual([(r["actor"], r["surface"]) for r in self.rows()], [("coordinator", "cli")])

    def test_a_backup_carries_the_usage_log_into_a_restored_board(self):
        import sqlite3

        from agent_handoff import backup

        self.log.record("step_added", actor="user", surface="ui", task_id="T-1")
        dest, home = Path(self._tmp.name) / "bk", Path(self._tmp.name) / "restored"
        self.board.set_dispatch_enabled(False)
        backup.create_backup(self.board, dest)
        backup.restore_backup(dest, home, {})
        copy = sqlite3.connect(home / "board.sqlite3")
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute("SELECT event, task_id FROM usage_events").fetchall(), [("step_added", "T-1")])

    def test_prune_drops_only_old_rows(self):
        self.log.record("step_added", actor="user", surface="ui")
        self.board.store.conn.execute("UPDATE usage_events SET ts = '2020-01-01T00:00:00+00:00'")
        self.log.record("step_moved", actor="user", surface="ui")
        self.assertEqual(self.log.prune(days=180), 1)
        self.assertEqual([r["event"] for r in self.rows()], ["step_moved"])


if __name__ == "__main__":
    unittest.main()
