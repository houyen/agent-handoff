import subprocess
from pathlib import Path
from unittest.mock import patch

from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo

from agent_handoff import attempt_worktrees as store
from agent_handoff import cli as handoff_cli
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.transport import Presence, Receipt, ReconcileResult, TargetInfo, TargetKind, Tri
from agent_handoff.worktree_git import (
    head_commit, worktree_add, worktree_list, worktree_prune, worktree_remove,
)
from agent_handoff.worktree_manager import (
    GitWorktreeHost, OrcaWorktreeHost, WorktreeChanged, WorktreeHost, WorktreeManager, worktree_name,
)


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class StubSubprocessTransport:
    """Minimal transport for a headless `subprocess`-adapter attempt with no Orca involved."""

    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def describe(self, session_ref: str) -> TargetInfo:
        return TargetInfo(
            session_ref=session_ref,
            kind=TargetKind.CODEX_AGENT,
            live=True,
            attributes={},
        )

    def send(self, session_ref: str, prompt: str, request_id: str) -> Receipt:
        self.sent.append((session_ref, prompt, request_id))
        return Receipt(
            request_id=request_id,
            accepted=Tri.YES,
            submitted=Tri.YES,
            started=Tri.YES,
            detail="stub subprocess started",
            ref={"pid": 12345},
        )

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        return ReconcileResult(Presence.UNKNOWN)


class WorktreeGitHelpersTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_git_repo(self.tmp, "book")

    def test_add_list_remove_and_prune_detached_worktree(self):
        base = head_commit(self.repo)
        copy = (self.tmp / "worktrees" / "ah-ns1-at-1").resolve()
        copy.parent.mkdir(parents=True, exist_ok=True)

        worktree_add(self.repo, copy, base)
        self.assertTrue(copy.is_dir())
        self.assertEqual(head_commit(copy), base)
        self.assertEqual(git(self.repo, "branch", "--list").splitlines(), ["* main"])

        entries = worktree_list(self.repo)
        paths = [Path(entry["path"]).resolve() for entry in entries]
        self.assertEqual(paths, [self.repo.resolve(), copy])
        linked = entries[1]
        self.assertTrue(linked["detached"])
        self.assertIsNone(linked["branch"])
        self.assertEqual(linked["head"], base)

        (copy / "dirty.txt").write_text("untracked\n", encoding="utf-8")
        worktree_remove(self.repo, copy)
        self.assertFalse(copy.exists())
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_prune_clears_a_manually_deleted_worktree(self):
        base = head_commit(self.repo)
        copy = (self.tmp / "worktrees" / "ah-ns1-at-2").resolve()
        copy.parent.mkdir(parents=True, exist_ok=True)

        worktree_add(self.repo, copy, base)
        subprocess.run(["rm", "-rf", str(copy)], check=True)
        worktree_prune(self.repo)
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])


class GitWorktreeHostTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_git_repo(self.tmp, "book")
        self.host = GitWorktreeHost(self.home / "worktrees")

    def test_both_hosts_satisfy_the_worktree_host_protocol(self):
        self.assertIsInstance(self.host, WorktreeHost)
        self.assertIsInstance(OrcaWorktreeHost(OrcaCli(binary="/nonexistent/orca")), WorktreeHost)

    def test_create_find_and_remove_without_creating_branches(self):
        base = head_commit(self.repo)
        name = worktree_name("ns1", "AT-1")
        self.assertIsNone(self.host.find(name))

        created = self.host.create(name, str(self.repo), base)
        expected_path = (self.home / "worktrees" / name).resolve()
        self.assertEqual(created["displayName"], name)
        self.assertEqual(Path(created["path"]).resolve(), expected_path)
        self.assertIsNone(created["branch"])
        self.assertEqual(created["head"], base)
        self.assertTrue(self.host.owns(created["path"]))
        self.assertFalse(self.host.owns(self.repo))

        found = self.host.find(name)
        self.assertEqual(found, created)
        self.assertEqual(git(self.repo, "branch", "--list").splitlines(), ["* main"])

        self.host.remove(created["path"])
        self.assertFalse(expected_path.exists())
        self.assertIsNone(self.host.find(name))
        self.assertEqual(len(worktree_list(self.repo)), 1)
        # Removing an already-removed path is harmless.
        self.host.remove(created["path"])

    def test_remove_refuses_a_worktree_outside_its_root_even_through_a_symlink(self):
        elsewhere = self.tmp / "elsewhere"
        worktree_add(self.repo, elsewhere, head_commit(self.repo))
        (self.home / "worktrees").mkdir(parents=True, exist_ok=True)
        link = self.home / "worktrees" / "ah-ns1-at-9"
        link.symlink_to(elsewhere)
        for path in (elsewhere, link):
            with self.subTest(path=path):
                with self.assertRaises(TransportError) as raised:
                    self.host.remove(str(path))
                self.assertEqual(raised.exception.code, "worktree_remove_failed")
                self.assertTrue(elsewhere.is_dir())
        self.assertEqual(len(worktree_list(self.repo)), 2)

    def test_remove_refuses_to_remove_the_main_repository(self):
        with self.assertRaises(TransportError) as raised:
            self.host.remove(str(self.repo))
        self.assertEqual(raised.exception.code, "worktree_remove_failed")
        self.assertTrue(self.repo.is_dir())


