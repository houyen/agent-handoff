"""The service must keep serving SQLite requests while a host operation waits."""

import http.client
import json
import os
import signal
import subprocess
import sys
from time import monotonic

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
from random import Random
from time import sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import attempt_worktrees
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.intents import NotStalled
from agent_handoff.service import AgentHandoffService, Principal
from agent_handoff.transport import TargetKind
from agent_handoff.worktree_manager import WorktreeManager
from support import SRC, TempDirTestCase, add_worktree, git, make_git_repo
from test_board_actions import ServiceCase, TARGET


class HostLockTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.entered = Event()
        self.resume = Event()
        self.worker = ThreadPoolExecutor(max_workers=3)
        self.addCleanup(self.worker.shutdown)
        self.addCleanup(self.resume.set)
        self.host_board = None

        def factory(board):
            self.host_board = board
            return Dispatcher(board, {"fake": self.fake})

        self.service._dispatcher_factory = factory
        self.fake.describe = self.guarded(self.fake.describe)
        self.fake.send = self.guarded(self.fake.send)

    def guarded(self, operation):
        def call(*args, **kwargs):
            self.assertFalse(self.service.lock._is_owned())
            self.assertFalse(self.host_board.store.conn.in_transaction)
            return operation(*args, **kwargs)

        return call

    def block(self):
        self.entered.set()
        self.assertTrue(self.resume.wait(10), "test did not release the fake host")

    def start_blocked(self, operation):
        future = self.worker.submit(operation)
        self.assertTrue(self.entered.wait(2), "operation never reached the fake host")
        self.addCleanup(self.resume.set)
        return future

    def queue(self, task, step):
        return self.seed.submit_intent(task, step, TARGET)["attempt_ids"][0]

    def started(self, task, step):
        attempt = self.queue(task, step)
        self.service._run_dispatcher()
        return attempt

    def pending_requests(self, task, step, finishing):
        def responsive(method, path, body=None):
            return self.worker.submit(self.result, method, path, body).result(timeout=.5)

        responsive("GET", "/api/board")
        responsive("GET", f"/api/tasks/{task}")
        responsive("GET", f"/api/attempts/{finishing}")
        responsive("GET", "/api/quota")
        responsive("POST", "/api/tasks", {
            "repo_path": str(self.repo_a), "title": "another card", "event_id": "create-while-blocked",
            "open_workspace": False,
        })
        responsive("POST", f"/api/tasks/{task}/comments", {"body": "host is waiting"})
        queued = responsive("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "event_id": "send-while-blocked", "target": TARGET, "text": "queue it",
        })["attempt_ids"][0]
        withdrawn = responsive("POST", f"/api/attempts/{queued}/abandon", {})
        self.assertEqual(withdrawn["state"], "cancelled")
        done = responsive("POST", f"/api/attempts/{finishing}/complete", {"outcome": "succeeded"})
        self.assertEqual(done["state"], "succeeded")

    def test_database_requests_are_responsive_during_collection(self):
        task, (first, second) = self.make_card(steps=2)
        finishing = self.started(task, first)

        def completion(*_):
            self.block()
            return "failed", {"via": "late host report"}

        self.fake.completion = self.guarded(completion)
        collect = self.start_blocked(self.service.collect_now)
        try:
            self.pending_requests(task, second, finishing)
        finally:
            self.resume.set()
        self.assertEqual(collect.result(2), [])
        self.assertEqual(self.seed.get_attempt(finishing)["state"], "succeeded")
        self.assertEqual(self.service.collect_now(), [])

    def test_database_requests_are_responsive_during_send(self):
        task, (first, second, third) = self.make_card(steps=3)
        finishing = self.started(task, first)
        sending = self.queue(task, second)
        send = self.fake.send

        def blocked_send(*args):
            self.block()
            return send(*args)

        self.fake.send = self.guarded(blocked_send)
        dispatch = self.start_blocked(self.service._run_dispatcher)
        try:
            self.pending_requests(task, third, finishing)
            error = self.worker.submit(
                self.error_code, "POST", f"/api/attempts/{sending}/abandon", {}, status=400
            ).result(.5)
            self.assertEqual(error, "not_stalled")
        finally:
            self.resume.set()
        self.assertEqual(dispatch.result(2), [{"attempt_id": sending, "state": "running"}])
        self.assertEqual(self.fake.delivery_count(TARGET["session_ref"]), 2)

    def test_an_agent_that_finishes_before_the_send_returns_keeps_its_outcome(self):
        task, (step,) = self.make_card()
        attempt = self.queue(task, step)
        send = self.fake.send

        def delivered_then_blocked(*args):
            receipt = send(*args)
            self.block()
            return receipt

        self.fake.send = self.guarded(delivered_then_blocked)
        dispatch = self.start_blocked(self.service._run_dispatcher)
        finishing = self.worker.submit(
            self.result, "POST", f"/api/attempts/{attempt}/complete", {"outcome": "succeeded"}
        )
        self.worker.submit(self.result, "GET", "/api/board").result(.5)
        self.resume.set()
        dispatch.result(2)
        self.assertEqual(finishing.result(2)["state"], "succeeded")

    def test_claim_and_withdraw_race_over_two_hundred_attempts(self):
        who = Principal("user")
        jitter = Random(5)
        outcomes = set()
        for round_no in range(200):
            delay = jitter.uniform(.006, .012)
            task, (step,) = self.make_card()
            attempt = self.queue(task, step)
            start = Barrier(2)
            send = self.fake.send
            delivered = Event()

            def dispatch():
                start.wait(2)
                if round_no % 2:
                    sleep(delay)
                return self.service._run_dispatcher()

            def withdraw():
                start.wait(2)
                if not round_no % 2:
                    sleep(delay)
                try:
                    return self.service._post_abandon(who, {}, {}, attempt)["state"]
                except NotStalled:
                    return None

            def checked_send(*args):
                delivered.set()
                return send(*args)

            with patch.object(self.fake, "send", side_effect=checked_send):
                sending = self.worker.submit(dispatch)
                withdrawing = self.worker.submit(withdraw)
                state = withdrawing.result(2)
                handled = sending.result(2)
            self.assertEqual(self.seed.get_attempt(attempt)["state"], state or "running")
            self.assertEqual(bool(handled), delivered.is_set())
            self.assertNotEqual(state == "cancelled", delivered.is_set())
            outcomes.add(state or "running")
        self.assertEqual(outcomes, {"running", "cancelled"})

    def test_collect_drops_stale_running_result_after_cancel(self):
        task, (step,) = self.make_card()
        self.fake.unobserved_refs.add(TARGET["session_ref"])
        attempt = self.started(task, step)

        def completion(*_):
            self.block()
            return "running", {"via": "late host report"}

        self.fake.completion = self.guarded(completion)
        collect = self.start_blocked(self.service.collect_now)
        try:
            self.seed.transition_attempt(attempt, "cancelled", {"via": "another connection"})
            self.worker.submit(self.result, "GET", "/api/board").result(.5)
        finally:
            self.resume.set()
        self.assertEqual(collect.result(2), [])
        self.assertEqual(self.seed.get_attempt(attempt)["state"], "cancelled")
        self.assertEqual(self.service.collect_now(), [])

    def test_collect_drops_a_stall_observation_made_before_completion(self):
        task, (step,) = self.make_card()
        send = self.fake.send
        self.fake.send = lambda *args: replace(send(*args), ref={"run_id": "run"})
        attempt = self.started(task, step)

        def observe(_):
            self.block()
            return {"idle": True, "state": "ready", "stage": "idle"}

        self.fake.observe = self.guarded(observe)
        collect = self.start_blocked(self.service.collect_now)
        try:
            self.result("POST", f"/api/attempts/{attempt}/complete", {"outcome": "succeeded"})
        finally:
            self.resume.set()
        collect.result(2)
        self.assertIsNone(self.seed.stall_state(attempt))
        self.assertEqual(self.service.collect_now(), [])

    def test_abandon_waits_for_collection_then_stops_the_stalled_worker(self):
        task, (step,) = self.make_card()
        send = self.fake.send
        self.fake.send = lambda *args: replace(send(*args), ref={"run_id": "run"})
        attempt = self.started(task, step)
        stopped = []
        self.fake.stop = self.guarded(stopped.append)
        self.seed.set_stall_state(attempt, {"first_idle": "2026-12-13T08:00:00+00:00",
                                            "last_seen": "2026-12-13T08:05:00+00:00", "flagged": True})

        def completion(*_):
            self.block()
            return None

        self.fake.completion = self.guarded(completion)
        collect = self.start_blocked(self.service.collect_now)
        abandon = self.worker.submit(self.result, "POST", f"/api/attempts/{attempt}/abandon", {})
        try:
            self.worker.submit(self.result, "GET", "/api/board").result(.5)
            self.assertFalse(abandon.done())
        finally:
            self.resume.set()
        self.assertEqual(collect.result(2), [])
        self.assertEqual(abandon.result(2)["state"], "cancelled")
        self.assertEqual(stopped, [{"run_id": "run"}])
        self.assertEqual(self.service.collect_now(), [])

    def test_completion_during_abandon_does_not_close_the_session_again(self):
        task = self.seed.create_task(self.repo_a, "Review")["task_id"]
        step = self.seed.add_step(task, "Write a report", "researcher")["step_id"]
        send = self.fake.send
        self.fake.send = lambda *args: replace(send(*args), ref={"run_id": "run", "dispatch_id": "dispatch"})
        attempt = self.started(task, step)
        self.add_csv(task)
        self.seed.set_stall_state(attempt, {"first_idle": "2026-12-13T08:00:00+00:00",
                                            "last_seen": "2026-12-13T08:05:00+00:00", "flagged": True})
        self.fake.stop = self.guarded(lambda _: self.block())
        self.fake.settled = self.guarded(lambda _: True)
        releases = []
        self.fake.release = self.guarded(releases.append)
        abandon = self.start_blocked(lambda: self.result("POST", f"/api/attempts/{attempt}/abandon", {}))
        try:
            done = self.worker.submit(
                self.result, "POST", f"/api/attempts/{attempt}/complete", {"outcome": "succeeded"}
            ).result(.5)
            self.assertEqual(done["state"], "succeeded")
        finally:
            self.resume.set()
        self.assertEqual(abandon.result(2)["state"], "succeeded")
        self.service.collect_now()
        self.assertEqual(releases, [])
        self.assertTrue(self.seed.get_attempt(attempt)["session"]["released"])

    def test_close_racing_collect_releases_only_once(self):
        task = self.seed.create_task(self.repo_a, "Review")["task_id"]
        step = self.seed.add_step(task, "Write a report", "researcher")["step_id"]
        send = self.fake.send
        self.fake.send = lambda *args: replace(
            send(*args), ref={"run_id": "run", "dispatch_id": "dispatch"}
        )
        attempt = self.started(task, step)
        self.add_csv(task)
        self.seed.complete_attempt(attempt, "succeeded", {})
        released = []

        def settled(_):
            self.block()
            return True

        self.fake.settled = self.guarded(settled)
        self.fake.release = self.guarded(released.append)
        collect = self.start_blocked(self.service.collect_now)
        closing = self.worker.submit(
            self.error_code, "POST", f"/api/attempts/{attempt}/close-session", {}, status=400
        )
        self.resume.set()
        collect.result(2)
        self.assertEqual(closing.result(2), "session_released")
        self.assertEqual(len(released), 1)

    def test_git_apply_does_not_hold_request_lock_or_transaction(self):
        task, _ = self.make_card()
        path = self.tmp / "changes.diff"
        path.write_text("fake patch", encoding="utf-8")
        artifact = self.seed.add_artifact(task, path, "diff")["artifact_id"]

        original = Board.apply_diff_artifact

        def apply_artifact(board, *args, **kwargs):
            self.host_board = board
            return original(board, *args, **kwargs)

        def apply(*_, on_applied):
            self.block()
            on_applied([])
            return []

        with (patch.object(Board, "apply_diff_artifact", apply_artifact),
              patch("agent_handoff.board.apply_diff.apply_patch", side_effect=self.guarded(apply))):
            changing = self.start_blocked(lambda: self.result(
                "POST", f"/api/artifacts/{artifact}/versions/1/apply", {"event_id": "apply"}
            ))
            try:
                self.worker.submit(self.result, "GET", "/api/board").result(.5)
            finally:
                self.resume.set()
            self.assertTrue(changing.result(2)["applied"])

    def test_worktree_remove_waits_for_capture_and_only_removes_once(self):
        task, (step,) = self.make_card()
        attempt = self.started(task, step)
        worktree = self.tmp / "worktree"
        worktree.mkdir()
        with self.seed.store.transaction() as conn:
            attempt_worktrees.register(conn, attempt, "worktree", str(worktree), None, str(self.repo_a), "base")
        self.seed.complete_attempt(attempt, "succeeded", {})
        removed = []

        def remove(path):
            row = attempt_worktrees.get(self.host_board.store.conn, attempt)
            self.assertEqual(row["state"], "captured")
            self.assertIsNotNone(row["diff_artifact_id"])
            removed.append(path)

        def factory(board):
            self.host_board = board
            manager = WorktreeManager(board, None, "test")
            manager._host = SimpleNamespace(remove=self.guarded(remove))
            return Dispatcher(board, {"fake": self.fake}, worktrees=manager)

        def diff(*_):
            self.block()
            return b"worktree diff"

        self.service._dispatcher_factory = factory
        with (patch("agent_handoff.worktree_manager.snapshot_tree", self.guarded(lambda _: "tree")),
              patch("agent_handoff.worktree_manager.diff_between", self.guarded(diff)),
              patch("agent_handoff.worktree_manager.ignored_files", self.guarded(lambda _: []))):
            collect = self.start_blocked(self.service.collect_now)
            removing = self.worker.submit(self.result, "POST", f"/api/attempts/{attempt}/worktree/remove", {})
            try:
                self.worker.submit(self.result, "GET", "/api/board").result(.5)
                self.assertFalse(removing.done())
                self.assertEqual(removed, [])
            finally:
                self.resume.set()
            collect.result(2)
            self.assertEqual(removing.result(2)["state"], "removed")
        self.assertEqual(removed, [str(worktree)])

    def test_another_service_writer_can_outlast_sqlite_busy_timeout(self):
        task, _ = self.make_card()
        self.service.board.store.conn.execute("PRAGMA busy_timeout=30")

        def write():
            with self.service._operation_board() as board, board.store.transaction() as conn:
                conn.execute("UPDATE tasks SET title = 'Updated' WHERE task_id = ?", (task,))
                self.block()

        writing = self.start_blocked(write)
        comment = self.worker.submit(self.result, "POST", f"/api/tasks/{task}/comments", {"body": "comment"})
        try:
            # The SQLite timeout expires while the second writer is still waiting for the service gate.
            with self.assertRaises(TimeoutError):
                comment.result(.15)
        finally:
            self.resume.set()
        writing.result(2)
        comment.result(2)

    def test_stop_drains_the_send_and_does_not_claim_next_attempt(self):
        task, (step, next_step) = self.make_card(steps=2)
        attempt = self.queue(task, step)
        queued = self.queue(task, next_step)
        send = self.fake.send

        def blocked_send(*args):
            self.block()
            return send(*args)

        self.fake.send = self.guarded(blocked_send)
        dispatch = self.start_blocked(self.service._run_dispatcher)
        try:
            stopping = self.worker.submit(self.service.stop)
            self.assertTrue(self.service._stopping.wait(2))
            with self.assertRaises(TimeoutError):
                stopping.result(.2)
        finally:
            self.resume.set()
        stopping.result(2)
        self.assertEqual(dispatch.result(2), [{"attempt_id": attempt, "state": "running"}])
        self.assertEqual(self.seed.get_attempt(queued)["state"], "queued")

    def test_card_creation_defers_workspace_open(self):
        task, (step,) = self.make_card()
        self.started(task, step)
        self.service.workspace_opener = lambda repo_id: {"status": "opened"}
        def completion(*_):
            self.block(); return None
        self.fake.completion = completion
        collect = self.start_blocked(self.service.collect_now)
        post = self.worker.submit(self.result, "POST", "/api/tasks",
                                  {"repo_path": str(self.repo_a), "title": "new", "event_id": "p1"})
        try:
            created = post.result(.5)
            self.assertEqual(created["workspace"], {"status": "opening", "repo_id": created["repo_id"]})
        finally:
            self.resume.set()
        collect.result(5)

    def test_shutdown_logs_a_workspace_open_waiting_for_the_host(self):
        opener = Mock(return_value={"status": "opened"})
        self.service.workspace_opener = opener
        scheduled = Event()
        start_open = self.service._open_workspace_in_background

        def track_open(*args):
            start_open(*args)
            scheduled.set()

        with patch.object(self.service, "_open_workspace_in_background", track_open), self.service.host_lock:
            created = self.result("POST", "/api/tasks", {
                "repo_path": str(self.repo_a), "title": "waiting", "event_id": "workspace-waiting",
            })
            self.assertEqual(created["workspace"]["status"], "opening")
            self.assertTrue(scheduled.wait(2))
            self.service.stop()
        opener.assert_not_called()
        self.assertEqual([line for line in self.logs if line.startswith("workspace open")],
                         [f"workspace open skipped for {created['repo_id']}: service stopping"])

    def test_unblock_is_responsive_during_collection(self):
        task, (step,) = self.make_card()
        self.started(task, step)
        self.service._agent_registry = SimpleNamespace(clear_blocked=lambda *a, **k: None)
        def completion(*_):
            self.block(); return None
        self.fake.completion = completion
        collect = self.start_blocked(self.service.collect_now)
        post = self.worker.submit(self.result, "POST", "/api/agents/x/unblock", {})
        try:
            self.assertTrue(post.result(.5)["unblocked"])
        finally:
            self.resume.set()
        collect.result(5)

    def _finished_with_check(self, role="implementer"):
        task = self.seed.create_task(self.repo_a, "Check")["task_id"]
        step = self.seed.add_step(task, "s", role, acceptance=[
            {"text": "where", "check": "machine", "run": ["pwd"]}])["step_id"]
        send = self.fake.send
        self.fake.send = lambda *a: replace(send(*a), ref={"run_id": "run", "dispatch_id": "d"})
        attempt = self.started(task, step)
        return task, step, attempt

    def _restart_with_a_stale_claim(self, **options):
        """A service that starts while an attempt is still `claimed` by a sender that is gone, and another is queued."""
        task, (first, second) = self.make_card(steps=2)
        stuck = self.queue(task, first)
        self.seed.claim_next("gone")
        self.assertEqual(self.seed.get_attempt(stuck)["state"], "claimed")
        self.fake.add_target("agent-2", TargetKind.CODEX_AGENT)
        other = self.seed.submit_intent(
            task, second, {"adapter": "fake", "session_ref": "agent-2"}
        )["attempt_ids"][0]
        self.service.stop()
        prepare = options.pop("prepare", lambda: None)

        def factory(board):
            prepare()
            self.host_board = board
            return Dispatcher(board, {"fake": self.fake})

        self.service = AgentHandoffService(self.home, dispatcher_factory=factory, log=lambda _: None, **options)
        self.addCleanup(self.service.stop)
        self.service.start()
        return stuck, other

    def _complete(self, attempt):
        return self.request("POST", f"/api/attempts/{attempt}/complete", {"outcome": "succeeded"},
                            token=self.service.user_token)[0]

    def test_an_attempt_the_host_cannot_answer_for_does_not_hold_back_other_sends(self):
        self.fake.reconcile = Mock(side_effect=TransportError("no dispatch", code="not_found"))
        stuck, other = self._restart_with_a_stale_claim(auto_dispatch=True, collect_interval=.05)
        deadline = monotonic() + 5
        while self.seed.get_attempt(other)["state"] in ("queued", "claimed") and monotonic() < deadline:
            sleep(.02)
        self.assertEqual(self.seed.get_attempt(other)["state"], "running")
        self.assertEqual(self.seed.get_attempt(stuck)["state"], "unknown_sent")
        self.assertEqual(self.fake.delivery_count(TARGET["session_ref"]), 0)
        self.assertEqual(self._complete(stuck), 200)

    def test_a_result_reported_before_recovery_is_kept(self):
        stuck, _ = self._restart_with_a_stale_claim(prepare=lambda: self.resume.wait(5))
        self.assertEqual(self._complete(stuck), 200)
        self.resume.set()
        self.service._run_dispatcher()
        self.assertEqual(self.seed.get_attempt(stuck)["state"], "succeeded")
        self.assertEqual(self.fake.delivery_count(TARGET["session_ref"]), 0)

    def test_a_result_reported_during_recovery_is_kept_without_waiting(self):
        reconcile = self.fake.reconcile

        def blocked_reconcile(*args):
            self.block()
            return reconcile(*args)

        self.fake.reconcile = blocked_reconcile
        stuck, _ = self._restart_with_a_stale_claim(auto_dispatch=True)
        self.assertTrue(self.entered.wait(2))
        try:
            self.assertEqual(self.worker.submit(self._complete, stuck).result(.5), 200)
        finally:
            self.resume.set()
        self.service._run_dispatcher(recovery_only=True)
        self.assertEqual(self.seed.get_attempt(stuck)["state"], "succeeded")
        self.assertEqual(self.fake.delivery_count(TARGET["session_ref"]), 0)

    def test_rerun_before_removal_keeps_the_worktree(self):
        task, step, attempt = self._finished_with_check()
        wt = self.tmp / "wt"; wt.mkdir()
        with self.seed.store.transaction() as conn:
            attempt_worktrees.register(conn, attempt, "wt", str(wt), None, str(self.repo_a), "base")
        self.seed.complete_attempt(attempt, "succeeded", {})
        removed, events, armed = [], [], [False]
        def factory(board):
            self.host_board = board
            m = WorktreeManager(board, None, "t")
            m._host = SimpleNamespace(remove=lambda p: (events.append("REMOVE"), removed.append(p)))
            return Dispatcher(board, {"fake": self.fake}, worktrees=m)
        self.service._dispatcher_factory = factory
        def observe(_):
            if armed[0]:
                self.block()
            return {"idle": True, "state": "succeeded", "stage": "done"}
        self.fake.observe = observe
        with patch("agent_handoff.worktree_manager.snapshot_tree", lambda *_a, **_k: "tree"), \
             patch("agent_handoff.worktree_manager.diff_between", lambda *_a, **_k: b"diff"):
            self.service.collect_now()      # saves diff, runs the check in the working copy
            self.assertEqual(removed, [])
            self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "passed")
            armed[0] = True
            collect = self.start_blocked(self.service.collect_now)   # step judged done; now asking the host
            status, _, data = self.request("POST", f"/api/attempts/{attempt}/checks/0/rerun", {"event_id": "rr"})
            events.append(f"rerun-accepted:{status}")
            st = self.seed.get_attempt(attempt)["checks"][0]["status"]
            self.resume.set(); collect.result(5)
        self.assertEqual(events, ["rerun-accepted:200"])
        self.assertEqual(st, "pending")
        self.assertEqual(removed, [], "working copy removed although a criterion that runs in it was pending")
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["tail"].strip(), str(wt.resolve()))

    def test_rerun_before_release_keeps_the_writer_session(self):
        task, step, attempt = self._finished_with_check()
        self.add_csv(task)
        self.seed.complete_attempt(attempt, "succeeded", {})
        released, armed = [], [False]
        self.fake.release = released.append
        def settled(_):
            if armed[0]:
                self.block()
            return True
        self.fake.settled = settled
        self.service.collect_now()   # marks writer_open, runs the check
        self.assertEqual(released, [])
        armed[0] = True
        collect = self.start_blocked(self.service.collect_now)
        status, _, data = self.request("POST", f"/api/attempts/{attempt}/checks/0/rerun", {"event_id": "rr"})
        self.assertEqual(status, 200, data)
        self.resume.set(); collect.result(5)
        self.assertEqual(released, [], "writer session released after the step stopped being done")

    def test_shutdown_drains_accepted_completion(self):
        task, (step,) = self.make_card()
        attempt = self.queue(task, step)
        send = self.fake.send
        def blocked(*a):
            r = send(*a); self.block(); return r
        self.fake.send = blocked
        dispatch = self.start_blocked(self.service._run_dispatcher)
        done = self.worker.submit(self.request, "POST", f"/api/attempts/{attempt}/complete", {"outcome": "succeeded"})
        try:
            with self.assertRaises(TimeoutError):
                done.result(.2)
            stopping = self.worker.submit(self.service.stop)
            self.assertTrue(self.service._stopping.wait(2))
        finally:
            self.resume.set()
        dispatch.result(5)
        status, _, data = done.result(5)
        self.assertEqual(status, 200, data)
        stopping.result(5)
        self.assertEqual(self.seed.get_attempt(attempt)["state"], "succeeded")

    def test_target_git_lookup_leaves_board_responsive(self):
        from agent_handoff import repos

        outside = self.tmp / "unregistered"
        outside.mkdir()
        self.service._targets_provider = lambda: {"repo_id": self.service.repo_id_for_path(str(outside))}

        def slow_git(*args):
            self.block()
            return None

        with patch.object(repos, "_git", slow_git):
            targets = self.start_blocked(lambda: self.result("GET", "/api/targets"))
            try:
                self.worker.submit(self.result, "GET", "/api/board").result(.5)
            finally:
                self.resume.set()
            self.assertIsNone(targets.result(5)["repo_id"])

    def test_claimed_completion_does_not_wait_for_host_lock_after_send(self):
        task, (step,) = self.make_card()
        attempt = self.queue(task, step)
        send = self.fake.send

        def blocked_send(*args):
            self.block()
            return send(*args)

        self.fake.send = blocked_send
        receipt_recorded, resume_dispatch = Event(), Event()
        run_once = Dispatcher.run_once

        def hold_after_receipt(dispatcher, *args):
            result = run_once(dispatcher, *args)
            receipt_recorded.set()
            self.assertTrue(resume_dispatch.wait(5))
            return result

        with patch.object(Dispatcher, "run_once", hold_after_receipt):
            dispatch = self.start_blocked(self.service._run_dispatcher)
            try:
                finishing = self.worker.submit(
                    self.result, "POST", f"/api/attempts/{attempt}/complete", {"outcome": "succeeded"}
                )
                with self.assertRaises(TimeoutError):
                    finishing.result(.2)
                self.resume.set()
                self.assertTrue(receipt_recorded.wait(2))
                self.assertEqual(finishing.result(.5)["state"], "succeeded")
            finally:
                self.resume.set()
                resume_dispatch.set()
            dispatch.result(5)

    def test_unblock_discards_an_in_flight_pause_diagnosis(self):
        from agent_handoff.agents import AgentProfile, AgentRegistry

        registry = AgentRegistry(self.tmp / "test-agents.json")
        registry.add(AgentProfile("agent-1", "codex", model="gpt-5"))
        self.service._agent_registry = registry
        task, (step,) = self.make_card()
        send = self.fake.send
        self.fake.send = lambda *args: replace(send(*args), ref={"dispatch_id": "d"})
        attempt = self.started(task, step)
        self.fake.observe = lambda _: {"idle": True, "state": "accepted", "stage": "waiting"}

        def diagnose(_):
            self.block()
            return {"cause": "signin", "excerpt": "sign in"}

        self.fake.read_stop_cause = diagnose
        self.fake.record_stop_cause = lambda name, ref, cause: registry.block(name, cause["cause"])
        original = self.service._dispatcher_factory

        def factory(board):
            dispatcher = original(board)
            dispatcher.stall_after_seconds = 0
            return dispatcher

        self.service._dispatcher_factory = factory
        collect = self.start_blocked(self.service.collect_now)
        try:
            self.assertTrue(self.worker.submit(self.result, "POST", "/api/agents/agent-1/unblock", {}).result(.5)
                            ["unblocked"])
        finally:
            self.resume.set()
        collect.result(5)
        self.assertEqual(registry.active_blocks("agent-1"), {})
        self.assertEqual(self.seed.get_attempt(attempt)["stalled"]["cause"], "signin")

    def test_rerun_after_removal_starts_uses_checkout_even_if_host_fails(self):
        _, _, attempt = self._finished_with_check()
        wt = self.tmp / "wt"
        wt.mkdir()
        with self.seed.store.transaction() as conn:
            attempt_worktrees.register(conn, attempt, "wt", str(wt), None, str(self.repo_a), "base")
        self.seed.complete_attempt(attempt, "succeeded", {})

        def remove(_):
            self.block()
            raise TransportError("simulated failure", code="failed")

        def factory(board):
            manager = WorktreeManager(board, None, "test")
            manager._host = SimpleNamespace(remove=remove)
            return Dispatcher(board, {"fake": self.fake}, worktrees=manager)

        self.service._dispatcher_factory = factory
        with patch("agent_handoff.worktree_manager.snapshot_tree", return_value="tree"), \
             patch("agent_handoff.worktree_manager.diff_between", return_value=b"diff"), \
             patch("agent_handoff.worktree_manager.ignored_files", return_value=[]):
            self.service.collect_now()
            collect = self.start_blocked(self.service.collect_now)
            try:
                check = self.result("POST", f"/api/attempts/{attempt}/checks/0/rerun", {"event_id": "late"})
                self.assertEqual(check["runs_in"], "checkout")
                self.assertEqual(self.seed.get_attempt(attempt)["worktree"]["state"], "removed")
            finally:
                self.resume.set()
            collect.result(5)
        final = self.seed.get_attempt(attempt)
        self.assertEqual(final["worktree"]["state"], "captured")
        self.assertEqual(final["checks"][0]["tail"].strip(), str(self.repo_a.resolve()))

    def test_shutdown_drains_waiting_keep_and_refuses_new_requests(self):
        _, _, attempt = self._finished_with_check(role="verifier")
        self.fake.completion = lambda *_: self.block()
        collect = self.start_blocked(self.service.collect_now)
        accepted = Event()
        keep_open = self.service._post_keep_open

        def keep(*args):
            accepted.set()
            return keep_open(*args)

        with patch.object(self.service, "_post_keep_open", keep):
            keep_request = self.worker.submit(self.result, "POST", f"/api/attempts/{attempt}/keep-open", {})
            try:
                self.assertTrue(accepted.wait(2))
                stopping = self.worker.submit(self.service.stop)
                self.assertTrue(self.service._stopping.wait(2))
                self.assertEqual(self.error_code("GET", "/api/board", status=503), "stopping")
            finally:
                self.resume.set()
            collect.result(5)
            keep_request.result(5)
            stopping.result(5)
        self.assertTrue(self.seed.keep_open_requested(attempt))


