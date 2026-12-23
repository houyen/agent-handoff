from datetime import date

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from orchestration_fake import FakeOrchestration

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport

TARGET = {"adapter": "orca-orchestration", "session_ref": "codex-main@path:/work/book"}


class OrchestrationBase(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna", effort="low"))
        self.orca = FakeOrchestration()
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), self.registry)
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": transport}, worker_id="w1")

    def submit_and_send(self) -> dict:
        intent = self.submit(target=TARGET)
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]

    def attempt(self, attempt_id: str) -> dict:
        return self.board.get_attempt(attempt_id)



class InstanceIdTest(base.DispatchBase):
    def test_the_board_id_is_stable_and_survives_a_reopen(self):
        first = self.board.instance_id()
        self.assertEqual(first, self.board.instance_id())
        self.board.close()
        from agent_handoff.board import Board

        reopened = Board(self.home)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.instance_id(), first)


class OrchestrationDispatchTest(OrchestrationBase):
    def test_a_delivered_attempt_is_accepted_and_keeps_the_host_reference(self):
        attempt = self.submit_and_send()
        self.assertEqual(attempt["state"], "accepted")
        ref = attempt["events"][-1]["evidence"]["ref"]
        self.assertEqual(set(ref), {"run_id", "task_id", "dispatch_id", "model", "profile"})

    def test_a_finished_worker_completes_the_attempt_once(self):
        attempt = self.submit_and_send()
        self.assertEqual(self.dispatcher.collect_completions(), [])
        dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(dispatch_id, "succeeded")
        moved = self.dispatcher.collect_completions()
        self.assertEqual([v["state"] for v in moved], ["succeeded"])
        self.assertEqual(self.attempt(attempt["attempt_id"])["state"], "succeeded")
        self.assertEqual(self.dispatcher.collect_completions(), [])  # nothing left to collect

    def test_a_completion_the_agent_already_reported_through_the_cli_is_left_alone(self):
        attempt = self.submit_and_send()
        self.board.complete_attempt(attempt["attempt_id"], "succeeded", {"via": "cli"})
        self.orca.set_state(next(iter(self.orca.dispatches)), "failed")
        self.assertEqual(self.dispatcher.collect_completions(), [])
        self.assertEqual(self.attempt(attempt["attempt_id"])["state"], "succeeded")

    def test_a_running_then_failed_worker_moves_the_attempt_through_both(self):
        attempt = self.submit_and_send()
        dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(dispatch_id, "running")
        self.dispatcher.collect_completions()
        self.assertEqual(self.attempt(attempt["attempt_id"])["state"], "running")
        self.orca.set_state(dispatch_id, "failed")
        self.dispatcher.collect_completions()
        self.assertEqual(self.attempt(attempt["attempt_id"])["state"], "failed")

    def test_a_ready_input_accepted_working_worker_moves_accepted_to_running_then_succeeded(self):
        attempt = self.submit_and_send()
        attempt_id = attempt["attempt_id"]
        self.assertEqual(attempt["state"], "accepted")
        dispatch_id = next(iter(self.orca.dispatches))

        self.orca.set_state(dispatch_id, "ready", stage="input_accepted")
        self.orca.set_activity(dispatch_id, "working", liveness="live")
        moved = self.dispatcher.collect_completions()
        self.assertEqual([v["state"] for v in moved], ["running"])
        self.assertEqual(self.attempt(attempt_id)["state"], "running")

        self.orca.set_state(dispatch_id, "succeeded")
        moved = self.dispatcher.collect_completions()
        self.assertEqual([v["state"] for v in moved], ["succeeded"])

        final = self.attempt(attempt_id)
        self.assertEqual(final["state"], "succeeded")
        self.assertEqual(
            [e["to"] for e in final["events"]],
            ["queued", "claimed", "accepted", "running", "succeeded"],
        )
        rows = self.board.store.conn.execute(
            "SELECT outcome FROM usage_events WHERE event = 'dispatch_timing' AND attempt_id = ?",
            (attempt_id,),
        ).fetchall()
        self.assertIn("queued_to_running_observed", [r["outcome"] for r in rows])

    def test_an_expired_agent_fails_the_attempt_with_its_own_code_and_starts_nothing(self):
        self.registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="m",
                                       expires_on=date(2020, 1, 1)), replace=True)
        attempt = self.submit_and_send()
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["events"][-1]["evidence"]["code"], "agent_expired")
        self.assertEqual(self.orca.start_calls(), [])

    def test_a_lost_start_reply_is_resolved_by_recovery_without_a_second_worker(self):
        self.orca.lose_start_reply = True
        attempt = self.submit_and_send()
        self.assertEqual(attempt["state"], "unknown_sent")
        self.orca.lose_start_reply = False
        resolved = self.dispatcher.recover()
        self.assertEqual([v["state"] for v in resolved], ["accepted"])
        self.assertEqual(len(self.orca.start_calls()), 1)

    def test_an_unconfirmed_start_stays_unknown_until_the_worker_reports(self):
        self.orca.start_state = "outcome_unknown"
        attempt = self.submit_and_send()
        self.assertEqual(attempt["state"], "unknown_sent")
        self.assertEqual(self.dispatcher.recover(), [])
        dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(dispatch_id, "succeeded")
        self.dispatcher.collect_completions()
        self.assertEqual(self.attempt(attempt["attempt_id"])["state"], "succeeded")
        self.assertEqual(len(self.orca.start_calls()), 1)

    def test_unknown_sent_from_outcome_unknown_persists_ref_and_tail_and_upgrades_without_scanning_runs(self):
        self.orca.start_state = "outcome_unknown"
        self.orca.initial_dispatch_tail = ["\x1b[33mAuto mode\x1b[0m", "esc to dismiss"]
        attempt = self.submit_and_send()
        self.assertEqual(attempt["state"], "unknown_sent")
        evidence = attempt["events"][-1]["evidence"]
        self.assertEqual(evidence["terminal_tail"], "Auto mode\nesc to dismiss")
        self.assertEqual(set(evidence["ref"]), {"run_id", "task_id", "dispatch_id", "profile", "model"})
        dispatch_id = evidence["ref"]["dispatch_id"]
        self.orca.set_state(dispatch_id, "succeeded")
        calls_before = len(self.orca.calls)
        moved = self.dispatcher.collect_completions()
        self.assertEqual([v["state"] for v in moved], ["succeeded"])
        new_commands = [c[1:3] for c in self.orca.calls[calls_before:]]
        self.assertNotIn(["orchestration", "run-list"], new_commands)
        self.assertNotIn(["orchestration", "task-list"], new_commands)
        self.assertNotIn(["orchestration", "dispatch-show"], new_commands)

    def test_collect_completions_on_failed_records_tail_and_pauses_quota_model(self):
        attempt = self.submit_and_send()
        dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(dispatch_id, "failed")
        self.orca.set_tail(dispatch_id, ["working", "Error: usage limit reached"])
        moved = self.dispatcher.collect_completions()
        self.assertEqual([v["state"] for v in moved], ["failed"])
        evidence = self.attempt(attempt["attempt_id"])["events"][-1]["evidence"]
        self.assertEqual(evidence["cause"], "quota")
        self.assertEqual(evidence["reason"], "Error: usage limit reached")
        self.assertIn("usage limit reached", evidence["terminal_tail"])
        self.assertIn("gpt-6-luna", self.registry.get("codex-main").blocks)

    def test_an_abandoned_worker_ends_failed_can_be_sent_again_and_keeps_its_untouched_worktree(self):
        from pathlib import Path

        from agent_handoff import attempt_worktrees as store
        from agent_handoff import views
        from agent_handoff.worktree_manager import WorktreeManager

        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        cli = OrcaCli(binary="/fake/orca", runner=self.orca)
        transport = OrcaWorkerTransport(cli, self.registry, namespace="ns")
        manager = WorktreeManager(self.board, cli, "ns")
        dispatcher = Dispatcher(self.board, {"orca-orchestration": transport}, worker_id="w1", worktrees=manager)
        target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated:{self.repo}"}

        intent = self.submit(target=target)
        dispatcher.run_once()
        first = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        self.assertEqual(first["state"], "accepted")
        row = store.get(self.board.store.conn, first["attempt_id"])
        self.assertTrue(Path(row["path"]).is_dir())

        dispatch_id = first["events"][-1]["evidence"]["ref"]["dispatch_id"]
        self.orca.set_state(dispatch_id, "abandoned", stage="terminal_missing")
        moved = dispatcher.collect_completions()
        self.assertEqual([v["state"] for v in moved], ["failed"])

        failed = self.attempt(first["attempt_id"])
        self.assertEqual(failed["state"], "failed")
        self.assertTrue(failed["can_resend"])
        evidence = failed["events"][-1]["evidence"]
        self.assertEqual(evidence["via"], "orca_worker_status")
        self.assertEqual(evidence["host_state"], "abandoned")
        self.assertEqual(evidence["stage"], "terminal_missing")
        self.assertEqual(evidence["reason"], "worker abandoned on host (stage: terminal_missing)")
        self.assertEqual(views.derive_status(self.board.store.conn, self.task, self.board)["status"], "needs_user")

        self.assertEqual(dispatcher.manage_worktrees(), [])
        self.assertTrue(Path(row["path"]).is_dir())
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertEqual(store.get(self.board.store.conn, first["attempt_id"])["state"], "captured")

        self.board.resend(intent["intent_key"])
        dispatcher.run_once()
        attempts = self.board.get_intent(intent["intent_key"])["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[-1]["state"], "accepted")
        self.assertEqual(len(self.orca.start_calls()), 2)


class SessionLifecycleTest(OrchestrationBase):
    """The board starts every worker kept open and releases it itself, only after the result is stored."""

    def finish(self, attempt_id: str, state: str = "succeeded") -> None:
        self.orca.set_state(next(iter(self.orca.dispatches)), state)
        self.dispatcher.collect_completions()

    def release_calls(self) -> list[str]:
        return list(self.orca.releases)

    def test_every_worker_is_started_kept_open_so_the_host_timer_cannot_close_it_early(self):
        self.submit_and_send()
        self.assertIn("--keep-open", self.orca.start_calls()[0])

    def test_a_researcher_attempt_is_released_after_its_artifact_and_only_once(self):
        step = self.board.add_step(self.task, "look it up", "researcher")["step_id"]
        intent = self.board.submit_intent(task_id=self.task, step_id=step, target=TARGET)
        self.dispatcher.run_once()
        attempt_id = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        self.finish(attempt_id)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.release_calls(), [])
        self.add_csv()
        released = self.dispatcher.manage_sessions()
        self.assertEqual([r["attempt_id"] for r in released], [attempt_id])
        self.assertEqual(len(self.release_calls()), 1)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(len(self.release_calls()), 1)

    def test_an_artifact_that_existed_before_the_attempt_does_not_count(self):
        self.add_csv()
        self.board.store.conn.execute("UPDATE artifact_versions SET created_at = '2000-01-01T00:00:00+00:00'")
        step = self.board.add_step(self.task, "look it up", "researcher")["step_id"]
        self.board.submit_intent(task_id=self.task, step_id=step, target=TARGET)
        self.dispatcher.run_once()
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.dispatcher.collect_completions()
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.release_calls(), [])

    def test_a_shared_terminal_is_never_released_even_for_a_read_only_role(self):
        self.registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal",
                                       terminal_title="agy2", launch_command="agy2"))
        step = self.board.add_step(self.task, "look it up", "researcher")["step_id"]
        self.board.submit_intent(task_id=self.task, step_id=step,
                                 target={"adapter": "orca-orchestration", "session_ref": "agy2"})
        self.dispatcher.run_once()
        self.add_csv()
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.dispatcher.collect_completions()
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.release_calls(), [])
        calls = len(self.orca.calls)
        self.dispatcher.manage_sessions()
        self.assertEqual(len(self.orca.calls), calls)  # decided and marked

    def test_a_writing_role_kept_open_by_the_user_is_never_released_nor_rechecked_with_the_host(self):
        attempt = self.submit_and_send()  # implementer
        self.add_csv()
        self.board.request_keep_open(attempt["attempt_id"])
        self.finish(attempt["attempt_id"])
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        calls = len(self.orca.calls)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(len(self.orca.calls), calls)  # decided and marked: no more host calls
        self.assertEqual(self.release_calls(), [])

    def test_a_writing_roles_session_is_released_once_its_step_is_done(self):
        attempt = self.submit_and_send()  # implementer
        self.add_csv()
        self.finish(attempt["attempt_id"])
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.release_calls(), [])
        from agent_handoff import views
        self.assertTrue(views.step_is_done(self.board.store.conn, self.task, attempt["step_id"], self.board))
        released = self.dispatcher.manage_sessions()
        self.assertEqual([r["attempt_id"] for r in released], [attempt["attempt_id"]])
        self.assertEqual(len(self.release_calls()), 1)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(len(self.release_calls()), 1)

    def test_a_writing_roles_session_the_user_asked_to_keep_is_not_released_when_its_step_is_done(self):
        attempt = self.submit_and_send()
        self.add_csv()
        self.board.request_keep_open(attempt["attempt_id"])
        self.finish(attempt["attempt_id"])
        self.dispatcher.manage_sessions()
        self.dispatcher.manage_sessions()
        self.assertEqual(self.release_calls(), [])

    def test_a_worker_the_host_has_not_settled_is_not_released(self):
        step = self.board.add_step(self.task, "look it up", "researcher")["step_id"]
        intent = self.board.submit_intent(task_id=self.task, step_id=step, target=TARGET)
        self.dispatcher.run_once()
        attempt_id = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        self.add_csv()
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "cli"})  # agent reported; host still running
        self.orca.set_state(next(iter(self.orca.dispatches)), "running")
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.release_calls(), [])
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.assertEqual(len(self.dispatcher.manage_sessions()), 1)

    def test_a_failed_read_only_attempt_with_its_artifact_follows_the_same_rule(self):
        step = self.board.add_step(self.task, "look it up", "researcher")["step_id"]
        intent = self.board.submit_intent(task_id=self.task, step_id=step, target=TARGET)
        self.dispatcher.run_once()
        attempt_id = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        self.add_csv()
        self.finish(attempt_id, "failed")
        self.assertEqual(len(self.dispatcher.manage_sessions()), 1)


