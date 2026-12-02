"""Storage layer for per-attempt worktrees: migration 005, registration and state rules. Fake data only."""

import sqlite3
import unittest

from support import TempDirTestCase

from agent_handoff import attempt_worktrees as aw
from agent_handoff import store as st
from agent_handoff.errors import BoardError, InvalidInput, NotFound
from agent_handoff.store import SCHEMA_VERSION, Store

ARGS = ("wt-1", "/tmp/fake/wt-1", "attempt/at-1", "/tmp/fake/repo", "abc123")


def seed_attempt(conn, n=1):
    """Insert the minimum rows an attempt needs; returns (attempt_id, task_id)."""
    now = "2026-01-01T00:00:00+00:00"
    conn.execute("INSERT OR IGNORE INTO repos (repo_id, display_name, kind, created_at) VALUES ('r', 'r', 'git', ?)", (now,))
    conn.execute(
        "INSERT INTO tasks (task_id, repo_id, title, created_at, updated_at) VALUES (?, 'r', 't', ?, ?)",
        (f"T-{n}", now, now),
    )
    conn.execute(
        "INSERT INTO steps (step_id, task_id, position, title, role, created_at) VALUES (?, ?, 1, 's', 'implementer', ?)",
        (f"S-{n}", f"T-{n}", now),
    )
    conn.execute(
        "INSERT INTO dispatch_intents (intent_key, task_id, step_id, input_json, input_hash, status, created_by,"
        " created_at, updated_at) VALUES (?, ?, ?, '{}', 'h', 'ready', 'u', ?, ?)",
        (f"K-{n}", f"T-{n}", f"S-{n}", now, now),
    )
    conn.execute(
        "INSERT INTO attempts (attempt_id, intent_key, number, state, request_id, created_by, created_at, updated_at)"
        " VALUES (?, ?, 1, 'queued', ?, 'u', ?, ?)",
        (f"AT-{n}", f"K-{n}", f"R-{n}", now, now),
    )
    return f"AT-{n}", f"T-{n}"


class AttemptWorktreesTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.conn = self.store.conn
        self.at, self.task = seed_attempt(self.conn)

    def register(self, attempt=None):
        return aw.register(self.conn, attempt or self.at, *ARGS)

    def test_schema_version_is_current_and_table_exists(self):
        from agent_handoff.store import MIGRATIONS_DIR

        newest = max(int(path.name[:3]) for path in MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
        self.assertEqual(SCHEMA_VERSION, newest)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(attempt_worktrees)")]
        self.assertEqual(
            cols,
            ["attempt_id", "name", "path", "branch", "repo_path", "base_commit", "state", "tree_sha",
             "diff_artifact_id", "note", "created_at", "updated_at", "base_mode"],
        )
        indexes = [r[1] for r in self.conn.execute("PRAGMA index_list(attempt_worktrees)")]
        self.assertTrue(any(n == "attempt_worktrees_by_state" for n in indexes))

    def test_store_reopens_cleanly_at_the_current_version(self):
        self.register()
        self.store.close()
        again = Store(self.home)
        self.addCleanup(again.close)
        self.assertEqual(again.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(aw.get(again.conn, self.at)["state"], "created")

    def test_migration_upgrades_a_version_four_database(self):
        old_home = self.tmp / "old-home"
        old_home.mkdir()
        conn = sqlite3.connect(old_home / "board.sqlite3")
        conn.executescript(st.SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA user_version=1")
        for path in sorted(st.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name[:3])
            if version <= 4:
                conn.executescript(f"BEGIN;\n{path.read_text(encoding='utf-8')}\nPRAGMA user_version={version};\nCOMMIT;")
        conn.close()
        upgraded = Store(old_home)
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(aw.list_by_state(upgraded.conn, ("created",)), [])

    def test_register_inserts_created_row_with_plain_dict(self):
        row = self.register()
        self.assertEqual(
            set(row),
            {"attempt_id", "name", "path", "branch", "repo_path", "base_commit", "state", "tree_sha",
             "diff_artifact_id", "note", "created_at", "updated_at", "base_mode"},
        )
        self.assertIs(type(row), dict)
        self.assertEqual(row["state"], "created")
        self.assertEqual(row["name"], "wt-1")
        self.assertIsNone(row["tree_sha"])
        self.assertEqual(aw.get(self.conn, self.at), row)

    def test_register_accepts_null_branch(self):
        row = aw.register(self.conn, self.at, "n", "/p", None, "/r", "c")
        self.assertIsNone(row["branch"])
        self.assertEqual(aw.register(self.conn, self.at, "n", "/p", None, "/r", "c"), row)

    def test_register_is_idempotent_for_identical_values(self):
        first = self.register()
        aw.mark_captured(self.conn, self.at, "tree1")
        second = self.register()
        self.assertEqual(second["state"], "captured")
        self.assertEqual(second["created_at"], first["created_at"])

    def test_register_with_any_different_value_raises_invalid_input(self):
        self.register()
        variants = [
            ("other", "/tmp/fake/wt-1", "attempt/at-1", "/tmp/fake/repo", "abc123"),
            ("wt-1", "/other", "attempt/at-1", "/tmp/fake/repo", "abc123"),
            ("wt-1", "/tmp/fake/wt-1", "other", "/tmp/fake/repo", "abc123"),
            ("wt-1", "/tmp/fake/wt-1", None, "/tmp/fake/repo", "abc123"),
            ("wt-1", "/tmp/fake/wt-1", "attempt/at-1", "/other", "abc123"),
            ("wt-1", "/tmp/fake/wt-1", "attempt/at-1", "/tmp/fake/repo", "other"),
        ]
        for args in variants:
            with self.subTest(args=args), self.assertRaises(InvalidInput):
                aw.register(self.conn, self.at, *args)

    def test_register_unknown_attempt_raises_not_found(self):
        with self.assertRaises(NotFound):
            aw.register(self.conn, "AT-999", *ARGS)

    def test_register_blank_fields_raise_invalid_input(self):
        for index in (0, 1, 3, 4):
            for blank in ("", "   "):
                args = list(ARGS)
                args[index] = blank
                with self.subTest(index=index, blank=blank), self.assertRaises(InvalidInput):
                    aw.register(self.conn, self.at, *args)
        self.assertIsNone(aw.get(self.conn, self.at))

    def test_get_unknown_returns_none(self):
        self.assertIsNone(aw.get(self.conn, "AT-404"))

    def test_foreign_key_on_attempt_is_enforced_by_the_database(self):
        now = "2026-01-01T00:00:00+00:00"
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO attempt_worktrees (attempt_id, name, path, repo_path, base_commit, state, created_at,"
                " updated_at) VALUES ('AT-404', 'n', 'p', 'r', 'c', 'created', ?, ?)",
                (now, now),
            )

    def test_foreign_key_on_diff_artifact_is_enforced(self):
        self.register()
        with self.assertRaises(sqlite3.IntegrityError):
            aw.mark_captured(self.conn, self.at, "tree1", "ART-404")

    def test_captured_can_reference_a_real_artifact(self):
        self.register()
        self.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, name, kind, created_at) VALUES ('ART-1', ?, 'd', 'diff', 'x')",
            (self.task,),
        )
        row = aw.mark_captured(self.conn, self.at, "tree1", "ART-1")
        self.assertEqual(row["diff_artifact_id"], "ART-1")

    def test_state_check_constraint_rejects_unknown_state(self):
        self.register()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE attempt_worktrees SET state = 'bogus'")

    def test_list_by_state_orders_by_created_at_then_attempt_id(self):
        at2, _ = seed_attempt(self.conn, 2)
        at3, _ = seed_attempt(self.conn, 3)
        for at in (self.at, at2, at3):
            aw.register(self.conn, at, *ARGS)
        self.conn.execute("UPDATE attempt_worktrees SET created_at = '2026-01-02' WHERE attempt_id = ?", (self.at,))
        self.conn.execute("UPDATE attempt_worktrees SET created_at = '2026-01-01' WHERE attempt_id IN (?, ?)", (at3, at2))
        aw.mark_kept(self.conn, at3)
        ids = [r["attempt_id"] for r in aw.list_by_state(self.conn, ("created", "kept"))]
        self.assertEqual(ids, [at2, at3, self.at])
        self.assertEqual([r["attempt_id"] for r in aw.list_by_state(self.conn, ("kept",))], [at3])
        self.assertEqual(aw.list_by_state(self.conn, ("removed",)), [])

    def test_list_by_state_unknown_state_raises_invalid_input(self):
        with self.assertRaises(InvalidInput):
            aw.list_by_state(self.conn, ("created", "bogus"))

    def force_state(self, state):
        self.register()
        self.conn.execute("UPDATE attempt_worktrees SET state = ?", (state,))

    def test_mark_captured_records_values_and_replaces_them_on_recapture(self):
        self.register()
        first = aw.mark_captured(self.conn, self.at, "tree1")
        self.assertEqual((first["state"], first["tree_sha"], first["diff_artifact_id"]), ("captured", "tree1", None))
        self.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, name, kind, created_at) VALUES ('ART-1', ?, 'd', 'diff', 'x')",
            (self.task,),
        )
        second = aw.mark_captured(self.conn, self.at, "tree2", "ART-1")
        self.assertEqual((second["tree_sha"], second["diff_artifact_id"]), ("tree2", "ART-1"))

    def test_mark_captured_requires_tree_sha(self):
        self.register()
        for blank in ("", "  "):
            with self.assertRaises(InvalidInput):
                aw.mark_captured(self.conn, self.at, blank)
        self.assertEqual(aw.get(self.conn, self.at)["state"], "created")

    def test_state_changes_refresh_updated_at(self):
        self.register()
        self.conn.execute("UPDATE attempt_worktrees SET updated_at = '2000-01-01T00:00:00+00:00'")
        row = aw.mark_captured(self.conn, self.at, "tree1")
        self.assertNotEqual(row["updated_at"], "2000-01-01T00:00:00+00:00")
        self.assertEqual(row["created_at"], aw.get(self.conn, self.at)["created_at"])

    def test_allowed_transitions(self):
        allowed = {
            "captured": ("created", "captured", "needs_attention"),
            "kept": ("created", "captured", "needs_attention"),
            "needs_attention": ("created", "captured"),
            "removed": ("created", "captured", "kept", "needs_attention"),
        }
        calls = {
            "captured": lambda: aw.mark_captured(self.conn, self.at, "t"),
            "kept": lambda: aw.mark_kept(self.conn, self.at, "keep it"),
            "needs_attention": lambda: aw.mark_needs_attention(self.conn, self.at, "look"),
            "removed": lambda: aw.mark_removed(self.conn, self.at),
        }
        for target, sources in allowed.items():
            for source in sources:
                with self.subTest(source=source, target=target):
                    self.force_state(source) if aw.get(self.conn, self.at) is None else self.conn.execute(
                        "UPDATE attempt_worktrees SET state = ?", (source,)
                    )
                    self.assertEqual(calls[target]()["state"], target)

    def test_forbidden_transitions_raise_and_leave_row_unchanged(self):
        forbidden = {
            "captured": ("kept", "removed"),
            "kept": ("kept", "removed"),
            "needs_attention": ("needs_attention", "kept", "removed"),
            "removed": ("removed",),
        }
        calls = {
            "captured": lambda: aw.mark_captured(self.conn, self.at, "t"),
            "kept": lambda: aw.mark_kept(self.conn, self.at),
            "needs_attention": lambda: aw.mark_needs_attention(self.conn, self.at, "look"),
            "removed": lambda: aw.mark_removed(self.conn, self.at),
        }
        self.register()
        for target, sources in forbidden.items():
            for source in sources:
                with self.subTest(source=source, target=target):
                    self.conn.execute("UPDATE attempt_worktrees SET state = ?", (source,))
                    before = aw.get(self.conn, self.at)
                    with self.assertRaises(aw.InvalidWorktreeTransition) as ctx:
                        calls[target]()
                    self.assertEqual(ctx.exception.code, "invalid_worktree_transition")
                    self.assertEqual(aw.get(self.conn, self.at), before)

    def test_removed_is_final(self):
        self.register()
        aw.mark_removed(self.conn, self.at)
        for call in (
            lambda: aw.mark_captured(self.conn, self.at, "t"),
            lambda: aw.mark_kept(self.conn, self.at),
            lambda: aw.mark_needs_attention(self.conn, self.at, "n"),
            lambda: aw.mark_removed(self.conn, self.at),
        ):
            with self.assertRaises(aw.InvalidWorktreeTransition):
                call()

    def test_invalid_worktree_transition_is_a_board_error(self):
        self.assertTrue(issubclass(aw.InvalidWorktreeTransition, BoardError))
        self.assertEqual(aw.InvalidWorktreeTransition.code, "invalid_worktree_transition")

    def test_mark_kept_stores_note_and_defaults_to_empty(self):
        self.register()
        self.assertEqual(aw.mark_kept(self.conn, self.at)["note"], "")
        self.force_state("created")
        self.assertEqual(aw.mark_kept(self.conn, self.at, "user wants it")["note"], "user wants it")

    def test_mark_needs_attention_requires_note(self):
        self.register()
        for blank in ("", "   "):
            with self.assertRaises(InvalidInput):
                aw.mark_needs_attention(self.conn, self.at, blank)
        self.assertEqual(aw.mark_needs_attention(self.conn, self.at, "dirty tree")["note"], "dirty tree")

    def test_state_changes_on_unknown_attempt_raise_not_found(self):
        for call in (
            lambda: aw.mark_captured(self.conn, "AT-404", "t"),
            lambda: aw.mark_kept(self.conn, "AT-404"),
            lambda: aw.mark_needs_attention(self.conn, "AT-404", "n"),
            lambda: aw.mark_removed(self.conn, "AT-404"),
        ):
            with self.assertRaises(NotFound):
                call()


if __name__ == "__main__":
    unittest.main()
