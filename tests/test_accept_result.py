import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import board_signin, intents
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import InvalidInput, TransportError
from agent_handoff.model_report import model_report
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.worktree_manager import WorktreeManager
from support import SRC
from test_board_actions import ServiceCase, TARGET
from test_machine_checks import machine
import test_keep_open
import test_worktree_manager


def accept_path(attempt):
    return f"/api/attempts/{attempt}/accept-result"


class AcceptResultApiTest(ServiceCase):
    def failed_attempt(self):
        task, _ = self.make_card(steps=0)
        step = self.seed.add_step(task, "Build", "implementer", [machine("Tests")])["step_id"]
        intent = self.seed.submit_intent(task, step, TARGET)["intent_key"]
        dispatcher = Dispatcher(self.seed, {"fake": self.fake})
        attempt = dispatcher.run_once()["attempt_id"]
        self.seed.complete_attempt(attempt, "failed", {
            "note": "Unrelated failure", "model_choice": {"profile": "fake", "model": "test-model"},
        })
        return task, step, intent, attempt, dispatcher

    def test_accept_finishes_step_and_unblocks_waiting_intent_without_running_checks(self):
        task, _, intent, attempt, dispatcher = self.failed_attempt()
        review = self.seed.add_step(task, "Review", "verifier")["step_id"]
        waiting = self.seed.submit_intent(task, review, {**TARGET, "session_ref": "reviewer"}, producer_intent=intent)["intent_key"]
        self.assertEqual(self.seed.get_intent(waiting)["status"], "waiting")
        history = self.seed.get_attempt(attempt)["events"]
        result = self.result("POST", accept_path(attempt), {"event_id": "accept", "note": "  Reviewed.  "})
        self.assertEqual(result, self.result("POST", accept_path(attempt), {"event_id": "accept"}))
        accepted = self.seed.get_attempt(attempt)
        self.assertEqual(accepted["events"], history)
        self.assertEqual(accepted["state"], "failed")
        (model,) = model_report(self.seed)["models"]
        self.assertEqual((model["failed"], model["succeeded"]), (1, 0))
        self.assertEqual(accepted["result_accepted"]["note"], "Reviewed.")
        self.assertTrue(accepted["result_accepted"]["at"])
        self.assertEqual(accepted["checks"][0]["status"], "skipped")
        with patch("agent_handoff.dispatch.run_check") as runner:
            self.assertEqual(dispatcher.run_checks(), [])
            runner.assert_not_called()
        self.assertEqual(self.seed.get_intent(waiting)["status"], "ready")
        cards = self.result("GET", "/api/board")["columns"]["in_progress"]
        self.assertEqual([(c["steps_done"], c["step_states"]) for c in cards], [(1, ["done", "running"])])

    def test_user_only_idempotency_void_and_resend(self):
        task, _, intent, attempt, _ = self.failed_attempt()
        token = self.seed.write_capability(task, attempt, "worker")
        self.assertEqual(self.error_code("POST", accept_path(attempt), {"event_id": "forbidden"},
                                         token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", accept_path(attempt), {}, status=400), "invalid_input")
        first = self.result("POST", accept_path(attempt), {"event_id": "first"})
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["status"], "done")
        resent = self.seed.resend(intent)["attempt_id"]
        self.assertEqual(self.result("POST", accept_path(attempt), {"event_id": "first"}), first)
        self.assertEqual(self.error_code("POST", accept_path(attempt), {"event_id": "stale"}, status=400),
                         "invalid_input")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["status"], "in_progress")
        self.seed.withdraw_attempt(resent)
        self.assertEqual(self.error_code("POST", accept_path(resent), {"event_id": "cancelled"}, status=400),
                         "invalid_input")
        void_task, step, _, voided, _ = self.failed_attempt()
        self.seed.remove_step(void_task, step)
        self.assertEqual(self.error_code("POST", accept_path(voided), {"event_id": "voided"}, status=400),
                         "invalid_input")

    def test_resend_winning_the_database_race_invalidates_acceptance(self):
        _, _, intent, attempt, _ = self.failed_attempt()
        ready = Event()
        begin = Event()
        entering_transaction = Event()

        def accept():
            with closing(Board(self.home)) as board:
                transaction = board.store.transaction

                @contextmanager
                def signal_transaction():
                    entering_transaction.set()
                    with transaction() as conn:
                        yield conn

                with patch.object(board.store, "transaction", signal_transaction):
                    ready.set()
                    self.assertTrue(begin.wait(timeout=5))
                    return board.accept_result(attempt, event_id="racing")

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(accept)
            self.assertTrue(ready.wait(timeout=5))
            with self.seed.store.transaction() as conn:
                intents.resend(conn, intent, "user")
                begin.set()
                self.assertTrue(entering_transaction.wait(timeout=5))
            with self.assertRaisesRegex(InvalidInput, "latest"):
                pending.result(timeout=5)
        self.assertIsNone(self.seed.get_attempt(attempt)["result_accepted"])

    def test_board_cli_accepts_a_result_with_a_note(self):
        _, _, _, attempt, _ = self.failed_attempt()
        (self.home / board_signin.FILE_NAME).write_text(json.dumps({board_signin.KEY: self.token}))
        done = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "accept",
             "--url", self.service.origin, "--attempt", attempt, "--note", "Reviewed"],
            capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.seed.get_attempt(attempt)["result_accepted"]["note"], "Reviewed")