class StuckWorkerTest(OrchestrationBase):
    """An agent that finished and recorded its result on the board but never told the host (no worker_done):
    the host Dispatch stays open and `worker-release` is refused. The board then stops it, but only on the
    board's own evidence plus the host seeing it idle on two passes some time apart."""

    GRACE = 20.0

    def setUp(self):
        super().setUp()
        from datetime import datetime, timedelta, timezone

        self.now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        self.advance = lambda seconds: setattr(self, "now", self.now + timedelta(seconds=seconds))
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.dispatcher.transports["orca-orchestration"]},
                                     worker_id="w1", idle_grace_seconds=self.GRACE, clock=lambda: self.now)

    def finished_researcher(self, with_artifact=True, role="researcher"):
        step = self.board.add_step(self.task, "look it up", role)["step_id"]
        intent = self.board.submit_intent(task_id=self.task, step_id=step, target=TARGET)
        self.dispatcher.run_once()
        attempt = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        if with_artifact:
            self.add_csv()
        self.board.complete_attempt(attempt, "succeeded", {"via": "cli"})  # the agent reported to the board only
        self.dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(self.dispatch_id, "ready")  # the host never saw worker_done
        return attempt

    def test_an_idle_host_session_is_stopped_only_on_the_second_sighting_after_the_grace_time(self):
        attempt = self.finished_researcher()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.assertEqual(self.dispatcher.manage_sessions(), [])  # first sighting: only noted
        self.advance(5)
        self.assertEqual(self.dispatcher.manage_sessions(), [])  # too soon
        self.assertEqual(self.orca.stops, [])
        self.advance(self.GRACE)
        released = self.dispatcher.manage_sessions()
        self.assertEqual([r["attempt_id"] for r in released], [attempt])
        self.assertEqual(self.orca.stops, [self.dispatch_id])
        self.assertEqual(self.orca.releases, [])  # the host refuses release for an unsettled worker
        self.assertEqual(self.board.session_mark(attempt), "released")
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(len(self.orca.stops), 1)

    def test_a_session_that_is_still_working_is_never_stopped_and_the_clock_restarts(self):
        self.finished_researcher()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.manage_sessions()
        self.advance(self.GRACE + 1)
        self.orca.set_activity(self.dispatch_id, "working")
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.orca.set_activity(self.dispatch_id, "idle")
        self.advance(1)
        self.assertEqual(self.dispatcher.manage_sessions(), [])  # idle seen again, but the clock restarted
        self.assertEqual(self.orca.stops, [])

    def test_the_host_saying_running_is_not_idle_even_if_the_output_is_quiet(self):
        self.finished_researcher()
        self.orca.set_state(self.dispatch_id, "running")
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.manage_sessions()
        self.advance(self.GRACE + 1)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.orca.stops, [])

    def test_an_exited_process_counts_as_idle(self):
        self.finished_researcher()
        self.orca.set_activity(self.dispatch_id, "working", liveness="exited")
        self.dispatcher.manage_sessions()
        self.advance(self.GRACE + 1)
        self.assertEqual(len(self.dispatcher.manage_sessions()), 1)

    def test_without_a_stored_result_nothing_is_stopped(self):
        self.finished_researcher(with_artifact=False)
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.manage_sessions()
        self.advance(self.GRACE + 1)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.orca.stops, [])

    def test_a_writing_role_is_never_stopped(self):
        self.finished_researcher(role="implementer")
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.manage_sessions()
        self.advance(self.GRACE + 1)
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertEqual(self.orca.stops, [])

    def test_a_refused_stop_is_retried_on_a_later_pass(self):
        attempt = self.finished_researcher()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.manage_sessions()
        self.advance(self.GRACE + 1)
        self.orca.fail_stop_code = "stop_unknown"
        self.assertEqual(self.dispatcher.manage_sessions(), [])
        self.assertIsNone(self.board.session_mark(attempt))
        self.orca.fail_stop_code = None
        self.assertEqual(len(self.dispatcher.manage_sessions()), 1)

    def test_a_settled_host_worker_still_takes_the_normal_release_path(self):
        attempt = self.finished_researcher()
        self.orca.set_state(self.dispatch_id, "succeeded")
        self.assertEqual(len(self.dispatcher.manage_sessions()), 1)
        self.assertEqual(self.orca.releases, [self.dispatch_id])
        self.assertEqual(self.orca.stops, [])


