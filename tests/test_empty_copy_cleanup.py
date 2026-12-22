from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_isolated_dispatch import IsolatedBase

from agent_handoff import attempt_worktrees as store
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.worktree_manager import WorktreeManager


class EmptyCopyCleanupTest(IsolatedBase):
    def setUp(self):
        super().setUp()
        self.task = self.board.create_task(self.repo, "investigate issue")["task_id"]
        self.step = self.board.add_step(self.task, "research", "researcher")["step_id"]
        self.follow_up = self.board.add_step(self.task, "implement", "implementer")["step_id"]
        self.logs = []
        self.dispatcher.log = self.logs.append

    def _finish_attempt(self, attempt_id: str, *, host_state: str = "succeeded", activity: str = "idle",
                        with_artifact: bool = True) -> str:
        dispatch_id = list(self.orca.dispatches)[-1]
        if with_artifact:
            note = self.tmp / f"{attempt_id}-findings.md"
            note.write_text("findings\n", encoding="utf-8")
            self.board.add_artifact(
                self.task, note, "research_note", name="findings.md",
                created_by="researcher", attempt_id=attempt_id,
            )
        self.orca.set_state(dispatch_id, host_state)
        self.orca.set_activity(dispatch_id, activity)
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "cli"})
        return dispatch_id

    def test_succeeded_researcher_with_empty_copy_is_removed_on_unfinished_card(self):
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        row = store.get(self.board.store.conn, attempt_id)
        self._finish_attempt(attempt_id)
        self.dispatcher.manage_sessions()

        removed = self.dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt_id])
        self.assertFalse(Path(row["path"]).exists())
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(store.get(self.board.store.conn, attempt_id)["state"], "removed")

    def test_succeeded_researcher_with_non_empty_diff_is_still_held_on_unfinished_card(self):
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        row = store.get(self.board.store.conn, attempt_id)
        (Path(row["path"]) / "notes.txt").write_text("draft\n", encoding="utf-8")
        self._finish_attempt(attempt_id)
        self.dispatcher.manage_sessions()

        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        captured = store.get(self.board.store.conn, attempt_id)
        self.assertEqual(captured["state"], "captured")
        self.assertIsNotNone(captured["diff_artifact_id"])
        self.assertTrue(Path(row["path"]).is_dir())
        view = self.board.get_attempt(attempt_id)
        self.assertEqual(self.dispatcher._worktree_hold(view), "unfinished card")

    def test_empty_copy_with_user_keep_open_is_held(self):
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        self.board.request_keep_open(attempt_id)
        self._finish_attempt(attempt_id)
        self.dispatcher.manage_sessions()

        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        captured = store.get(self.board.store.conn, attempt_id)
        self.assertEqual(captured["state"], "captured")
        self.assertIsNone(captured["diff_artifact_id"])
        self.assertTrue(Path(captured["path"]).is_dir())
        view = self.board.get_attempt(attempt_id)
        self.assertEqual(self.manager._sweep_hold(captured, view, untouched=False), "user keep-open")

    def test_empty_copy_edited_after_capture_is_not_removed(self):
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        self._finish_attempt(attempt_id)
        self.dispatcher.manage_sessions()
        captured = self.manager.capture(attempt_id)
        self.assertIsNone(captured["diff_artifact_id"])

        (Path(captured["path"]) / "late.txt").write_text("after capture\n", encoding="utf-8")
        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        updated = store.get(self.board.store.conn, attempt_id)
        self.assertEqual(updated["state"], "captured")
        self.assertIsNotNone(updated["diff_artifact_id"])
        self.assertTrue(Path(updated["path"]).is_dir())
        patch = Path(self.board.open_artifact(updated["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"late.txt", patch)

    def test_empty_copy_is_held_while_host_worker_not_confirmed_quiet(self):
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        dispatch_id = self._finish_attempt(attempt_id, host_state="ready", activity="working", with_artifact=False)

        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        captured = store.get(self.board.store.conn, attempt_id)
        self.assertEqual(captured["state"], "captured")
        self.assertIsNone(captured["diff_artifact_id"])
        self.assertTrue(Path(captured["path"]).is_dir())
        view = self.board.get_attempt(attempt_id)
        self.assertEqual(self.dispatcher._worktree_hold(view), "host worker not confirmed quiet")

        self.orca.set_activity(dispatch_id, "idle")
        removed = self.dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt_id])
        self.assertEqual(self.orca.worktrees, [])

    def test_sweep_hold_releases_empty_copy_even_when_step_not_done_but_holds_left_out_files(self):
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        self.board.store.conn.execute(
            "UPDATE steps SET acceptance_json = ? WHERE step_id = ?",
            ('[{"text": "tests pass", "check": "machine", "run": ["true"]}]', self.step),
        )
        self._finish_attempt(attempt_id)
        captured = self.manager.capture(attempt_id)
        view = self.board.get_attempt(attempt_id)
        self.assertIsNone(self.manager._sweep_hold(captured, view, untouched=False))

        # A copy with only oversized left-out files has diff_artifact_id=None but is NOT empty.
        step2 = self.board.add_step(self.task, "research 2", "researcher")["step_id"]
        intent2 = self.board.submit_intent(task_id=self.task, step_id=step2, target=self.target)
        self.dispatcher.run_once()
        attempt2_id = self.board.get_intent(intent2["intent_key"])["attempts"][-1]["attempt_id"]
        small = WorktreeManager(
            self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns",
            max_patch_bytes=200, max_file_bytes=100,
        )
        row2 = store.get(self.board.store.conn, attempt2_id)
        (Path(row2["path"]) / "huge.bin").write_bytes(b"x" * 300)
        self._finish_attempt(attempt2_id)
        captured2 = small.capture(attempt2_id)
        self.assertIsNone(captured2["diff_artifact_id"])
        self.assertEqual(small.sweep(), [])
        self.assertEqual(
            small._sweep_hold(captured2, self.board.get_attempt(attempt2_id), untouched=False),
            "files too large to save",
        )