class AcceptedWorktreeTest(test_worktree_manager.ManagerBase):
    def test_unsaved_changes_are_stored_before_removal_and_keep_open_holds_the_copy(self):
        for keep in (True, False):
            with self.subTest(keep=keep):
                self.step = self.board.add_step(self.task, f"Build {keep}", "implementer")["step_id"]
                attempt = self.new_attempt()
                copy = self.manager.prepare(attempt, str(self.repo))
                self.edit(attempt, text="Unsaved changes\n")
                self.finish(attempt, "failed")
                if keep:
                    self.board.store.execute_write(
                        "INSERT INTO settings (key, value, updated_at) VALUES (?, '1', datetime('now'))",
                        (f"keepopen:{attempt}",),
                    )
                self.board.accept_result(attempt, event_id=f"accept-{keep}")
                self.manager.sweep()
                row = self.row(attempt)
                patch_file = Path(self.board.open_artifact(row["diff_artifact_id"])["path"])
                self.assertIn(b"+Unsaved changes", patch_file.read_bytes())
                self.assertEqual(Path(copy["path"]).exists(), keep)
                self.assertEqual(row["state"], "captured" if keep else "removed")


class AcceptedSessionTest(ServiceCase):
    setUp = test_keep_open.KeepOpenTest.setUp
    delegated_attempt = test_keep_open.KeepOpenTest.delegated_attempt
    session = test_keep_open.KeepOpenTest.session
    store_artifact = test_keep_open.KeepOpenTest.store_artifact

    def test_accept_releases_a_finished_session_with_no_artifact_and_respects_keep_open(self):
        for keep in (True, False):
            with self.subTest(keep=keep):
                task, attempt = self.delegated_attempt("implementer")
                dispatch_id = list(self.orca.dispatches)[-1]
                if keep:
                    self.result("POST", f"/api/attempts/{attempt}/keep-open", {})
                self.orca.set_state(dispatch_id, "failed")
                self.seed.complete_attempt(attempt, "failed", {})
                self.result("POST", accept_path(attempt), {"event_id": f"accept-{keep}"})
                self.service.collect_now()
                self.assertEqual(self.session(task)["released"], not keep)

    def test_collect_saves_then_closes_then_removes_and_preserves_left_out_files(self):
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        for left_out in (False, True):
            with self.subTest(left_out=left_out):
                task, attempt = self.delegated_attempt("implementer")
                dispatch_id = list(self.orca.dispatches)[-1]
                manager = WorktreeManager(self.seed, OrcaCli(binary="/fake/orca", runner=self.orca), "accept",
                                          max_patch_bytes=500, max_file_bytes=200)
                copy = manager.prepare(attempt, str(self.repo_a))
                (Path(copy["path"]) / "output.txt").write_text("Unsaved result\n")
                if left_out:
                    (Path(copy["path"]) / "oversize.dat").write_text("x" * 2000)
                self.orca.set_state(dispatch_id, "failed")
                self.seed.complete_attempt(attempt, "failed", {})
                self.result("POST", accept_path(attempt), {"event_id": f"collect-{left_out}"})
                dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager)
                release = self.worker.release
                remove = manager._host.remove

                def release_after_capture(ref):
                    row = self.seed.get_attempt(attempt)["worktree"]
                    artifact = self.seed.open_artifact(row["diff_artifact_id"])
                    self.assertIn(b"+Unsaved result", Path(artifact["path"]).read_bytes())
                    release(ref)

                def remove_after_release(path):
                    self.assertTrue(self.session(task)["released"])
                    remove(path)

                with patch.object(self.worker, "release", side_effect=release_after_capture) as closing_session:
                    with patch.object(manager._host, "remove", side_effect=remove_after_release) as removing_copy:
                        dispatcher.manage_sessions()
                        dispatcher.manage_worktrees()
                    self.assertEqual(removing_copy.call_count, int(not left_out))
                    self.assertEqual(closing_session.call_count, int(not left_out))
                self.assertEqual(self.session(task)["released"], not left_out)
                self.assertEqual(Path(copy["path"]).exists(), left_out)
                if left_out:
                    row = self.seed.get_attempt(attempt)["worktree"]
                    self.assertIn("left out of the diff", row["note"])
                    self.assertTrue((Path(copy["path"]) / "oversize.dat").is_file())

    def test_accept_settles_a_retained_copy_now_and_cli_can_keep_it(self):
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        (self.home / board_signin.FILE_NAME).write_text(json.dumps({board_signin.KEY: self.token}))

        def dispatcher(board):
            manager = WorktreeManager(board, OrcaCli(binary="/fake/orca", runner=self.orca), "accept")
            return Dispatcher(board, {"orca-orchestration": self.worker}, worktrees=manager)

        self.service._dispatcher_factory = dispatcher
        for keep in (False, True):
            with self.subTest(keep=keep):
                task, attempt = self.delegated_attempt("implementer")
                dispatch_id = list(self.orca.dispatches)[-1]
                copy = dispatcher(self.seed).worktrees.prepare(attempt, str(self.repo_a))
                (Path(copy["path"]) / "output.txt").write_text("Result to preserve\n")
                self.orca.set_state(dispatch_id, "failed")
                self.orca.set_activity(dispatch_id, "idle")
                self.seed.complete_attempt(attempt, "failed", {})
                self.seed.set_session_mark(attempt, "kept_open")
                self.seed.set_session_retry(attempt, {
                    "at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(), "delay": 600,
                })

                done = subprocess.run(
                    [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "accept",
                     "--url", self.service.origin, "--attempt", attempt, *(["--keep-worktree"] if keep else [])],
                    capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                result = json.loads(done.stdout)["result"]
                self.assertEqual(result["worktree"], "kept" if keep else "removed")
                self.assertEqual(Path(copy["path"]).exists(), keep)
                self.assertEqual(self.session(task)["released"], not keep)
                self.service.collect_now()
                self.assertEqual(Path(copy["path"]).exists(), keep)
                row = self.seed.get_attempt(attempt)["worktree"]
                artifact = self.seed.open_artifact(row["diff_artifact_id"])
                self.assertIn(b"+Result to preserve", Path(artifact["path"]).read_bytes())

    def test_accept_leaves_a_working_copy_with_edits_after_capture(self):
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()

        def dispatcher(board):
            manager = WorktreeManager(board, OrcaCli(binary="/fake/orca", runner=self.orca), "accept")
            return Dispatcher(board, {"orca-orchestration": self.worker}, worktrees=manager)

        self.service._dispatcher_factory = dispatcher
        task, attempt = self.delegated_attempt("implementer")
        dispatch_id = next(iter(self.orca.dispatches))
        manager = dispatcher(self.seed).worktrees
        copy = manager.prepare(attempt, str(self.repo_a))
        output = Path(copy["path"]) / "output.txt"
        output.write_text("Saved result\n")
        self.orca.set_state(dispatch_id, "failed")
        self.orca.set_activity(dispatch_id, "idle")
        self.seed.complete_attempt(attempt, "failed", {})
        self.seed.set_session_mark(attempt, "kept_open")
        saved = manager.capture(attempt)["diff_artifact_id"]
        output.write_text("Edits after capture\n")

        result = self.result("POST", accept_path(attempt), {"event_id": "accept-dirty"})
        self.assertEqual(result["worktree"], "pending")
        self.assertFalse(self.session(task)["released"])
        self.assertEqual(output.read_text(), "Edits after capture\n")
        artifact = self.seed.open_artifact(saved)
        self.assertIn(b"+Saved result", Path(artifact["path"]).read_bytes())

    def test_release_errors_back_off_until_host_confirms_process_exit(self):
        task, attempt = self.delegated_attempt("implementer")
        dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(dispatch_id, "succeeded")
        self.store_artifact(task)
        self.seed.complete_attempt(attempt, "succeeded", {})
        now = datetime.now(timezone.utc)
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, clock=lambda: now)
        dispatcher.manage_sessions()
        self.assertEqual(self.seed.session_mark(attempt), "writer_open")
        error = TransportError("release reply lost")
        with patch.object(self.worker, "release", side_effect=error) as release:
            dispatcher.manage_sessions()
            self.assertFalse(self.session(task)["released"])
            now += timedelta(seconds=15)
            dispatcher.manage_sessions()
            self.assertEqual(release.call_count, 1)
            now += timedelta(minutes=2)
            dispatcher.manage_sessions()
            self.assertEqual(release.call_count, 2)
            now += timedelta(seconds=60)
            dispatcher.manage_sessions()
            self.assertEqual(release.call_count, 2)
            self.orca.set_activity(dispatch_id, "idle", liveness="exited")
            self.orca.dispatches[dispatch_id]["terminal_state"] = "release_unknown"
            now += timedelta(seconds=60)
            dispatcher.manage_sessions()
            self.assertTrue(self.session(task)["released"])
            dispatcher.manage_sessions()
            self.assertEqual(release.call_count, 2)