class StalledAttemptTest(OrchestrationBase):
    """An agent that stopped (an error, a spent quota, a closed terminal) leaves the attempt open forever: the board
    never hears back. The host sees it idle; after a long quiet time the card says so. Nothing is done automatically."""

    AFTER = 300.0

    def setUp(self):
        super().setUp()
        from datetime import datetime, timedelta, timezone

        self.now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        self.advance = lambda seconds: setattr(self, "now", self.now + timedelta(seconds=seconds))
        transport = self.dispatcher.transports["orca-orchestration"]
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": transport}, worker_id="w1",
                                     stall_after_seconds=self.AFTER, clock=lambda: self.now)
        self.attempt = self.submit_and_send()["attempt_id"]
        self.dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(self.dispatch_id, "ready")

    def view(self):
        return self.board.get_attempt(self.attempt)

    def card_status(self):
        from agent_handoff import views

        return views.derive_status(self.board.store.conn, self.task, self.board)

    def test_a_long_idle_agent_is_flagged_once_and_the_card_needs_the_user(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        self.assertEqual(self.dispatcher.watch_stalls(), [])
        self.assertIsNone(self.view()["stalled"])
        self.advance(self.AFTER - 1)
        self.assertEqual(self.dispatcher.watch_stalls(), [])
        self.advance(2)
        flagged = self.dispatcher.watch_stalls()
        self.assertEqual([v["attempt_id"] for v in flagged], [self.attempt])
        stalled = self.view()["stalled"]
        self.assertGreaterEqual(stalled["idle_seconds"], self.AFTER)
        self.assertEqual(stalled["host_state"], "ready")
        status = self.card_status()
        self.assertEqual(status["status"], "needs_user")
        self.assertTrue(any("stopped" in r for r in status["reasons"]), status["reasons"])
        self.assertEqual(self.dispatcher.watch_stalls(), [])  # reported once

    def test_activity_clears_the_signal_and_the_clock_restarts(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER + 1)
        self.dispatcher.watch_stalls()
        self.assertIsNotNone(self.view()["stalled"])
        self.orca.set_activity(self.dispatch_id, "working")
        self.dispatcher.watch_stalls()
        self.assertIsNone(self.view()["stalled"])
        self.assertNotEqual(self.card_status()["status"], "needs_user")
        self.orca.set_activity(self.dispatch_id, "idle")
        self.advance(10)
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER - 1)
        self.assertEqual(self.dispatcher.watch_stalls(), [])

    def test_a_host_that_says_running_is_never_stalled(self):
        self.orca.set_state(self.dispatch_id, "running")
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER * 3)
        self.assertEqual(self.dispatcher.watch_stalls(), [])
        self.assertIsNone(self.view()["stalled"])

    def test_a_worker_whose_terminal_is_gone_is_stalled_even_without_an_idle_reading(self):
        self.orca.set_activity(self.dispatch_id, "unknown", liveness="unverifiable")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER + 1)
        self.assertEqual([v["attempt_id"] for v in self.dispatcher.watch_stalls()], [self.attempt])
        self.assertIsNotNone(self.view()["stalled"])

    def test_an_unverifiable_worker_that_still_works_is_not_stalled(self):
        self.orca.set_activity(self.dispatch_id, "working", liveness="unverifiable")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER * 3)
        self.assertEqual(self.dispatcher.watch_stalls(), [])

    def test_a_finished_attempt_drops_the_signal(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER + 1)
        self.dispatcher.watch_stalls()
        self.board.complete_attempt(self.attempt, "succeeded", {"via": "cli"})
        self.assertIsNone(self.view()["stalled"])
        self.dispatcher.watch_stalls()
        self.assertIsNone(self.board.stall_state(self.attempt))

    def test_a_host_error_on_one_attempt_does_not_stop_the_pass(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        original = self.orca._worker_show
        self.orca._worker_show = lambda o: self.orca._error("boom", "boom")
        try:
            self.assertEqual(self.dispatcher.watch_stalls(), [])
        finally:
            self.orca._worker_show = original

    def stalled(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER + 1)
        self.dispatcher.watch_stalls()

    def test_abandoning_a_stalled_attempt_cancels_it_stops_the_worker_and_allows_a_resend(self):
        self.stalled()
        done = self.dispatcher.abandon_stalled(self.attempt)
        self.assertEqual(done["state"], "cancelled")
        self.assertEqual(self.orca.stops, [self.dispatch_id])
        self.assertIsNone(self.view()["stalled"])
        self.assertTrue(self.view()["can_resend"])
        self.assertEqual(done["events"][-1]["evidence"]["reason"], "abandoned_stalled")

    def test_only_a_flagged_attempt_can_be_abandoned(self):
        from agent_handoff.intents import NotStalled

        with self.assertRaises(NotStalled):
            self.dispatcher.abandon_stalled(self.attempt)
        self.assertEqual(self.view()["state"], "accepted")
        self.assertEqual(self.orca.stops, [])

    def test_a_failed_stop_still_cancels_the_attempt(self):
        self.stalled()
        self.orca.fail_stop_code = "stop_unknown"
        done = self.dispatcher.abandon_stalled(self.attempt)
        self.assertEqual(done["state"], "cancelled")


class ServiceCollectTest(base.DispatchBase):
    def test_the_service_records_finished_workers_without_any_request(self):
        from agent_handoff.service import AgentHandoffService

        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        orca = FakeOrchestration()
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=orca), registry)
        self.board.close()
        service = AgentHandoffService(
            self.home, dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}),
            auto_dispatch=False,
        )
        service.start()  # stop() waits for the server loop, so it must be running
        self.addCleanup(service.stop)
        intent = service.board.submit_intent(task_id=self.task, step_id=self.step, target=TARGET)
        Dispatcher(service.board, {"orca-orchestration": transport}).run_once()
        orca.set_state(next(iter(orca.dispatches)), "succeeded")
        self.assertEqual([m["state"] for m in service.collect_now()], ["succeeded"])
        self.assertEqual(service.board.get_intent(intent["intent_key"])["attempts"][-1]["state"], "succeeded")

    def test_collect_now_surfaces_pending_inbox_messages(self):
        from agent_handoff import views
        from agent_handoff.service import AgentHandoffService

        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        orca = FakeOrchestration()
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=orca, sender=lambda: "term_board"), registry)
        self.board.close()
        service = AgentHandoffService(
            self.home, dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}),
            auto_dispatch=False,
        )
        service.start()
        self.addCleanup(service.stop)
        service.board.submit_intent(task_id=self.task, step_id=self.step, target=TARGET)
        Dispatcher(service.board, {"orca-orchestration": transport}).run_once()
        dispatch_id = next(iter(orca.dispatches))
        run_id = orca.dispatches[dispatch_id]["run_id"]
        orca.add_inbox_message(run_id, "question", "Should I keep the old API?", dispatch_id=dispatch_id, subject="API choice")
        service.collect_now()
        status = views.derive_status(service.board.store.conn, self.task, service.board)
        self.assertEqual(status["status"], "needs_user")
        self.assertTrue(any("agent question" in r for r in status["reasons"]), status["reasons"])


