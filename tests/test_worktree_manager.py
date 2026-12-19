import subprocess
from pathlib import Path
from unittest.mock import patch

from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo
import test_dispatch_recovery as base

from agent_handoff import attempt_worktrees as store
from agent_handoff import intents
from agent_handoff.errors import NotFound, TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.worktree_git import snapshot_tree
from agent_handoff.worktree_manager import (
    DEFAULT_MAX_FILE_BYTES, WorktreeChanged, WorktreeManager, WorktreeNotRemovable, parse_isolated, worktree_name,
)
from agent_handoff.worktree_manager import Isolation


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class ParseTest(TempDirTestCase):
    def test_only_the_isolated_form_is_recognised(self):
        self.assertEqual(parse_isolated("codex-main@isolated:/work/repo"), Isolation("codex-main", "/work/repo", "head"))
        self.assertEqual(parse_isolated("codex-main@isolated-wt:/work/repo"),
                         Isolation("codex-main", "/work/repo", "working_tree"))
        for plain in ("codex-main", "codex-main@path:/x", "codex-main@isolated:", "codex-main@isolated-wt:", "isolated:/x"):
            self.assertIsNone(parse_isolated(plain))

    def test_names_are_stable_and_safe(self):
        self.assertEqual(worktree_name("3a01d6f2", "AT-12"), "ah-3a01d6f2-at-12")
        self.assertEqual(worktree_name("x", "AT-1"), worktree_name("x", "AT-1"))
        self.assertRegex(worktree_name("../x y", "AT-1; rm"), r"^ah-[a-z0-9-]+$")


class ManagerBase(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        self.manager = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1")

    def new_attempt(self, step=None, decision_revision=None) -> str:
        """An attempt that exists and can be finished by hand (the fake transport accepts it)."""
        intent = self.board.submit_intent(
            task_id=self.task, step_id=step or self.step, target=base.TARGET, decision_revision=decision_revision,
        )
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]

    def finish(self, attempt_id: str, outcome: str = "succeeded") -> None:
        self.board.complete_attempt(attempt_id, outcome, {"via": "test"})

    def row(self, attempt_id):
        return store.get(self.board.store.conn, attempt_id)

    def edit(self, attempt_id, name="out.txt", text="hello\n"):
        (Path(self.row(attempt_id)["path"]) / name).write_text(text, encoding="utf-8")


class PrepareTest(ManagerBase):
    def test_creates_one_worktree_from_the_repo_head_and_records_it(self):
        attempt = self.new_attempt()
        row = self.manager.prepare(attempt, str(self.repo))
        self.assertEqual(row["state"], "created")
        self.assertEqual(row["base_commit"], git(self.repo, "rev-parse", "HEAD"))
        self.assertTrue(Path(row["path"]).is_dir())
        self.assertEqual(git(row["path"], "rev-parse", "HEAD"), row["base_commit"])
        self.assertEqual(len(self.orca.worktrees), 1)

    def test_preparing_again_creates_nothing_new_even_from_a_fresh_manager(self):
        attempt = self.new_attempt()
        first = self.manager.prepare(attempt, str(self.repo))
        again = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1").prepare(attempt, str(self.repo))
        self.assertEqual(first, again)
        self.assertEqual(len(self.orca.worktrees), 1)

    def test_a_crash_between_create_and_record_is_recovered_by_name_not_by_creating_a_second(self):
        attempt = self.new_attempt()
        self.manager.prepare(attempt, str(self.repo))
        self.board.store.conn.execute("DELETE FROM attempt_worktrees")  # the record was lost, the worktree stayed
        row = self.manager.prepare(attempt, str(self.repo))
        self.assertEqual(len(self.orca.worktrees), 1)  # the host would have made "<name>-2" otherwise
        self.assertEqual(Path(row["path"]).name, worktree_name("ns1", attempt))

    def test_a_lost_create_reply_is_resolved_by_looking_the_worktree_up(self):
        self.orca.lose_worktree_create_reply = True
        attempt = self.new_attempt()
        row = self.manager.prepare(attempt, str(self.repo))
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertEqual(row["state"], "created")

    def test_a_missing_repository_is_a_clear_error(self):
        attempt = self.new_attempt()
        with self.assertRaises(TransportError) as raised:
            self.manager.prepare(attempt, str(self.tmp / "nope"))
        self.assertEqual(raised.exception.code, "worktree_repo_missing")
        self.assertEqual(self.orca.worktrees, [])