class GitWorktreeManagerNoOrcaTest(TempDirTestCase):
    """Prepare, capture, remove and sweep a subprocess-adapter attempt with no Orca binary at all."""

    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(self.repo, "headless work")["task_id"]
        self.step = self.board.add_step(self.task, "implement", "implementer")["step_id"]
        self.transport = StubSubprocessTransport()
        self.manager = WorktreeManager(self.board, namespace="ns1")
        self.dispatcher = Dispatcher(
            self.board, {"subprocess": self.transport}, worker_id="w1", worktrees=self.manager,
        )

    def _new_subprocess_attempt(self, step: str | None = None, mode: str = "isolated") -> str:
        target = {"adapter": "subprocess", "session_ref": f"codex-sub@{mode}:{self.repo}"}
        intent = self.board.submit_intent(task_id=self.task, step_id=step or self.step, target=target)
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]

    def _fail_if_orca_called(self, *args, **kwargs):
        raise AssertionError("Orca CLI must not be called for a subprocess-adapter attempt")

    def test_prepare_capture_remove_and_clean_git_worktree_list_without_orca(self):
        with patch("agent_handoff.orca_cli.OrcaCli.call", side_effect=self._fail_if_orca_called):
            attempt = self._new_subprocess_attempt()
            row = store.get(self.board.store.conn, attempt)
            expected_path = (self.home / "worktrees" / worktree_name("ns1", attempt)).resolve()
            self.assertEqual(Path(row["path"]).resolve(), expected_path)
            self.assertIsNone(row["branch"])
            self.assertEqual(row["state"], "created")
            self.assertEqual(self.transport.sent[0][0], f"codex-sub@path:{row['path']}")

            # Edit inside the copy and capture the diff.
            (expected_path / "feature.py").write_text("print('headless')\n", encoding="utf-8")
            captured = self.manager.capture(attempt)
            self.assertEqual(captured["state"], "captured")
            self.assertIsNotNone(captured["diff_artifact_id"])
            patch_bytes = Path(self.board.open_artifact(captured["diff_artifact_id"])["path"]).read_bytes()
            self.assertIn(b"feature.py", patch_bytes)
            self.assertIn(b"+print('headless')", patch_bytes)

            # Finish attempt and remove: copy is gone, git worktree list is clean, diff survives.
            self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
            removed = self.manager.remove(attempt)
            self.assertEqual(removed["state"], "removed")
            self.assertFalse(expected_path.exists())
            self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])
            self.assertEqual(git(self.repo, "branch", "--list").splitlines(), ["* main"])
            self.assertIn(b"feature.py", Path(self.board.open_artifact(removed["diff_artifact_id"])["path"]).read_bytes())

    def test_unsaved_changes_block_removal_and_sweep_until_reviewed(self):
        with patch("agent_handoff.orca_cli.OrcaCli.call", side_effect=self._fail_if_orca_called):
            attempt = self._new_subprocess_attempt()
            copy = Path(store.get(self.board.store.conn, attempt)["path"])
            (copy / "a.txt").write_text("first\n", encoding="utf-8")
            self.manager.capture(attempt)
            self.board.complete_attempt(attempt, "succeeded", {"via": "test"})

            # Unsaved change added after capture: both sweep and remove must keep the copy and re-capture.
            (copy / "b.txt").write_text("unsaved\n", encoding="utf-8")
            self.assertEqual(self.manager.sweep(), [])
            self.assertTrue(copy.is_dir())
            row = store.get(self.board.store.conn, attempt)
            patch_bytes = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
            self.assertIn(b"b.txt", patch_bytes)

            # Add another unsaved change and test direct remove() raises WorktreeChanged.
            (copy / "c.txt").write_text("more unsaved\n", encoding="utf-8")
            with self.assertRaises(WorktreeChanged):
                self.manager.remove(attempt)
            self.assertTrue(copy.is_dir())

            # Now that disk matches the newly saved tree, remove succeeds and leaves git worktree list clean.
            removed = self.manager.remove(attempt)
            self.assertEqual(removed["state"], "removed")
            self.assertFalse(copy.exists())
            self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_sweep_captures_and_removes_finished_subprocess_attempt_without_orca(self):
        with patch("agent_handoff.orca_cli.OrcaCli.call", side_effect=self._fail_if_orca_called):
            attempt = self._new_subprocess_attempt()
            copy = Path(store.get(self.board.store.conn, attempt)["path"])
            (copy / "work.txt").write_text("done\n", encoding="utf-8")
            self.board.complete_attempt(attempt, "succeeded", {"via": "test"})

            removed = self.manager.sweep()
            self.assertEqual([r["attempt_id"] for r in removed], [attempt])
            self.assertFalse(copy.exists())
            self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])
            patch_bytes = Path(self.board.open_artifact(removed[0]["diff_artifact_id"])["path"]).read_bytes()
            self.assertIn(b"+done", patch_bytes)

    def test_git_hosted_copy_stays_until_card_is_done_per_8cd3889(self):
        review = self.board.add_step(self.task, "verify", "user")["step_id"]
        with patch("agent_handoff.orca_cli.OrcaCli.call", side_effect=self._fail_if_orca_called):
            attempt = self._new_subprocess_attempt()
            copy = Path(store.get(self.board.store.conn, attempt)["path"])
            (copy / "feature.py").write_text("x = 1\n", encoding="utf-8")
            self.board.complete_attempt(attempt, "succeeded", {"via": "test"})

            # Step 1 is done, but the card is still open: save diff, keep the copy.
            self.assertEqual(self.dispatcher.manage_worktrees(), [])
            self.assertTrue(copy.is_dir())
            self.assertEqual(store.get(self.board.store.conn, attempt)["state"], "captured")

            # Finish the remaining step so the card is done: now manage_worktrees removes the copy.
            self.board.complete_user_step(self.task, review)
            removed = self.dispatcher.manage_worktrees()
            self.assertEqual([r["attempt_id"] for r in removed], [attempt])
            self.assertFalse(copy.exists())
            self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])
            shown = self.board.get_attempt(attempt)["worktree"]
            self.assertIn(b"feature.py", Path(self.board.open_artifact(shown["diff_artifact_id"])["path"]).read_bytes())

    def test_crash_recovery_reuses_existing_git_worktree_by_name(self):
        attempt = self._new_subprocess_attempt()
        first = store.get(self.board.store.conn, attempt)
        self.board.store.conn.execute("DELETE FROM attempt_worktrees")
        recovered = self.manager.prepare(attempt, str(self.repo))
        self.assertEqual(recovered["path"], first["path"])
        self.assertEqual(recovered["base_commit"], first["base_commit"])
        self.assertEqual(len(worktree_list(self.repo)), 2)

    def test_working_tree_base_mode_works_with_git_host(self):
        (self.repo / "draft.txt").write_text("local draft\n", encoding="utf-8")
        attempt = self._new_subprocess_attempt(mode="isolated-wt")
        row = store.get(self.board.store.conn, attempt)
        copy = Path(row["path"])
        self.assertEqual((copy / "draft.txt").read_text(), "local draft\n")
        (copy / "agent.txt").write_text("from agent\n", encoding="utf-8")
        saved = self.manager.capture(attempt)
        patch_bytes = Path(self.board.open_artifact(saved["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"agent.txt", patch_bytes)
        self.assertNotIn(b"local draft", patch_bytes)
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.manager.remove(attempt)
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_externally_deleted_git_copy_prunes_stale_entry_on_remove(self):
        attempt = self._new_subprocess_attempt()
        copy = Path(store.get(self.board.store.conn, attempt)["path"])
        self.manager.capture(attempt)
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        subprocess.run(["rm", "-rf", str(copy)], check=True)
        removed = self.manager.remove(attempt)
        self.assertEqual(removed["state"], "removed")
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_head_with_diffs_and_crash_recovery_work_with_git_host(self):
        patch_bytes = (
            b"diff --git a/README.md b/README.md\n"
            b"--- a/README.md\n"
            b"+++ b/README.md\n"
            b"@@ -1 +1,2 @@\n"
            b" fixture\n"
            b"+patched\n"
        )
        attempt = self._new_subprocess_attempt()
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.manager.remove(attempt)
        step2 = self.board.add_step(self.task, "verify", "verifier")["step_id"]
        intent = self.board.submit_intent(
            task_id=self.task, step_id=step2,
            target={"adapter": "subprocess", "session_ref": f"codex-sub@isolated-diff:{self.repo}"},
        )
        attempt2 = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        self.board.claim_next("test-worker")
        self.board.transition_attempt(attempt2, "accepted", {"via": "test"}, expected_state="claimed")
        first = self.manager.prepare(attempt2, str(self.repo), "head_with_diffs", diffs=[patch_bytes])
        self.assertEqual((Path(first["path"]) / "README.md").read_text(), "fixture\npatched\n")
        self.assertIsNone(first["branch"])
        self.board.store.conn.execute("DELETE FROM attempt_worktrees WHERE attempt_id = ?", (attempt2,))
        recovered = self.manager.prepare(attempt2, str(self.repo), "head_with_diffs", diffs=[patch_bytes])
        self.assertEqual((recovered["base_mode"], recovered["base_commit"]), ("head_with_diffs", first["base_commit"]))
        self.board.complete_attempt(attempt2, "succeeded", {"via": "test"})
        self.manager.remove(attempt2)
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_git_only_manager_refuses_workspace_capable_attempt(self):
        step2 = self.board.add_step(self.task, "orca step", "implementer")["step_id"]
        intent = self.board.submit_intent(
            task_id=self.task, step_id=step2,
            target={"adapter": "orca-orchestration", "session_ref": f"codex@isolated:{self.repo}"},
        )
        attempt = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        with self.assertRaises(TransportError) as raised:
            self.manager.prepare(attempt, str(self.repo))
        self.assertEqual(raised.exception.code, "worktree_host_unavailable")


class HostSelectionAndCliWiringTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(self.repo, "dual host")["task_id"]
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "orca-workspaces"
        self.orca.workspaces.mkdir()
        self.cli = OrcaCli(binary="/fake/orca", runner=self.orca)
        self.git_host = GitWorktreeHost(self.home / "worktrees")
        self.orca_host = OrcaWorktreeHost(self.cli)
        self.manager = WorktreeManager(
            self.board, namespace="ns1", git_host=self.git_host, orca_host=self.orca_host,
        )

    def _attempt(self, adapter: str, step_title: str) -> str:
        step = self.board.add_step(self.task, step_title, "implementer")["step_id"]
        intent = self.board.submit_intent(
            task_id=self.task, step_id=step,
            target={"adapter": adapter, "session_ref": f"agent@isolated:{self.repo}"},
        )
        attempt_id = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        self.board.claim_next("test-worker")
        self.board.transition_attempt(attempt_id, "accepted", {"via": "test"}, expected_state="claimed")
        return attempt_id

    def test_workspace_capability_selects_orca_and_other_adapters_select_git(self):
        orca_attempt = self._attempt("orca-orchestration", "orca step")
        sub_attempt = self._attempt("subprocess", "subprocess step")

        orca_row = self.manager.prepare(orca_attempt, str(self.repo))
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertTrue(Path(orca_row["path"]).resolve().is_relative_to(self.orca.workspaces.resolve()))

        calls_before = len(self.orca.calls)
        sub_row = self.manager.prepare(sub_attempt, str(self.repo))
        self.assertEqual(len(self.orca.calls), calls_before)
        self.assertTrue(self.git_host.owns(sub_row["path"]))
        self.assertIsNone(sub_row["branch"])

        for attempt_id in (orca_attempt, sub_attempt):
            self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        # Removing the subprocess copy uses git (zero Orca calls).
        calls_before = len(self.orca.calls)
        self.manager.remove(sub_attempt)
        self.assertEqual(len(self.orca.calls), calls_before)
        self.assertEqual(len(self.orca.worktrees), 1)

        # Removing the Orca copy uses Orca.
        self.manager.remove(orca_attempt)
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_existing_orca_row_without_workspace_capability_still_removes_through_orca(self):
        legacy_attempt = self._attempt("orca-terminal", "legacy orca row")
        legacy_manager = WorktreeManager(self.board, self.cli, "ns1")
        row = legacy_manager.prepare(legacy_attempt, str(self.repo))
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertFalse(self.git_host.owns(row["path"]))

        self.board.complete_attempt(legacy_attempt, "succeeded", {"via": "test"})
        removed = self.manager.remove(legacy_attempt)
        self.assertEqual(removed["state"], "removed")
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_make_dispatcher_builds_both_hosts_and_git_path_needs_no_orca_binary(self):
        dispatcher = handoff_cli._make_dispatcher(self.board, str(self.home), lock=False)
        manager = dispatcher.worktrees
        self.assertIsInstance(manager._git_host, GitWorktreeHost)
        self.assertIsInstance(manager._orca_host, OrcaWorktreeHost)
        self.assertEqual(manager._git_host.root, (self.home / "worktrees").resolve())

        sub_attempt = self._attempt("subprocess", "cli subprocess step")
        with patch("agent_handoff.orca_cli.OrcaCli.call", side_effect=TransportError("orca missing", code="orca_not_found")):
            row = manager.prepare(sub_attempt, str(self.repo))
            (Path(row["path"]) / "cli.txt").write_text("ok\n", encoding="utf-8")
            saved = manager.capture(sub_attempt)
            self.assertIsNotNone(saved["diff_artifact_id"])
            self.board.complete_attempt(sub_attempt, "succeeded", {"via": "test"})
            removed = manager.remove(sub_attempt)
            self.assertEqual(removed["state"], "removed")
        self.assertEqual([Path(e["path"]).resolve() for e in worktree_list(self.repo)], [self.repo.resolve()])

    def test_sweep_still_cleans_subprocess_copy_when_orca_is_unavailable(self):
        orca_attempt = self._attempt("orca-orchestration", "orca step")
        sub_attempt = self._attempt("subprocess", "sub step")
        self.manager.prepare(orca_attempt, str(self.repo))
        sub_row = self.manager.prepare(sub_attempt, str(self.repo))
        (Path(sub_row["path"]) / "done.txt").write_text("sub\n", encoding="utf-8")
        for attempt_id in (orca_attempt, sub_attempt):
            self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        with patch.object(self.orca_host, "remove", side_effect=TransportError("orca missing", code="orca_not_found")):
            removed = self.manager.sweep()
        self.assertEqual([r["attempt_id"] for r in removed], [sub_attempt])
        self.assertFalse(Path(sub_row["path"]).exists())
        self.assertEqual(store.get(self.board.store.conn, orca_attempt)["state"], "captured")
        self.assertEqual(len(self.orca.worktrees), 1)