class InboxWatchAndReplyTest(OrchestrationBase):
    def setUp(self):
        super().setUp()
        cli = OrcaCli(binary="/fake/orca", runner=self.orca, sender=lambda: "term_board")
        transport = OrcaWorkerTransport(cli, self.registry)
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": transport}, worker_id="w1")
        self.attempt = self.submit_and_send()["attempt_id"]
        self.dispatch_id = next(iter(self.orca.dispatches))
        self.run_id = self.orca.dispatches[self.dispatch_id]["run_id"]
        self.orca.set_state(self.dispatch_id, "running")

    def card_status(self):
        from agent_handoff import views

        return views.derive_status(self.board.store.conn, self.task, self.board)

    def test_watch_inbox_surfaces_question_and_escalation_and_moves_card_to_needs_user(self):
        q = self.orca.add_inbox_message(
            self.run_id, "question", "Which branch should I target?\nSecond line.",
            dispatch_id=self.dispatch_id, subject="Target branch",
        )
        e = self.orca.add_inbox_message(
            self.run_id, "escalation", "Dispatch is still open.",
            dispatch_id=self.dispatch_id, subject="Worker stopped without reporting",
        )
        surfaced = self.dispatcher.watch_inbox()
        self.assertEqual([v["attempt_id"] for v in surfaced], [self.attempt])
        self.assertFalse(any(c[1:3] == ["orchestration", "check"] for c in self.orca.calls))

        view = self.board.get_attempt(self.attempt)
        self.assertEqual([m["message_id"] for m in view["messages"]], [q["id"], e["id"]])
        status = self.card_status()
        self.assertEqual(status["status"], "needs_user")
        self.assertEqual(status["step_states"], ["attention"])
        self.assertTrue(any("agent question: Which branch should I target?" in r for r in status["reasons"]), status["reasons"])
        self.assertTrue(any("the agent paused, no result yet" in r for r in status["reasons"]), status["reasons"])

        # Polling again does not report the same messages as newly surfaced.
        self.assertEqual(self.dispatcher.watch_inbox(), [])

    def test_a_lost_worker_is_still_shown_as_an_escalation_not_a_pause(self):
        self.orca.add_inbox_message(
            self.run_id, "escalation", "Worker is gone.",
            dispatch_id=self.dispatch_id, subject="Worker lost without reporting",
        )
        self.dispatcher.watch_inbox()
        reasons = self.card_status()["reasons"]
        self.assertTrue(any("agent escalation: Worker lost without reporting" in r for r in reasons), reasons)
        self.assertFalse(any("paused" in r for r in reasons), reasons)

    def test_watch_inbox_ignores_already_replied_threads_and_clears_on_completion(self):
        q = self.orca.add_inbox_message(
            self.run_id, "question", "Already answered?",
            dispatch_id=self.dispatch_id, thread_id="thr_answered",
        )
        # A later status reply on the same thread means the question is no longer pending.
        self.orca.add_inbox_message(
            self.run_id, "status", "Yes, answered.",
            dispatch_id=self.dispatch_id, thread_id="thr_answered", to_handle="term_worker",
        )
        self.assertEqual(self.dispatcher.watch_inbox(), [])
        self.assertEqual(self.board.get_attempt(self.attempt)["messages"], [])

        # An unanswered question disappears once the attempt finishes.
        self.orca.add_inbox_message(self.run_id, "question", "Still open?", dispatch_id=self.dispatch_id)
        self.dispatcher.watch_inbox()
        self.assertEqual(len(self.board.get_attempt(self.attempt)["messages"]), 1)
        self.board.complete_attempt(self.attempt, "succeeded", {"via": "cli"})
        self.assertEqual(self.board.get_attempt(self.attempt)["messages"], [])
        self.dispatcher.watch_inbox()
        self.assertIsNone(self.board.inbox_state(self.attempt))

    def test_watch_inbox_survives_transport_error(self):
        self.orca.fail_inbox_code = "orca_down"
        self.assertEqual(self.dispatcher.watch_inbox(), [])
        self.orca.fail_inbox_code = None

    def test_reply_to_question_uses_orchestration_reply_with_from_and_clears_needs_user(self):
        from agent_handoff.errors import InvalidInput
        from agent_handoff.intents import AlreadyReplied

        q = self.orca.add_inbox_message(
            self.run_id, "question", "Use sqlite or json?", dispatch_id=self.dispatch_id, subject="Storage",
        )
        self.dispatcher.watch_inbox()
        self.assertEqual(self.card_status()["status"], "needs_user")

        with self.assertRaises(InvalidInput):
            self.dispatcher.reply_to_attempt(self.attempt, q["id"], "   ")
        with self.assertRaises(InvalidInput):
            self.dispatcher.reply_to_attempt(self.attempt, "msg_unknown", "answer")

        result = self.dispatcher.reply_to_attempt(self.attempt, q["id"], "Use sqlite.")
        self.assertTrue(result["replied"])
        self.assertEqual(result["messages"], [])
        self.assertEqual(len(self.orca.replies), 1)
        self.assertEqual(self.orca.replies[0], {
            "id": q["id"], "body": "Use sqlite.", "run": self.run_id, "from": "term_board",
        })
        self.assertEqual(self.orca.sent_messages, [])
        self.assertEqual(self.board.get_attempt(self.attempt)["messages"], [])
        self.assertNotEqual(self.card_status()["status"], "needs_user")

        with self.assertRaises(AlreadyReplied):
            self.dispatcher.reply_to_attempt(self.attempt, q["id"], "Second answer")

    def test_reply_to_escalation_uses_orchestration_send_to_dispatch_with_from(self):
        esc = self.orca.add_inbox_message(
            self.run_id, "escalation", "Worker stopped without reporting. Dispatch is still open.",
            dispatch_id=self.dispatch_id, subject="Worker stopped without reporting",
        )
        self.dispatcher.watch_inbox()
        result = self.dispatcher.reply_to_attempt(self.attempt, esc["id"], "Please resume and finish the step.")
        self.assertTrue(result["replied"])
        self.assertEqual(self.orca.replies, [])
        self.assertEqual(len(self.orca.sent_messages), 1)
        sent = self.orca.sent_messages[0]
        self.assertEqual(sent["to"], f"dispatch:{self.dispatch_id}")
        self.assertEqual(sent["body"], "Please resume and finish the step.")
        self.assertEqual(sent["from"], "term_board")
        self.assertEqual(sent["run"], self.run_id)
        self.assertEqual(sent["thread_id"], esc["thread_id"])
        # Re-polling inbox does not resurface the answered escalation.
        self.assertEqual(self.dispatcher.watch_inbox(), [])
        self.assertEqual(self.board.get_attempt(self.attempt)["messages"], [])