class CaptureAndRemoveTest(ManagerBase):
    def setUp(self):
        super().setUp()
        self.attempt = self.new_attempt()
        self.manager.prepare(self.attempt, str(self.repo))

    def test_capture_stores_the_board_made_diff_and_the_tree(self):
        self.edit(self.attempt, "out.txt", "hello\n")
        row = self.manager.capture(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertTrue(row["tree_sha"])
        opened = self.board.open_artifact(row["diff_artifact_id"])
        patch = Path(opened["path"]).read_bytes()
        self.assertIn(b"out.txt", patch)
        self.assertIn(b"+hello", patch)
        self.assertEqual(self.board.store.conn.execute(
            "SELECT kind, name FROM artifacts WHERE artifact_id = ?", (row["diff_artifact_id"],)).fetchone()[:], ("diff", f"{self.attempt}.diff"))

    def test_the_patch_applies_to_a_clean_checkout_of_the_base(self):
        self.edit(self.attempt, "out.txt", "hello\n")
        (Path(self.row(self.attempt)["path"]) / "README.md").write_text("changed\n", encoding="utf-8")
        row = self.manager.capture(self.attempt)
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        clone = self.tmp / "clone"
        git(self.tmp, "clone", "-q", str(self.repo), str(clone))
        subprocess.run(["git", "-C", str(clone), "apply", "-"], input=patch, check=True, capture_output=True)
        self.assertEqual((clone / "out.txt").read_text(), "hello\n")
        self.assertEqual((clone / "README.md").read_text(), "changed\n")

    def test_capturing_the_same_state_twice_adds_nothing(self):
        self.edit(self.attempt)
        first = self.manager.capture(self.attempt)
        count = self.board.store.conn.execute("SELECT COUNT(*) FROM artifact_versions").fetchone()[0]
        second = self.manager.capture(self.attempt)
        self.assertEqual(first, second)
        self.assertEqual(self.board.store.conn.execute("SELECT COUNT(*) FROM artifact_versions").fetchone()[0], count)

    def test_an_untouched_worktree_is_captured_without_an_artifact(self):
        row = self.manager.capture(self.attempt)
        self.assertEqual((row["state"], row["diff_artifact_id"]), ("captured", None))

    def test_a_patch_over_the_limit_needs_attention_and_nothing_is_removed(self):
        small = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1", max_patch_bytes=50)
        self.edit(self.attempt, "big.txt", "x" * 500)
        self.finish(self.attempt)
        row = small.capture(self.attempt)
        self.assertEqual(row["state"], "needs_attention")
        self.assertIn("larger", row["note"])
        with self.assertRaises(WorktreeNotRemovable):
            small.remove(self.attempt)
        self.assertTrue(Path(row["path"]).is_dir())

    def lost_copy(self, *, commit: bool):
        """A copy whose changes were never saved and whose folder something outside the board deleted."""
        small = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1", max_patch_bytes=50)
        self.edit(self.attempt, "big.txt", "x" * 500)
        self.finish(self.attempt)
        row = small.capture(self.attempt)
        if commit:
            git(Path(row["path"]), "add", "big.txt")
            git(Path(row["path"]), "commit", "-q", "-m", "work")
        self.assertFalse(intents.attempt_view(self.board.store.conn, self.attempt)["worktree"]["can_remove"])
        git(self.repo, "worktree", "remove", "--force", row["path"])
        return small, row

    def branches(self):
        return subprocess.run(["git", "-C", str(self.repo), "for-each-ref", "--format=%(refname)", "refs/heads"],
                              check=True, capture_output=True, text=True).stdout.split()

    def test_the_record_of_a_lost_copy_can_be_removed_by_hand_but_not_by_the_sweep(self):
        small, row = self.lost_copy(commit=False)
        self.assertEqual(small.sweep(), [])
        self.assertEqual(self.row(self.attempt)["state"], "needs_attention")
        self.assertTrue(intents.attempt_view(self.board.store.conn, self.attempt)["worktree"]["can_remove"])
        self.assertEqual(small.remove(self.attempt)["state"], "removed")
        self.assertNotIn(row["branch"], self.branches())

    def test_removing_the_record_of_a_lost_copy_keeps_a_branch_with_unsaved_commits(self):
        small, row = self.lost_copy(commit=True)
        self.assertEqual(small.remove(self.attempt, force=True)["state"], "removed")
        self.assertIn(row["branch"], self.branches())

    def test_a_kept_lost_copy_also_keeps_its_branch_with_unsaved_commits(self):
        small, row = self.lost_copy(commit=True)
        small.keep(self.attempt)
        self.assertEqual(small.remove(self.attempt, force=True)["state"], "removed")
        self.assertIn(row["branch"], self.branches())

    def test_a_lost_copy_is_not_written_off_while_its_repository_is_missing_too(self):
        small, _ = self.lost_copy(commit=False)
        self.repo.rename(self.tmp / "elsewhere")
        with self.assertRaises(WorktreeNotRemovable):
            small.remove(self.attempt, force=True)
        self.assertEqual(self.row(self.attempt)["state"], "needs_attention")

    def test_capture_with_one_big_file_leaves_it_out_and_refuses_auto_or_plain_remove(self):
        self.assertEqual(DEFAULT_MAX_FILE_BYTES, 1_000_000)
        manager = WorktreeManager(
            self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1",
            max_patch_bytes=200, max_file_bytes=100,
        )
        self.edit(self.attempt, "code.py", "print('ok')\n")
        (Path(self.row(self.attempt)["path"]) / "out.json").write_bytes(b"x" * 500)
        self.finish(self.attempt)

        row = manager.capture(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertEqual(row["tree_sha"], snapshot_tree(row["path"]))
        self.assertTrue(row["note"].startswith("left out of the diff (kept in the working copy): "))
        self.assertIn("out.json", row["note"])
        self.assertIn("MB)", row["note"])
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"code.py", patch)
        self.assertNotIn(b"out.json", patch)

        # Sweep never removes a working copy with files left out of the diff.
        self.assertEqual(manager.sweep(), [])
        self.assertTrue(Path(row["path"]).is_dir())

        # Plain remove refuses with the note; forced remove works.
        with self.assertRaises(WorktreeNotRemovable) as raised:
            manager.remove(self.attempt)
        self.assertEqual(raised.exception.message, row["note"])
        self.assertTrue(Path(row["path"]).is_dir())

        removed = manager.remove(self.attempt, force=True)
        self.assertEqual(removed["state"], "removed")
        self.assertFalse(Path(row["path"]).exists())

    def test_remove_of_a_not_yet_saved_copy_with_a_big_file_is_refused_unless_forced(self):
        manager = WorktreeManager(
            self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1",
            max_patch_bytes=200, max_file_bytes=100,
        )
        (Path(self.row(self.attempt)["path"]) / "out.json").write_bytes(b"x" * 500)
        self.finish(self.attempt)
        self.assertEqual(self.row(self.attempt)["state"], "created")
        with self.assertRaises(WorktreeNotRemovable):
            manager.remove(self.attempt)
        self.assertTrue(Path(self.row(self.attempt)["path"]).is_dir())
        self.assertEqual(manager.remove(self.attempt, force=True)["state"], "removed")

    def test_capture_with_many_big_files_truncates_note_and_handles_only_big_file(self):
        manager = WorktreeManager(
            self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1",
            max_patch_bytes=200, max_file_bytes=100,
        )
        worktree_path = Path(self.row(self.attempt)["path"])
        for idx in range(7):
            (worktree_path / f"big_{idx}.bin").write_bytes(b"b" * 300)
        self.finish(self.attempt)

        row = manager.capture(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertIsNone(row["diff_artifact_id"])
        self.assertTrue(row["note"].startswith("left out of the diff (kept in the working copy): "))
        self.assertIn("and 2 more", row["note"])
        self.assertEqual(row["note"].count("MB)"), 5)
        self.assertEqual(manager.sweep(), [])
        with self.assertRaises(WorktreeNotRemovable):
            manager.remove(self.attempt)
        self.assertEqual(manager.remove(self.attempt, force=True)["state"], "removed")

    def test_removal_needs_a_finished_attempt(self):
        self.manager.capture(self.attempt)
        with self.assertRaises(WorktreeNotRemovable):
            self.manager.remove(self.attempt)

    def test_removal_deletes_the_worktree_and_its_branch_and_is_repeatable(self):
        self.edit(self.attempt)
        self.manager.capture(self.attempt)
        self.finish(self.attempt)
        path = self.row(self.attempt)["path"]
        removed = self.manager.remove(self.attempt)
        self.assertEqual(removed["state"], "removed")
        self.assertFalse(Path(path).exists())
        self.assertEqual(self.orca.worktrees, [])
        self.assertNotIn("fake/", git(self.repo, "branch", "--list"))
        self.assertEqual(self.manager.remove(self.attempt)["state"], "removed")

    def test_work_done_after_the_save_is_saved_again_and_blocks_this_removal(self):
        self.edit(self.attempt, "a.txt", "one\n")
        self.manager.capture(self.attempt)
        self.finish(self.attempt)
        self.edit(self.attempt, "b.txt", "later\n")  # someone kept working in it
        with self.assertRaises(WorktreeChanged):
            self.manager.remove(self.attempt)
        row = self.row(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertTrue(Path(row["path"]).is_dir())
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"b.txt", patch)
        self.assertEqual(self.manager.remove(self.attempt)["state"], "removed")  # now what is on disk is what is saved

    def test_removing_something_the_host_already_removed_still_succeeds(self):
        self.manager.capture(self.attempt)
        self.finish(self.attempt)
        record = self.orca.worktrees[0]
        subprocess.run(["git", "-C", str(self.repo), "worktree", "remove", "--force", record["path"]], check=True, capture_output=True)
        self.orca.worktrees.clear()
        self.assertEqual(self.manager.remove(self.attempt)["state"], "removed")

    def test_an_attempt_without_a_worktree_is_not_found(self):
        other = self.new_attempt(step=self.board.add_step(self.task, "other", "implementer")["step_id"])
        self.assertNotEqual(other, self.attempt)
        for call in (self.manager.capture, self.manager.remove):
            with self.assertRaises(NotFound):
                call(other)


class SweepTest(ManagerBase):
    def setUp(self):
        super().setUp()
        self.attempt = self.new_attempt()
        self.manager.prepare(self.attempt, str(self.repo))
        self.edit(self.attempt)

    def test_a_running_attempt_is_left_alone(self):
        self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(self.row(self.attempt)["state"], "created")

    def test_a_succeeded_attempt_is_saved_then_removed_once_its_step_is_done(self):
        self.board.add_step(self.task, "second step", "implementer")  # the card stays open; this step does not
        self.assertEqual(self.manager.sweep(), [])  # still running: nothing happens
        self.finish(self.attempt)
        removed = self.manager.sweep()
        self.assertEqual([r["attempt_id"] for r in removed], [self.attempt])
        self.assertEqual(self.orca.worktrees, [])
        self.assertIsNotNone(removed[0]["diff_artifact_id"])  # what the agent wrote stays on the card

    def test_a_copy_whose_step_is_not_done_yet_is_saved_and_kept(self):
        self.finish(self.attempt)
        self.board.store.conn.execute(
            "UPDATE steps SET acceptance_json = ? WHERE step_id = ?",
            ('[{"text": "tests pass", "check": "machine", "run": ["true"]}]', self.step))
        self.assertEqual(self.manager.sweep(), [])  # the check has not run: the step is not done
        self.assertEqual(self.row(self.attempt)["state"], "captured")
        self.assertTrue(Path(self.row(self.attempt)["path"]).is_dir())

    def test_a_failed_attempt_with_changes_keeps_its_worktree_as_evidence(self):
        self.finish(self.attempt, "failed")
        self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(self.manager.sweep(), [])
        row = self.row(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertTrue(Path(row["path"]).is_dir())
        self.assertEqual(self.manager.remove(self.attempt)["state"], "removed")  # the user's decision

    def test_a_failed_attempt_with_changes_is_removed_once_its_step_is_done(self):
        self.board.add_step(self.task, "second step", "implementer")  # keeps the card open after step 1
        self.finish(self.attempt, "failed")
        self.assertEqual(self.manager.sweep(), [])
        row = self.row(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertIsNotNone(row["diff_artifact_id"])
        self.assertTrue(Path(row["path"]).is_dir())

        rev = self.board.record_decision(self.task, "retry")["revision"]
        retry = self.new_attempt(step=self.step, decision_revision=rev)
        self.manager.prepare(retry, str(self.repo))
        self.edit(retry, "fixed.txt", "ok\n")
        self.finish(retry, "succeeded")
        removed = self.manager.sweep()
        self.assertEqual({r["attempt_id"] for r in removed}, {self.attempt, retry})
        self.assertEqual(self.orca.worktrees, [])

    def test_a_cancelled_attempt_with_changes_is_removed_once_its_step_is_done(self):
        self.board.add_step(self.task, "second step", "implementer")
        self.board.transition_attempt(self.attempt, "cancelled", {"via": "test"})
        self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(self.row(self.attempt)["state"], "captured")

        rev = self.board.record_decision(self.task, "retry")["revision"]
        retry = self.new_attempt(step=self.step, decision_revision=rev)
        self.manager.prepare(retry, str(self.repo))
        self.finish(retry, "succeeded")
        removed = self.manager.sweep()
        self.assertEqual({r["attempt_id"] for r in removed}, {self.attempt, retry})

    def test_a_failed_attempt_without_agent_report_is_kept_for_forensics_until_card_is_done(self):
        second_step = self.board.add_step(self.task, "second step", "implementer")["step_id"]
        (Path(self.row(self.attempt)["path"]) / "out.txt").unlink()
        self.board.complete_attempt(self.attempt, "failed", {"via": "orca_worker_status", "host_state": "failed"})
        self.assertEqual(self.manager.sweep(), [])

        rev = self.board.record_decision(self.task, "retry")["revision"]
        retry = self.new_attempt(step=self.step, decision_revision=rev)
        self.manager.prepare(retry, str(self.repo))
        self.finish(retry, "succeeded")
        # Step 1 is done, but the card is not done yet: untouched host-failure forensics stays.
        removed_mid = self.manager.sweep()
        self.assertEqual([r["attempt_id"] for r in removed_mid], [retry])
        self.assertEqual(self.row(self.attempt)["state"], "captured")

        second_attempt = self.new_attempt(step=second_step)
        self.manager.prepare(second_attempt, str(self.repo))
        self.finish(second_attempt, "succeeded")
        removed_end = self.manager.sweep()
        self.assertEqual({r["attempt_id"] for r in removed_end}, {self.attempt, second_attempt})

    def test_a_failed_attempt_that_changed_nothing_is_cleaned_up(self):
        (Path(self.row(self.attempt)["path"]) / "out.txt").unlink()
        self.finish(self.attempt, "failed")
        self.assertEqual([r["attempt_id"] for r in self.manager.sweep()], [self.attempt])
        self.assertEqual(self.orca.worktrees, [])

    def test_an_untouched_failed_attempt_retries_removal_after_a_host_error(self):
        (Path(self.row(self.attempt)["path"]) / "out.txt").unlink()
        self.finish(self.attempt, "failed")
        with patch.object(self.manager._host, "remove", side_effect=TransportError("busy", code="busy")):
            self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(self.row(self.attempt)["state"], "captured")
        self.assertEqual([row["attempt_id"] for row in self.manager.sweep()], [self.attempt])

    def test_an_untouched_failed_copy_is_removed_after_the_step_is_sent_again(self):
        (Path(self.row(self.attempt)["path"]) / "out.txt").unlink()
        self.finish(self.attempt, "failed")
        self.board.resend(self.board.get_attempt(self.attempt)["intent_key"])
        self.assertEqual([row["attempt_id"] for row in self.manager.sweep()], [self.attempt])

    def test_the_users_own_remove_works_while_a_check_is_pending(self):
        self.finish(self.attempt)
        self.manager.capture(self.attempt)
        view = intents.attempt_view(self.board.store.conn, self.attempt)
        with patch("agent_handoff.worktree_manager.intents.attempt_view",
                   return_value={**view, "checks": [{"status": "pending"}]}):
            with self.assertRaises(WorktreeNotRemovable):
                self.manager.remove(self.attempt)
            self.assertEqual(self.manager.remove(self.attempt, force=True)["state"], "removed")

    def test_a_host_failed_attempt_without_agent_report_keeps_its_untouched_worktree(self):
        (Path(self.row(self.attempt)["path"]) / "out.txt").unlink()
        self.board.complete_attempt(self.attempt, "failed", {"via": "orca_worker_status", "host_state": "failed"})
        self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(self.manager.sweep(), [])
        row = self.row(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertIsNone(row["diff_artifact_id"])
        self.assertTrue(Path(row["path"]).is_dir())
        self.assertTrue(self.board.get_attempt(self.attempt)["worktree"]["can_remove"])
        self.assertEqual(self.manager.remove(self.attempt)["state"], "removed")
        self.assertEqual(self.orca.worktrees, [])

    def test_agent_reported_and_pre_delivery_failures_with_no_changes_are_still_cleaned_up(self):
        cases = [
            {"via": "cli"},
            {"via": "http"},
            {"code": "target_not_ready", "reason": "not ready", "delivered": "no"},
        ]
        # Clean the setUp attempt first so we test each case cleanly.
        (Path(self.row(self.attempt)["path"]) / "out.txt").unlink()
        self.finish(self.attempt, "failed")
        self.manager.sweep()
        for index, evidence in enumerate(cases, start=2):
            with self.subTest(evidence=evidence):
                step = self.board.add_step(self.task, f"step {index}", "implementer")["step_id"]
                attempt = self.new_attempt(step=step)
                self.manager.prepare(attempt, str(self.repo))
                self.board.complete_attempt(attempt, "failed", evidence)
                self.assertEqual([r["attempt_id"] for r in self.manager.sweep()], [attempt])
                self.assertEqual(self.orca.worktrees, [])

    def test_a_worktree_changed_after_the_save_is_never_swept_away(self):
        self.finish(self.attempt)
        self.manager.capture(self.attempt)
        self.edit(self.attempt, "late.txt", "late\n")
        self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(len(self.orca.worktrees), 1)
        patch = Path(self.board.open_artifact(self.row(self.attempt)["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"late.txt", patch)


class WorkingTreeBaseTest(ManagerBase):
    """`isolated-wt:` starts the worktree from the repo's uncommitted working state, so the agent sees the user's
    unfinished work, while the diff it produces still contains only the agent's own changes."""

    def setUp(self):
        super().setUp()
        (self.repo / ".gitignore").write_text("secret.env\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "ignore")
        (self.repo / "README.md").write_text("fixture\nuncommitted edit\n", encoding="utf-8")
        (self.repo / "draft.txt").write_text("not tracked yet\n", encoding="utf-8")
        (self.repo / "secret.env").write_text("TOKEN=x\n", encoding="utf-8")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.before = (git(self.repo, "status", "--porcelain=v2"), git(self.repo, "branch", "--list"),
                       git(self.repo, "stash", "list"))

    def prepare(self, mode="working_tree"):
        attempt = self.new_attempt()
        return attempt, self.manager.prepare(attempt, str(self.repo), mode)

    def test_the_worktree_contains_the_uncommitted_and_untracked_files_but_not_ignored_ones(self):
        _, row = self.prepare()
        path = Path(row["path"])
        self.assertEqual((path / "README.md").read_text(), "fixture\nuncommitted edit\n")
        self.assertEqual((path / "draft.txt").read_text(), "not tracked yet\n")
        self.assertFalse((path / "secret.env").exists())
        self.assertEqual(row["base_mode"], "working_tree")

    def test_the_base_is_a_snapshot_commit_on_top_of_head_and_the_repo_is_left_untouched(self):
        _, row = self.prepare()
        self.assertNotEqual(row["base_commit"], self.head)
        self.assertEqual(git(self.repo, "rev-parse", row["base_commit"] + "^"), self.head)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        after = (git(self.repo, "status", "--porcelain=v2"), git(self.repo, "branch", "--list").replace("fake/", ""),
                 git(self.repo, "stash", "list"))
        self.assertEqual(after[0], self.before[0])  # same dirty state: nothing staged, nothing committed
        self.assertEqual(after[2], self.before[2])

    def test_the_plain_form_still_starts_from_the_committed_head(self):
        _, row = self.prepare("head")
        self.assertEqual(row["base_commit"], self.head)
        self.assertEqual(row["base_mode"], "head")
        self.assertFalse((Path(row["path"]) / "draft.txt").exists())

    def test_the_diff_holds_only_the_agents_changes_and_applies_on_top_of_the_users_uncommitted_work(self):
        attempt, row = self.prepare()
        (Path(row["path"]) / "agent.py").write_text("print('agent')\n", encoding="utf-8")
        (Path(row["path"]) / "draft.txt").write_text("not tracked yet\nagent line\n", encoding="utf-8")
        saved = self.manager.capture(attempt)
        patch = Path(self.board.open_artifact(saved["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"agent.py", patch)
        self.assertIn(b"+agent line", patch)
        self.assertNotIn(b"uncommitted edit", patch)  # the user's own edit is not credited to the agent
        subprocess.run(["git", "-C", str(self.repo), "apply", "-"], input=patch, check=True, capture_output=True)
        self.assertEqual((self.repo / "draft.txt").read_text(), "not tracked yet\nagent line\n")
        self.assertEqual((self.repo / "README.md").read_text(), "fixture\nuncommitted edit\n")

    def test_a_clean_repository_needs_no_snapshot_commit(self):
        git(self.repo, "checkout", "-q", "--", "README.md")
        (self.repo / "draft.txt").unlink()
        _, row = self.prepare()
        self.assertEqual(row["base_commit"], self.head)
        self.assertEqual(row["base_mode"], "working_tree")

    def test_a_huge_working_state_is_refused_before_anything_is_created(self):
        small = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1", max_snapshot_bytes=100)
        (self.repo / "big.bin").write_text("x" * 5000, encoding="utf-8")
        attempt = self.new_attempt()
        with self.assertRaises(TransportError) as raised:
            small.prepare(attempt, str(self.repo), "working_tree")
        self.assertEqual(raised.exception.code, "worktree_snapshot_too_large")
        self.assertEqual(self.orca.worktrees, [])
        self.assertIsNone(self.row(attempt))

    def test_preparing_again_reuses_the_same_worktree_and_snapshot(self):
        attempt, first = self.prepare()
        (self.repo / "draft.txt").write_text("changed after the first prepare\n", encoding="utf-8")
        again = self.manager.prepare(attempt, str(self.repo), "working_tree")
        self.assertEqual(first, again)
        self.assertEqual(len(self.orca.worktrees), 1)

    def test_a_crash_after_creating_the_worktree_recovers_with_the_same_base_mode(self):
        attempt, first = self.prepare()
        self.board.store.conn.execute("DELETE FROM attempt_worktrees")
        (self.repo / "late.md").touch()
        again = self.manager.prepare(attempt, str(self.repo), "working_tree")
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertEqual((again["base_mode"], again["base_commit"]), ("working_tree", first["base_commit"]))
        self.assertEqual(self.board.get_attempt(attempt)["worktree"]["untracked"],
                         {"paths": ["draft.txt"], "count": 1})

    def test_removal_leaves_no_branch_behind_even_though_the_snapshot_commit_is_unmerged(self):
        attempt, row = self.prepare()
        self.manager.capture(attempt)
        self.finish(attempt)
        self.assertIn(Path(row["path"]).name, git(self.repo, "branch", "--list"))
        self.manager.remove(attempt)
        self.assertNotIn(Path(row["path"]).name, git(self.repo, "branch", "--list"))

    def test_only_a_branch_the_board_created_is_ever_deleted(self):
        attempt, row = self.prepare()
        self.manager.capture(attempt)
        self.finish(attempt)
        git(self.repo, "branch", "precious")
        self.board.store.conn.execute("UPDATE attempt_worktrees SET branch = 'refs/heads/precious'")
        self.manager.remove(attempt)
        self.assertIn("precious", git(self.repo, "branch", "--list"))

    def test_the_card_shows_which_base_the_working_copy_started_from(self):
        attempt, _ = self.prepare()
        self.assertEqual(self.board.get_attempt(attempt)["worktree"]["base"], "working_tree")


class SweepReadinessTest(ManagerBase):
    """Removal can be held back by the caller (for example while the host still shows the worker busy)."""

    def setUp(self):
        super().setUp()
        self.attempt = self.new_attempt()
        self.manager.prepare(self.attempt, str(self.repo))
        self.edit(self.attempt)
        self.finish(self.attempt)

    def test_a_held_back_removal_still_saves_the_changes(self):
        self.assertEqual(self.manager.sweep(hold=lambda view: "busy"), [])
        row = self.row(self.attempt)
        self.assertEqual(row["state"], "captured")
        self.assertTrue(Path(row["path"]).is_dir())

    def test_when_the_caller_says_ready_the_worktree_goes(self):
        self.manager.sweep(hold=lambda view: "busy")
        removed = self.manager.sweep(hold=lambda view: None)
        self.assertEqual([r["attempt_id"] for r in removed], [self.attempt])