# Use the real serve command and signal handler, swapping only the transport. The
# receipt file belongs to the fake host, so it survives loss of the board process.
_SIGNAL_SERVICE = """
from pathlib import Path
from time import sleep
from types import SimpleNamespace
import subprocess
import sys

from agent_handoff import cli
from agent_handoff.dispatch import Dispatcher
from agent_handoff.transport import Presence, Receipt, ReconcileResult, TargetKind, Tri
from agent_handoff.transport_fake import FakeTransport
from agent_handoff.worktree_manager import WorktreeManager

host = Path(sys.argv[1])
fake = FakeTransport()
fake.add_target("agent-1", TargetKind.CODEX_AGENT)
send = fake.send

def delayed_send(target, text, request_id):
    receipt = send(target, text, request_id)
    with (host / "sends").open("a") as log:
        log.write(request_id + chr(10))
    while not (host / "receipt-ready").exists():
        sleep(.02)
    return receipt

def reconcile(target, request_id):
    if request_id in (host / "sends").read_text().splitlines():
        return ReconcileResult(Presence.DELIVERED, Receipt(request_id, Tri.YES, Tri.YES, Tri.YES, "fake"))
    return ReconcileResult(Presence.UNKNOWN)

fake.send = delayed_send
fake.reconcile = reconcile

def remove(path):
    (host / "removing").touch()
    while not (host / "remove-ready").exists():
        sleep(.02)
    subprocess.run(["git", "-C", path, "worktree", "remove", path], check=True)

def dispatcher(board, *args, **kwargs):
    worktrees = WorktreeManager(board, None, "test")
    worktrees._host = SimpleNamespace(remove=remove)
    return Dispatcher(board, {"fake": fake}, worktrees=worktrees)

cli._make_dispatcher = dispatcher
cli.run(["--home", sys.argv[2], "serve", "--port", "0", "--no-workspace", *sys.argv[3:]])
"""


class ServiceSignalTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_git_repo(self.tmp, "repo")
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.host = self.tmp / "host"
        self.host.mkdir()
        task = self.seed.create_task(self.repo, "card")["task_id"]
        step = self.seed.add_step(task, "write", "implementer", acceptance=[
            {"text": "where", "check": "machine", "run": ["pwd"]}])["step_id"]
        self.attempt = self.seed.submit_intent(task, step, TARGET)["attempt_ids"][0]
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.worker.shutdown)

    def start_process(self, label, *options):
        output = self.tmp / f"{label}.out"
        errors = self.tmp / f"{label}.err"
        with output.open("w") as stdout, errors.open("w") as stderr:
            process = subprocess.Popen(
                [sys.executable, "-c", _SIGNAL_SERVICE, str(self.host), str(self.home), *options],
                env={**os.environ, "PYTHONPATH": str(SRC)}, stdout=stdout, stderr=stderr,
            )
        self.addCleanup(self.stop_process, process)
        self.wait_for(lambda: output.stat().st_size or process.poll() is not None)
        self.assertIsNone(process.poll(), errors.read_text())
        return process, json.loads(output.read_text().splitlines()[0])["result"]

    def stop_process(self, process):
        if process.poll() is None:
            process.kill()
        process.wait(5)

    def wait_for(self, ready):
        deadline = monotonic() + 5
        while not ready():
            self.assertLess(monotonic(), deadline, "condition did not become true")
            sleep(.02)

    def trigger_send(self, info):
        return self.post(info, "/api/dispatch/run", {})[0]

    def post(self, info, path, body):
        connection = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=8)
        token = info["url"].split("#token=")[1]
        try:
            connection.request("POST", path, json.dumps(body), {
                "Content-Type": "application/json", "X-Agent-Handoff-Token": token,
            })
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def send_in_flight(self):
        process, info = self.start_process("first")
        request = self.worker.submit(self.trigger_send, info)
        sends = self.host / "sends"
        self.wait_for(lambda: sends.exists() and sends.stat().st_size)
        return process, request, sends

    def state(self):
        return self.seed.get_attempt(self.attempt)["state"]

    def test_sigterm_drains_send_before_process_exits(self):
        process, request, sends = self.send_in_flight()
        process.send_signal(signal.SIGTERM)
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                process.wait(.3)
        finally:
            (self.host / "receipt-ready").touch()
        self.assertEqual(request.result(5), 200)
        self.assertEqual(process.wait(5), 0)
        self.assertEqual(self.state(), "running")
        self.assertEqual(len(sends.read_text().splitlines()), 1)

    def test_sigkill_restart_recovers_the_claim_without_resending(self):
        process, request, sends = self.send_in_flight()
        process.kill()
        process.wait(5)
        with self.assertRaises(http.client.RemoteDisconnected):
            request.result(5)
        self.assertEqual(self.state(), "claimed")
        (self.host / "receipt-ready").touch()
        self.start_process("restart")
        self.wait_for(lambda: self.state() == "running")
        self.assertEqual(len(sends.read_text().splitlines()), 1)

    def test_sigkill_before_removal_unpins_rerun_only_on_dispatching_restart(self):
        self.seed.claim_next("test")
        self.seed.transition_attempt(self.attempt, "running", {})
        wt = add_worktree(self.repo, self.tmp / "wt", "wt")
        base = git(self.repo, "rev-parse", "HEAD")
        with self.seed.store.transaction() as conn:
            attempt_worktrees.register(conn, self.attempt, "wt", str(wt), None, str(self.repo), base)
        self.seed.complete_attempt(self.attempt, "succeeded", {})
        self.seed.set_check_mark(self.attempt, 0, {"exit": 0})
        remove_path = f"/api/attempts/{self.attempt}/worktree/remove"
        rerun_path = f"/api/attempts/{self.attempt}/checks/0/rerun"
        process, info = self.start_process("first")
        removing = self.worker.submit(self.post, info, remove_path, {})
        self.wait_for((self.host / "removing").exists)
        process.kill()
        self.assertEqual(process.wait(5), -signal.SIGKILL)
        with self.assertRaises(http.client.RemoteDisconnected):
            removing.result(5)
        self.assertTrue(wt.is_dir())

        read_only, info = self.start_process("without-dispatch", "--no-dispatch")
        status, body = self.post(info, rerun_path, {"event_id": "during-stale-marker"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["runs_in"], "checkout")
        state = self.seed.get_attempt(self.attempt)
        self.assertEqual(state["worktree"]["state"], "removed")
        read_only.terminate()
        self.assertEqual(read_only.wait(5), 0)

        _, info = self.start_process("restart")
        state = self.seed.get_attempt(self.attempt)
        self.assertEqual(state["checks"][0]["runs_in"], "working copy")
        self.assertTrue(state["worktree"]["can_remove"])
        self.assertTrue(wt.is_dir())
        (self.host / "remove-ready").touch()
        status, body = self.post(info, remove_path, {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["state"], "removed")
        self.assertFalse(wt.exists())

    def test_dispatching_restart_keeps_marker_and_pin_for_a_missing_copy(self):
        self.seed.claim_next("test")
        self.seed.transition_attempt(self.attempt, "running", {})
        base = git(self.repo, "rev-parse", "HEAD")
        with self.seed.store.transaction() as conn:
            attempt_worktrees.register(conn, self.attempt, "wt", str(self.tmp / "missing"), None,
                                       str(self.repo), base)
            conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                         (f"host-action:worktree:{self.attempt}", "9999-01-01", "2026-01-01"))
        self.seed.complete_attempt(self.attempt, "succeeded", {})
        self.seed.set_check_mark(self.attempt, 0, {"exit": 0})
        self.seed.update_machine_check(self.attempt, 0, "rerun", event_id="rerun-with-missing-copy")

        self.start_process("restart")
        state = self.seed.get_attempt(self.attempt)
        self.assertEqual(state["worktree"]["state"], "removed")
        self.assertEqual(state["checks"][0]["runs_in"], "checkout")
        keys = {row["key"] for row in self.seed.store.conn.execute("SELECT key FROM settings")}
        self.assertIn(f"host-action:worktree:{self.attempt}", keys)
        self.assertIn(f"check-checkout:{self.attempt}:0", keys)
