import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import board_signin
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.usage_report import usage_report
from agent_handoff.worktree_manager import WorktreeManager
import test_keep_open
from support import SRC
from test_board_actions import ServiceCase

PATH = "/api/sessions/cleanup"


class SessionCleanupTest(ServiceCase):
    setUp = test_keep_open.KeepOpenTest.setUp
    delegated_attempt = test_keep_open.KeepOpenTest.delegated_attempt
    store_artifact = test_keep_open.KeepOpenTest.store_artifact

    def marked(self, *, done=True, finished=True, mark="kept_open"):
        task, attempt = self.delegated_attempt("implementer")
        dispatch = list(self.orca.dispatches)[-1]
        if not done:
            self.seed.add_step(task, "Approve", "user")
        if finished:
            self.orca.set_state(dispatch, "succeeded")
            self.orca.set_activity(dispatch, "idle")
            self.seed.complete_attempt(attempt, "succeeded", {})
        self.seed.set_session_mark(attempt, mark)
        return task, attempt, dispatch

    def share(self, attempt):
        """Record the attempt as one that ran in a reused agent terminal."""
        self.seed.store.execute_write(
            "UPDATE attempt_events SET evidence_json = json_set(evidence_json, '$.ref.reused_terminal', json('true'))"
            " WHERE attempt_id = ? AND json_extract(evidence_json, '$.ref.dispatch_id') IS NOT NULL", (attempt,))

    def preview(self):
        return self.result("GET", PATH)["sessions"]

    def apply(self, path=PATH):
        rows = []
        while True:
            batch = self.result("POST", path, {})
            rows.extend(batch["sessions"])
            if batch["next_after"] is None:
                return rows
            path = f"{PATH}?after={batch['next_after']}"

    def test_finishing_later_reconciles_old_failed_mark_after_dispatcher_restart(self):
        task, attempt = self.delegated_attempt("implementer")
        dispatch = next(iter(self.orca.dispatches))
        self.store_artifact(task)
        self.orca.set_state(dispatch, "failed")
        self.orca.set_activity(dispatch, "idle")
        self.seed.complete_attempt(attempt, "failed", {})
        self.service.collect_now()
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")
        intent = self.seed.get_attempt(attempt)["intent_key"]
        later = self.seed.resend(intent)["attempt_id"]
        self.result("POST", "/api/dispatch/run", {})
        self.seed.complete_attempt(later, "succeeded", {})
        # A new dispatcher also sees marks made before downtime.
        Dispatcher(self.seed, {"orca-orchestration": self.worker}).manage_sessions()
        self.assertEqual(self.seed.session_mark(attempt), "released")
        self.assertIn(dispatch, self.orca.releases)

    def test_accepting_a_later_result_settles_a_previous_kept_mark(self):
        task, attempt = self.delegated_attempt("implementer")
        dispatch = next(iter(self.orca.dispatches))
        self.orca.set_state(dispatch, "failed")
        self.seed.complete_attempt(attempt, "failed", {})
        self.seed.set_session_mark(attempt, "kept_open")
        later = self.seed.resend(self.seed.get_attempt(attempt)["intent_key"])["attempt_id"]
        self.result("POST", "/api/dispatch/run", {})
        self.seed.complete_attempt(later, "failed", {})
        self.result("POST", f"/api/attempts/{later}/accept-result", {"event_id": "ab10-accept"})
        self.service.collect_now()
        self.assertEqual(self.seed.session_mark(attempt), "released")

    def test_preview_reads_only_and_apply_twice_releases_once(self):
        _, live, live_dispatch = self.marked()
        _, gone, gone_dispatch = self.marked(mark="writer_open")
        self.orca.dispatches[gone_dispatch]["terminal_state"] = "released"
        before = list(self.seed.store.conn.iterdump())
        rows = {row["attempt_id"]: row for row in self.preview()}
        self.assertEqual(list(self.seed.store.conn.iterdump()), before)
        self.assertEqual(rows[live]["action"], "release")
        self.assertEqual(rows[gone]["action"], "clear mark")
        self.assertEqual(self.orca.releases, [])
        self.assertEqual(len(self.apply()), 2)
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.orca.releases, [live_dispatch])
        self.assertEqual(self.orca.stops, [])
        self.assertEqual(self.seed.session_mark(gone), "released")

    def test_leave_reasons(self):
        _, keep, _ = self.marked()
        self.seed.request_keep_open(keep)
        _, question, _ = self.marked()
        self.seed.set_inbox_state(question, {"messages": [{"type": "question", "message_id": "q"}]})
        _, unfinished, _ = self.marked(finished=False)
        _, card, _ = self.marked(done=False)
        task, handed, dispatch = self.marked()
        self.seed.bind_session(task, "orca-terminal", self.orca.dispatches[dispatch]["assignee_handle"])
        _, foreign, dispatch = self.marked()
        ref = self.orca.dispatches[dispatch]
        next(run for run in self.orca.runs if run["id"] == ref["run_id"])["objective"] = "[board:other.req-AT-1]"
        _, dirty, _ = self.marked()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        manager = WorktreeManager(self.seed, OrcaCli(binary="/fake/orca", runner=self.orca), "ab10")
        copy = manager.prepare(dirty, str(self.repo_a))
        (Path(copy["path"]) / "unsaved.txt").write_text("Keep this work.\n")
        _, unknown, dispatch = self.marked()
        self.orca.dispatches[dispatch]["terminal_state"] = "release_unknown"
        _, running, dispatch = self.marked()
        self.orca.set_state(dispatch, "running")
        _, handoff, dispatch = self.marked()
        self.orca.dispatches[dispatch]["ownership"] = "user_owned"
        _, host_keep, dispatch = self.marked()
        self.orca.dispatches[dispatch]["retained_reason"] = "user_kept"
        _, host_question, dispatch = self.marked()
        self.orca.dispatches[dispatch]["agent_wait"] = {"reason": "prompt awaiting input"}
        _, busy, dispatch = self.marked()
        self.orca.set_activity(dispatch, "working")

        rows = {row["attempt_id"]: row for row in self.apply()}
        for attempt, reason in ((keep, "user keep-open"), (question, "open question"),
                                (unfinished, "unfinished attempt"), (card, "unfinished card"),
                                (handed, "terminal handed to the user"), (foreign, "another home or namespace"),
                                (dirty, "unsaved working-copy changes"), (unknown, "unknown host state"),
                                (running, "unfinished host worker"), (busy, "unfinished host worker"),
                                (handoff, "terminal handed to the user"), (host_keep, "user keep-open"),
                                (host_question, "agent waiting for input")):
            with self.subTest(attempt=attempt):
                self.assertEqual((rows[attempt]["action"], rows[attempt]["reason"]), ("leave", reason))
                self.assertEqual(self.seed.session_mark(attempt), "kept_open")
        self.assertEqual(self.orca.releases, [])
        self.assertEqual(self.orca.stops, [])
        self.assertTrue((Path(copy["path"]) / "unsaved.txt").is_file())

    def test_a_finished_card_closes_the_writer_and_removes_its_saved_copy(self):
        """Implementers leave their work uncommitted: once the board has saved it, nothing may hold the session."""
        task, attempt = self.delegated_attempt("implementer")
        dispatch = list(self.orca.dispatches)[-1]
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        manager = WorktreeManager(self.seed, OrcaCli(binary="/fake/orca", runner=self.orca), "ab10")
        copy = Path(manager.prepare(attempt, str(self.repo_a))["path"])
        (copy / "result.txt").write_text("The result.\n")
        self.store_artifact(task)
        self.orca.set_state(dispatch, "succeeded")
        self.seed.complete_attempt(attempt, "succeeded", {})
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager)
        for _ in range(3):
            dispatcher.manage_sessions()
            dispatcher.manage_worktrees()
        self.assertEqual(self.seed.session_mark(attempt), "released")
        self.assertEqual(self.orca.releases, [dispatch])
        saved = self.seed.get_attempt(attempt)["worktree"]
        self.assertEqual(saved["state"], "removed")
        patch_bytes = Path(self.seed.open_artifact(saved["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"+The result.", patch_bytes)

    def test_work_added_after_the_save_holds_the_session(self):
        _, attempt, _ = self.marked()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        manager = WorktreeManager(self.seed, OrcaCli(binary="/fake/orca", runner=self.orca), "ab10")
        copy = Path(manager.prepare(attempt, str(self.repo_a))["path"])
        (copy / "result.txt").write_text("Saved.\n")
        manager.capture(attempt)
        self.assertEqual(self.preview()[0]["action"], "release")
        (copy / "result.txt").write_text("Newer.\n")
        (row,) = self.apply()
        self.assertEqual((row["action"], row["reason"]), ("leave", "unsaved working-copy changes"))
        manager.capture(attempt)
        manager.keep(attempt)
        self.assertEqual(self.apply()[0]["reason"], "working copy kept for the user")
        self.assertEqual(self.orca.releases, [])

    def test_host_failure_leaves_the_mark_and_never_releases(self):
        _, attempt, _ = self.marked()
        before = list(self.seed.store.conn.iterdump())
        with patch.object(self.worker._orchestration, "worker_details", side_effect=TransportError("host timed out")):
            (row,) = self.apply()
        self.assertEqual((row["action"], row["reason"]), ("leave", "host check failed"))
        self.assertEqual(list(self.seed.store.conn.iterdump()), before)
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")
        self.assertEqual(self.orca.releases, [])

    def test_a_retained_release_receipt_keeps_the_mark(self):
        _, attempt, _ = self.marked()
        with patch.object(self.worker, "release", return_value={"state": "retained"}):
            (row,) = self.apply()
        self.assertEqual((row["action"], row["reason"]), ("leave", "host release failed"))
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")

    def test_host_disappearance_requires_a_successful_observation(self):
        _, attempt, dispatch = self.marked()
        self.orca.dispatches[dispatch]["terminal_state"] = "release_unknown"
        self.orca.set_activity(dispatch, "idle", liveness="exited")
        (row,) = self.apply()
        self.assertEqual(row["action"], "clear mark")
        self.assertEqual(self.seed.session_mark(attempt), "released")
        self.assertEqual(self.orca.releases, [])

    def test_a_terminal_lost_in_a_host_restart_is_cleared_even_when_it_was_shared(self):
        _, owned, first = self.marked()
        _, shared, second = self.marked()
        for dispatch in (first, second):
            self.orca.set_activity(dispatch, "idle", liveness="unverifiable")
        self.orca.dispatches[second]["ownership"] = "external"
        self.share(shared)
        listed = self.worker._cli.call
        handles = [{"handle": self.orca.dispatches[d]["assignee_handle"]} for d in (first, second)]

        def rows_for(result):
            call = lambda *a, **k: result if a[:2] == ("terminal", "list") else listed(*a, **k)
            with patch.object(self.worker._cli, "call", side_effect=call):
                return {r["attempt_id"]: (r["action"], r["reason"])
                        for r in Dispatcher(self.seed, {"orca-orchestration": self.worker})
                        .cleanup_sessions(apply=True)["sessions"]}

        self.assertEqual(rows_for({"terminals": handles}),
                         {owned: ("leave", "unknown host state"), shared: ("leave", "shared agent terminal")})
        self.assertEqual({v for v in rows_for({"terminals": [], "truncated": True}).values()},
                         {("leave", "host check failed")})
        self.assertEqual({v for v in rows_for({"terminals": []}).values()}, {("clear mark", "")})
        self.assertEqual(self.seed.session_mark(shared), "released")
        self.assertEqual((self.orca.releases, self.orca.stops), ([], []))

    def test_a_live_shared_terminal_is_never_closed_and_asked_about_rarely(self):
        _, attempt, _ = self.marked()
        self.share(attempt)
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker})
        dispatcher.manage_sessions()
        asked = len(self.orca.calls)
        self.assertGreater(asked, 0)
        dispatcher.manage_sessions()
        self.assertEqual(len(self.orca.calls), asked)
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")
        self.assertEqual(self.orca.releases, [])

    def test_interruption_during_a_batch_can_resume_from_the_beginning(self):
        attempts = [self.marked()[1] for _ in range(3)]
        stopped = Event()
        release = self.worker.release

        def release_then_interrupt(ref):
            receipt = release(ref)
            stopped.set()
            return receipt

        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker})
        dispatcher.stopping = stopped.is_set
        with patch.object(self.worker, "release", side_effect=release_then_interrupt):
            result = dispatcher.cleanup_sessions(apply=True)
        self.assertEqual(len(result["sessions"]), 1)
        self.assertIsNotNone(result["next_after"])
        self.assertEqual(self.seed.session_mark(attempts[0]), "released")
        self.assertEqual(len(self.apply()), 2)
        self.assertEqual(len(self.orca.releases), 3)

    def test_host_observation_and_release_leave_the_service_and_writer_locks_free(self):
        self.marked()
        observe = self.worker.cleanup_observation
        release = self.worker.release

        def take_locks():
            for lock in (self.service.lock, self.service._write_lock):
                acquired = lock.acquire(blocking=False)
                if acquired:
                    lock.release()
                self.assertTrue(acquired)

        with ThreadPoolExecutor(max_workers=1) as pool:
            def outside_locks(action, *args):
                pool.submit(take_locks).result(timeout=5)
                return action(*args)

            with patch.object(self.worker, "cleanup_observation", side_effect=lambda *a: outside_locks(observe, *a)):
                with patch.object(self.worker, "release", side_effect=lambda *a: outside_locks(release, *a)):
                    self.assertEqual(self.apply()[0]["action"], "release")

    def test_release_lost_reply_can_be_reconciled(self):
        _, attempt, dispatch = self.marked()
        release = self.worker.release

        def lost(ref):
            release(ref)
            raise TransportError("reply lost")

        with patch.object(self.worker, "release", side_effect=lost):
            self.apply()
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")
        self.assertEqual(self.apply()[0]["action"], "clear mark")
        self.assertEqual(self.orca.releases, [dispatch])

    def test_batches_resume_and_automatic_host_calls_are_bounded(self):
        attempts = [self.marked()[1] for _ in range(10)]
        self.orca.calls.clear()
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker})
        dispatcher.manage_sessions()
        self.assertLessEqual(len(self.orca.calls), 32)
        self.assertGreater(len(self.orca.releases), 0)
        self.assertLess(len(self.orca.releases), len(attempts))
        # Simulate interruption before processing further pages. A fresh caller can resume.
        self.apply()
        self.assertTrue(all(self.seed.session_mark(a) == "released" for a in attempts))
        self.assertEqual(len(self.orca.releases), len(attempts))

    def test_preview_cli_prints_one_line_per_attempt_and_usage_labels_host_evidence(self):
        task, attempt, _ = self.marked()
        self.seed.store.execute_write("UPDATE tasks SET updated_at = ? WHERE task_id = ?",
                                     ("2000-01-01T00:00:00+00:00", task))
        report = usage_report(self.seed)
        self.assertEqual(report["stale_sessions_unconfirmed"], 1)
        (row,) = self.preview()
        report = usage_report(self.seed, session_observations={attempt: row})
        self.assertEqual(report["stale_sessions_confirmed_open"], 1)
        self.assertEqual(report["stale_sessions_unconfirmed"], 0)
        (self.home / board_signin.FILE_NAME).write_text(json.dumps({board_signin.KEY: self.token}))
        result = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board",
             "sessions", "cleanup", "--url", self.service.origin],
            env={"PYTHONPATH": str(SRC)}, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        (line,) = result.stdout.splitlines()
        for word in (task, attempt, "kept_open", "retained", "release"):
            self.assertIn(word, line)
        self.assertEqual(self.orca.releases, [])

    def _shared_worktree_attempt(self, *, done=True, activity="done"):
        task, attempt, dispatch = self.marked(done=done)
        self.share(attempt)
        self.orca.dispatches[dispatch]["ownership"] = "external"
        self.orca.set_activity(dispatch, activity, liveness="live")
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir(exist_ok=True)
        manager = WorktreeManager(self.seed, OrcaCli(binary="/fake/orca", runner=self.orca), "ab10")
        copy = Path(manager.prepare(attempt, str(self.repo_a))["path"])
        (copy / "result.txt").write_text("Saved work.\n", encoding="utf-8")
        manager.capture(attempt)
        return task, attempt, dispatch, manager, copy

    def test_done_card_with_live_shared_terminal_removes_worktree_without_closing_terminal(self):
        _, attempt, dispatch, manager, copy = self._shared_worktree_attempt(done=True, activity="done")
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=lambda _line: None)
        dispatcher.manage_sessions()
        removed = dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt])
        self.assertEqual(self.seed.get_attempt(attempt)["worktree"]["state"], "removed")
        self.assertFalse(copy.exists())
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(self.orca.releases, [])
        self.assertEqual(self.orca.stops, [])
        self.assertEqual(self.orca.closed, [])
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")

        # settle_accepted_result also removes a shared-terminal worktree once the card is done.
        task2, attempt2, dispatch2 = self.marked(done=True, finished=False, mark="kept_open")
        self.share(attempt2)
        self.orca.dispatches[dispatch2]["ownership"] = "external"
        self.orca.set_state(dispatch2, "failed")
        self.orca.set_activity(dispatch2, "done", liveness="live")
        self.seed.complete_attempt(attempt2, "failed", {})
        copy2 = Path(manager.prepare(attempt2, str(self.repo_a))["path"])
        (copy2 / "partial.txt").write_text("Partial work.\n", encoding="utf-8")
        manager.capture(attempt2)
        self.result("POST", f"/api/attempts/{attempt2}/accept-result", {"event_id": "accept-shared"})
        self.assertEqual(dispatcher.settle_accepted_result(attempt2), "removed")
        self.assertEqual(self.seed.get_attempt(attempt2)["worktree"]["state"], "removed")
        self.assertFalse(copy2.exists())
        self.assertEqual(self.orca.releases, [])
        self.assertEqual(self.orca.stops, [])

    def test_shared_terminal_worktree_is_kept_while_host_worker_is_working(self):
        _, attempt, dispatch, manager, copy = self._shared_worktree_attempt(done=True, activity="working")
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=lambda _line: None)
        dispatcher.manage_sessions()
        self.assertEqual(dispatcher.manage_worktrees(), [])
        self.assertEqual(self.seed.get_attempt(attempt)["worktree"]["state"], "captured")
        self.assertTrue(copy.is_dir())
        self.assertEqual(len(self.orca.worktrees), 1)

        self.orca.set_activity(dispatch, "done", liveness="live")
        removed = dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt])
        self.assertEqual(self.seed.get_attempt(attempt)["worktree"]["state"], "removed")
        self.assertEqual(self.orca.releases, [])
        self.assertEqual(self.orca.stops, [])

    def _real_shared_lane_record(self, dispatch):
        """What a live host reports for a reused lane terminal after the attempt reported done over HTTP."""
        record = self.orca.dispatches[dispatch]
        record.update(state="ready", activity="unknown", liveness="unverifiable",
                      ownership="external", retained_reason="user_requested")
        self.orca.add_terminal(record["assignee_handle"], "lane-2", "agy")

    def test_shared_terminal_worktree_leaves_on_board_state_when_host_worker_never_settles(self):
        _, attempt, dispatch, manager, copy = self._shared_worktree_attempt(done=True)
        self._real_shared_lane_record(dispatch)
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=lambda _line: None)
        dispatcher.manage_sessions()
        removed = dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt])
        self.assertFalse(copy.exists())
        self.assertEqual((self.orca.releases, self.orca.stops, self.orca.closed), ([], [], []))

    def test_shared_terminal_worktree_is_kept_for_working_question_or_user_kept(self):
        for change in ({"activity": "working"}, {"agent_wait": {"reason": "question"}},
                       {"retained_reason": "user_kept"}):
            with self.subTest(change=change):
                _, attempt, dispatch, manager, copy = self._shared_worktree_attempt(done=True)
                self._real_shared_lane_record(dispatch)
                self.orca.dispatches[dispatch].update(change)
                dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager,
                                        log=lambda _line: None)
                dispatcher.manage_sessions()
                self.assertEqual(dispatcher.manage_worktrees(), [])
                self.assertEqual(self.seed.get_attempt(attempt)["worktree"]["state"], "captured")
                self.assertTrue(copy.is_dir())

    def test_shared_terminal_worktree_is_kept_while_card_is_not_done(self):
        _, attempt, _, manager, copy = self._shared_worktree_attempt(done=False, activity="done")
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=lambda _line: None)
        dispatcher.manage_sessions()
        self.assertEqual(dispatcher.manage_worktrees(), [])
        self.assertEqual(self.seed.get_attempt(attempt)["worktree"]["state"], "captured")
        self.assertTrue(copy.is_dir())
        self.assertEqual(len(self.orca.worktrees), 1)

    def test_automatic_hold_reason_is_logged_once_until_it_changes(self):
        task, attempt, _ = self.marked(done=False)
        self.share(attempt)
        self.service.collect_now()
        hold_logs = [line for line in self.logs if attempt in line]
        self.assertEqual(len(hold_logs), 1)
        self.assertIn("unfinished card", hold_logs[0])

        # Repeating with the same hold reason produces no duplicate log line.
        self.service.collect_now()
        self.assertEqual([line for line in self.logs if attempt in line], hold_logs)

        # Completing the remaining user step changes the hold reason to shared agent terminal.
        extra_step = self.seed.get_task(task)["steps"][-1]["step_id"]
        self.seed.remove_step(task, extra_step)
        self.service.collect_now()
        hold_logs = [line for line in self.logs if attempt in line]
        self.assertEqual(len(hold_logs), 2)
        self.assertIn("shared agent terminal", hold_logs[1])

        # Backoff ("waiting for host retry") and subsequent identical host checks do not spam logs.
        self.service.collect_now()
        self.assertEqual([line for line in self.logs if attempt in line], hold_logs)
        now = datetime.now(timezone.utc) + timedelta(hours=1)
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, clock=lambda: now, log=self.logs.append)
        dispatcher.manage_sessions()
        self.assertEqual([line for line in self.logs if attempt in line], hold_logs)

    def _waiting_shared_attempt(self, **record):
        """A reused agy terminal that stopped at its "/artifact to review" prompt."""
        _, attempt, dispatch, manager, copy = self._shared_worktree_attempt(done=True, activity="waiting")
        self.orca.dispatches[dispatch].update({"agent_wait": {"source": "hook"}, **record})
        logs = []
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=logs.append)
        dispatcher.manage_sessions()
        return attempt, dispatch, copy, dispatcher, logs

    def test_settled_worker_at_a_prompt_does_not_hold_its_worktree(self):
        for state in ("succeeded", "failed"):
            with self.subTest(state=state):
                attempt, _, copy, dispatcher, logs = self._waiting_shared_attempt(state=state)
                self.assertEqual([r["attempt_id"] for r in dispatcher.manage_worktrees()], [attempt])
                self.assertFalse(copy.exists())
                self.assertEqual([line for line in logs if "worktree" in line], [])
                # The shared terminal itself is never closed.
                self.assertEqual((self.orca.releases, self.orca.stops, self.orca.closed), ([], [], []))
                self.assertEqual(self.seed.session_mark(attempt), "kept_open")

    def test_unanswered_inbox_question_holds_the_worktree_of_a_settled_worker(self):
        attempt, dispatch, copy, dispatcher, logs = self._waiting_shared_attempt(state="succeeded")
        self.orca.add_inbox_message(self.orca.dispatches[dispatch]["run_id"], "question", "Which one?",
                                    dispatch_id=dispatch)
        self.assertEqual(dispatcher.manage_worktrees(), [])
        self.assertTrue(copy.is_dir())
        self.assertEqual([line for line in logs if "worktree" in line],
                         [f"worktree cleanup held {attempt}: open question"])

    def test_running_worker_at_a_prompt_holds_the_worktree(self):
        for record in ({"state": "running"}, {"state": "succeeded", "status": "dispatched"}):
            with self.subTest(record=record):
                attempt, _, copy, dispatcher, _ = self._waiting_shared_attempt(**record)
                self.assertEqual(dispatcher.manage_worktrees(), [])
                self.assertTrue(copy.is_dir())
                self.assertEqual(self.seed.worktree_hold(attempt), "agent waiting for input")

    def test_an_owned_session_at_a_prompt_is_not_closed(self):
        _, attempt, dispatch = self.marked()
        self.orca.dispatches[dispatch]["agent_wait"] = {"source": "hook"}
        (row,) = self.apply()
        self.assertEqual((row["action"], row["reason"]), ("leave", "agent waiting for input"))
        self.assertEqual(self.orca.releases, [])
        self.orca.dispatches[dispatch]["terminal_state"] = "released"
        self.assertEqual(self.apply()[0]["action"], "clear mark")
        self.assertEqual(self.seed.session_mark(attempt), "released")

    def test_worktree_hold_is_logged_on_change_and_shown_by_the_cleanup_command(self):
        attempt, dispatch, _, dispatcher, logs = self._waiting_shared_attempt(state="running")

        def held():
            return [line for line in logs if line.startswith("worktree cleanup held")]

        dispatcher.manage_worktrees()
        dispatcher.manage_worktrees()
        self.assertEqual(held(), [f"worktree cleanup held {attempt}: agent waiting for input"])
        (self.home / board_signin.FILE_NAME).write_text(json.dumps({board_signin.KEY: self.token}))
        shown = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board",
             "sessions", "cleanup", "--url", self.service.origin],
            env={"PYTHONPATH": str(SRC)}, capture_output=True, text=True, timeout=15,
        )
        self.assertIn("(shared agent terminal; working copy held: agent waiting for input)", shown.stdout)

        self.orca.dispatches[dispatch].update(state="succeeded", retained_reason="user_kept")
        dispatcher.manage_worktrees()
        self.assertEqual(held()[1:], [f"worktree cleanup held {attempt}: user keep-open"])
        self.orca.dispatches[dispatch]["retained_reason"] = None
        self.assertEqual(len(dispatcher.manage_worktrees()), 1)
        self.assertIsNone(self.seed.worktree_hold(attempt))
        self.assertIsNone(self.preview()[0]["worktree_hold"])
        self.assertEqual(len(held()), 2)

    def test_a_failed_worktree_removal_is_logged_by_code_without_host_paths(self):
        attempt, _, copy, dispatcher, logs = self._waiting_shared_attempt(state="succeeded")
        with patch.object(WorktreeManager, "remove", side_effect=TransportError(f"cannot remove {copy}", code="timeout")):
            dispatcher.manage_worktrees()
            dispatcher.manage_worktrees()
        self.assertEqual([line for line in logs if "worktree" in line],
                         [f"worktree cleanup held {attempt}: removal failed (timeout)"])

    def test_an_open_card_does_not_report_a_worktree_hold(self):
        _, attempt, _, manager, _ = self._shared_worktree_attempt(done=False)
        logs = []
        Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=logs.append).manage_worktrees()
        self.assertEqual(logs, [])
        self.assertIsNone(self.seed.worktree_hold(attempt))

    def test_a_copy_the_sweep_never_removes_still_reports_why(self):
        for state, reason in (("needs_attention", "working copy needs attention"),
                              ("kept", "working copy kept for the user")):
            for mark in ("kept_open", "released"):
                with self.subTest(state=state, mark=mark):
                    _, attempt, _, manager, copy = self._shared_worktree_attempt(done=True)
                    self.seed.set_session_mark(attempt, mark)
                    if state == "kept":
                        manager.keep(attempt)
                    else:
                        manager._attention(attempt, "the changes are larger than 5 MB")
                    logs = []
                    dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager,
                                            log=logs.append)
                    self.assertEqual(dispatcher.manage_worktrees(), [])
                    self.assertEqual(dispatcher.manage_worktrees(), [])
                    self.assertEqual(logs, [f"worktree cleanup held {attempt}: {reason}"])
                    for rows in (self.preview(), self.apply()):
                        (row,) = [row for row in rows if row["attempt_id"] == attempt]
                        self.assertEqual((row["mark"], row["action"], row["worktree_hold"]), (mark, "leave", reason))
                    self.assertTrue(copy.is_dir())
                    self.assertEqual(self.seed.session_mark(attempt), mark)
                    self.assertEqual(self.orca.releases, [])

    def test_copies_held_after_their_session_closed_do_not_use_up_automatic_batches(self):
        held = []
        for _ in range(7):
            _, attempt, _, manager, _ = self._shared_worktree_attempt(done=True)
            manager.keep(attempt)
            self.seed.set_session_mark(attempt, "released")
            held.append(attempt)
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=lambda _l: None)
        dispatcher.manage_worktrees()
        _, waiting, _ = self.marked()
        rows = dispatcher.cleanup_sessions(apply=True, automatic=True)["sessions"]
        self.assertEqual([row["attempt_id"] for row in rows], [waiting])
        self.assertEqual([row["attempt_id"] for row in self.apply()], held)
        manager.remove(held[0])
        self.assertEqual([row["attempt_id"] for row in self.apply()], held[1:])

    def test_a_copy_held_by_its_open_session_names_what_holds_the_session(self):
        _, attempt, dispatch, manager, _ = self._shared_worktree_attempt(done=True)
        self.seed.store.execute_write(
            "UPDATE attempt_events SET evidence_json = json_remove(evidence_json, '$.ref.reused_terminal')"
            " WHERE attempt_id = ?", (attempt,))
        self.orca.dispatches[dispatch].update(ownership="owned", agent_wait={"source": "hook"})
        dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager, log=lambda _l: None)
        self.seed.set_session_hold(attempt, "unfinished card")  # left from before the card was done
        dispatcher.manage_worktrees()
        self.assertEqual(self.seed.worktree_hold(attempt), "session still open")
        dispatcher.manage_sessions()
        dispatcher.manage_worktrees()
        self.assertEqual(self.seed.worktree_hold(attempt), "session still open (agent waiting for input)")

    def test_a_gone_terminal_that_never_settled_keeps_its_mark_while_it_shows_a_wait(self):
        _, attempt, dispatch = self.marked()
        self.orca.dispatches[dispatch].update(state="running", terminal_state="released", agent_wait={"source": "hook"})
        (row,) = self.apply()
        self.assertEqual((row["action"], row["reason"]), ("leave", "agent waiting for input"))
        self.assertEqual(self.seed.session_mark(attempt), "kept_open")

    def test_a_lost_copy_is_reported_missing_and_its_record_can_be_removed(self):
        for state in ("needs_attention", "kept"):
            with self.subTest(state=state):
                _, attempt, _, manager, copy = self._shared_worktree_attempt(done=True)
                if state == "kept":
                    manager.keep(attempt)
                else:
                    manager._attention(attempt, "the changes are larger than 5 MB")
                self.seed.set_session_mark(attempt, "released")
                subprocess.run(["git", "-C", str(self.repo_a), "worktree", "remove", "--force", str(copy)],
                               check=True, capture_output=True)
                logs = []
                dispatcher = Dispatcher(self.seed, {"orca-orchestration": self.worker}, worktrees=manager,
                                        log=logs.append)
                dispatcher.manage_worktrees()
                self.assertEqual(logs, [f"worktree cleanup held {attempt}: working copy is missing"])
                (self.home / board_signin.FILE_NAME).write_text(json.dumps({board_signin.KEY: self.token}))
                shown = subprocess.run(
                    [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board",
                     "sessions", "cleanup", "--url", self.service.origin],
                    env={"PYTHONPATH": str(SRC)}, capture_output=True, text=True, timeout=15,
                ).stdout
                (line,) = [line for line in shown.splitlines() if attempt in line]
                self.assertTrue(line.endswith("leave (working copy is missing)"), line)
                self.assertEqual(manager.remove(attempt, force=True)["state"], "removed")
                self.assertNotIn(attempt, [row["attempt_id"] for row in self.preview()])
