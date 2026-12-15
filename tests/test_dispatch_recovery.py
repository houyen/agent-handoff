import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

from file_transport import FileTransport
from support import SRC, TempDirTestCase, make_git_repo

from agent_handoff.attempts import DISPLAY, TRANSITIONS, InvalidTransition, check_transition
from agent_handoff.blobs import blob_path
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import EventConflict, NotFound
from agent_handoff.intents import AttemptActive, IntentNotResendable
from agent_handoff.store import SCHEMA_VERSION, Store
from agent_handoff.transport import AmbiguousSend, TargetKind
from agent_handoff.transport_fake import FakeTransport

HERE = Path(__file__).resolve().parent
TARGET = {"adapter": "fake", "session_ref": "claude-1"}


def fake_transport() -> FakeTransport:
    fake = FakeTransport()
    fake.add_target("claude-1", TargetKind.CLAUDE_AGENT)
    fake.add_target("codex-1", TargetKind.CODEX_AGENT)
    fake.add_target("shell-1", TargetKind.SHELL)
    fake.add_target("closed-1", TargetKind.CLAUDE_AGENT, live=False)
    return fake


class DispatchBase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(self.repo, "extract table 3.2")["task_id"]
        self.step = self.board.add_step(self.task, "normalize", "implementer")["step_id"]
        self.fake = fake_transport()
        self.dispatcher = Dispatcher(self.board, {"fake": self.fake}, worker_id="w1")

    def csv(self, name="table.csv", text="a,b\n1,2\n") -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def add_csv(self, name="table.csv", text="a,b\n1,2\n", event_id=None) -> dict:
        return self.board.add_artifact(self.task, self.csv(name, text), "data_file", name=name, event_id=event_id)

    def submit(self, **overrides) -> dict:
        args = dict(task_id=self.task, step_id=self.step, target=TARGET)
        args.update(overrides)
        return self.board.submit_intent(**args)

    def attempts(self, intent_key):
        return self.board.get_intent(intent_key)["attempts"]


class IntentTest(DispatchBase):
    def test_submitting_the_same_bundle_twice_gives_one_intent_and_one_attempt(self):
        first = self.submit()
        second = self.submit()
        self.assertEqual(first["intent_key"], second["intent_key"])
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(len(self.attempts(first["intent_key"])), 1)

    def test_a_different_target_is_a_different_intent(self):
        one = self.submit()
        two = self.submit(target={"adapter": "fake", "session_ref": "codex-1"})
        self.assertNotEqual(one["intent_key"], two["intent_key"])

    def test_the_same_click_saves_one_decision_and_one_attempt(self):
        first = self.board.decide_and_dispatch(self.task, self.step, "keep the two cells empty", TARGET, event_id="click-1")
        again = self.board.decide_and_dispatch(self.task, self.step, "keep the two cells empty", TARGET, event_id="click-1")
        self.assertEqual(first, again)
        count = self.board.store.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(len(first["attempt_ids"]), 1)

    def test_a_new_click_is_a_new_decision_and_a_new_intent(self):
        one = self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        two = self.board.decide_and_dispatch(self.task, self.step, "fill with zero", TARGET, event_id="click-2")
        self.assertEqual((one["decision_revision"], two["decision_revision"]), (1, 2))
        self.assertNotEqual(one["intent_key"], two["intent_key"])

    def test_the_decision_and_the_delivery_request_are_saved_together_or_not_at_all(self):
        with self.assertRaises(NotFound):
            self.board.decide_and_dispatch(self.task, "T-1.S99", "keep empty", TARGET, event_id="click-x")
        self.assertEqual(self.board.store.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0)
        self.assertEqual(self.board.store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_reusing_a_click_id_for_another_kind_of_operation_is_rejected(self):
        self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        with self.assertRaises(EventConflict):
            self.board.record_decision(self.task, "other", event_id="click-1")

    def test_reading_and_saving_files_never_creates_an_attempt_or_touches_a_session(self):
        self.board.get_task(self.task)
        self.add_csv()
        self.assertEqual(self.board.store.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
        self.assertIsNone(self.dispatcher.run_once())
        self.assertEqual(self.fake.delivered, {})


class TriggerTest(DispatchBase):
    def test_register_first_then_the_file_arrives_gives_exactly_one_attempt(self):
        intent = self.submit(inputs=[{"artifact_name": "table.csv"}])
        self.assertEqual(intent["status"], "waiting")
        self.assertEqual(intent["attempt_ids"], [])
        self.assertIsNone(self.dispatcher.run_once())  # nothing to send yet
        self.add_csv()
        self.assertEqual(len(self.attempts(intent["intent_key"])), 1)
        self.add_csv(text="a,b\n1,3\n")  # a newer version must not create a second attempt
        self.board.evaluate_waiting()
        self.assertEqual(len(self.attempts(intent["intent_key"])), 1)

    def test_file_first_then_register_gives_exactly_one_attempt_at_once(self):
        added = self.add_csv()
        intent = self.submit(inputs=[{"artifact_name": "table.csv"}])
        self.assertEqual(intent["status"], "ready")
        attempts = self.attempts(intent["intent_key"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["resolved_inputs"], [{"artifact_id": added["artifact_id"], "version": 1}])

    def test_both_orders_pin_the_version_that_existed_when_the_step_was_released(self):
        self.add_csv(text="a,b\n1,2\n")
        intent = self.submit(inputs=[{"artifact_name": "table.csv"}])
        self.add_csv(text="a,b\n9,9\n")  # arrives after release: must not change what the step was given
        self.assertEqual(self.attempts(intent["intent_key"])[0]["resolved_inputs"][0]["version"], 1)

    def test_a_failed_producer_does_not_release_the_next_step_even_if_the_file_exists(self):
        producer = self.submit(target={"adapter": "fake", "session_ref": "codex-1"})
        self.add_csv()
        follower = self.submit(
            inputs=[{"artifact_name": "table.csv"}], producer_intent=producer["intent_key"]
        )
        self.assertEqual(follower["status"], "waiting")
        self.fake.targets["codex-1"] = self.fake.describe("codex-1").__class__("codex-1", TargetKind.SHELL, True)
        self.dispatcher.run_once()  # producer goes to a shell: fails, nothing delivered
        self.assertEqual(self.attempts(producer["intent_key"])[0]["state"], "failed")
        self.board.evaluate_waiting()
        self.assertEqual(self.board.get_intent(follower["intent_key"])["status"], "waiting")

    def test_a_successful_producer_releases_the_next_step_exactly_once(self):
        producer = self.submit(target={"adapter": "fake", "session_ref": "codex-1"})
        self.add_csv()
        follower = self.submit(inputs=[{"artifact_name": "table.csv"}], producer_intent=producer["intent_key"])
        attempt = self.dispatcher.run_once()  # producer runs
        self.board.complete_attempt(attempt["attempt_id"], "succeeded", {"via": "test"})
        self.board.evaluate_waiting()
        self.board.evaluate_waiting()
        self.assertEqual(len(self.attempts(follower["intent_key"])), 1)

    def test_a_cancelled_producer_does_not_release_the_next_step(self):
        producer = self.submit(target={"adapter": "fake", "session_ref": "codex-1"})
        self.add_csv()
        follower = self.submit(inputs=[{"artifact_name": "table.csv"}], producer_intent=producer["intent_key"])
        attempt_id = self.attempts(producer["intent_key"])[0]["attempt_id"]
        self.board.transition_attempt(attempt_id, "cancelled", {"by": "user"})
        self.board.evaluate_waiting()
        self.assertEqual(self.board.get_intent(follower["intent_key"])["status"], "waiting")

    def test_replaying_the_artifact_event_does_not_release_twice(self):
        intent = self.submit(inputs=[{"artifact_name": "table.csv"}])
        self.add_csv(event_id="evt-1")
        self.add_csv(event_id="evt-1")
        self.assertEqual(len(self.attempts(intent["intent_key"])), 1)


class StaleAndBlockedInputTest(DispatchBase):
    def test_sending_another_step_keeps_the_queued_attempt_current(self):
        second = self.board.add_step(self.task, "review", "implementer")["step_id"]
        first = self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        attempt_id = first["attempt_ids"][0]
        self.assertEqual(self.board.get_attempt(attempt_id)["state"], "queued")

        other = self.board.decide_and_dispatch(self.task, second, "review cells", TARGET, event_id="click-2")

        self.assertEqual(self.dispatcher.run_once()["state"], "running")
        self.assertEqual(self.board.get_attempt(attempt_id)["state"], "running")
        self.assertEqual(self.dispatcher.run_once()["attempt_id"], other["attempt_ids"][0])
        self.assertEqual(self.fake.delivery_count("claude-1"), 2)

    def test_sending_another_step_keeps_the_claimed_attempt_current(self):
        second = self.board.add_step(self.task, "review", "implementer")["step_id"]
        first = self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        attempt_id = first["attempt_ids"][0]

        def build_prompt(attempt):
            self.assertEqual(attempt["attempt_id"], attempt_id)
            self.assertEqual(self.board.get_attempt(attempt_id)["state"], "claimed")
            self.board.decide_and_dispatch(self.task, second, "review cells", TARGET, event_id="click-2")
            return "First step"

        self.dispatcher.prompt_builder = build_prompt
        ended = self.dispatcher.run_once()

        self.assertEqual(ended["state"], "running")
        self.assertEqual(self.fake.delivered["claude-1"], ["First step"])

    def test_recording_a_user_step_decision_keeps_another_step_current(self):
        review = self.board.add_step(self.task, "approve", "user")["step_id"]
        self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        self.board.record_decision(self.task, "approve one cell", step_id=review)
        self.board.record_decision(self.task, "approve both cells", step_id=review)

        self.assertEqual(self.dispatcher.run_once()["state"], "running")

    def test_a_new_send_for_the_same_step_still_supersedes_its_old_decision(self):
        other = self.board.add_step(self.task, "review", "implementer")["step_id"]
        old = self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        new = self.board.decide_and_dispatch(self.task, self.step, "fill with zero", TARGET, event_id="click-2")
        self.board.decide_and_dispatch(self.task, other, "review cells", TARGET, event_id="click-3")

        ended = self.dispatcher.run_once()
        self.assertEqual(ended["attempt_id"], old["attempt_ids"][0])
        self.assertEqual(ended["state"], "cancelled")
        evidence = ended["events"][-1]["evidence"]
        self.assertEqual(evidence["code"], "stale_input")
        self.assertEqual(evidence["reason"], "decision 1 was superseded by 2")
        sent = self.dispatcher.run_once()
        self.assertEqual(sent["attempt_id"], new["attempt_ids"][0])
        self.assertEqual(sent["state"], "running")

    def test_existing_dispatch_and_user_step_records_recover_legacy_decision_scope(self):
        second = self.board.add_step(self.task, "review", "implementer")["step_id"]
        review = self.board.add_step(self.task, "approve", "user")["step_id"]
        self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        self.board.decide_and_dispatch(self.task, second, "review cells", TARGET, event_id="click-2")
        self.board.record_decision(self.task, "approve both cells", step_id=review)
        with self.board.store.transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key LIKE 'decision_step:%'")

        self.assertEqual(self.dispatcher.run_once()["state"], "running")
        self.assertEqual(self.dispatcher.run_once()["state"], "running")

    def test_a_legacy_shared_decision_supersedes_another_step_even_if_used_by_an_intent(self):
        second = self.board.add_step(self.task, "review", "implementer")["step_id"]
        self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        shared = self.board.record_decision(self.task, "fill with zero")
        self.submit(step_id=second, decision_revision=shared["revision"])
        with self.board.store.transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key LIKE 'decision_step:%'")

        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "cancelled")
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "stale_input")
        self.assertEqual(self.dispatcher.run_once()["state"], "running")

    def test_a_failed_attempt_can_be_resent_after_sending_another_step(self):
        second = self.board.add_step(self.task, "review", "implementer")["step_id"]
        failing_target = {"adapter": "fake", "session_ref": "claude-1"}
        first = self.board.decide_and_dispatch(self.task, self.step, "keep empty", failing_target, event_id="click-1")
        self.fake.add_target("claude-1", TargetKind.CLAUDE_AGENT, live=False)
        failed = self.dispatcher.run_once()
        self.assertEqual(failed["attempt_id"], first["attempt_ids"][0])
        self.assertEqual(failed["state"], "failed")
        self.board.decide_and_dispatch(
            self.task, second, "review cells", {"adapter": "fake", "session_ref": "codex-1"}, event_id="click-2",
        )

        self.fake.add_target("claude-1", TargetKind.CLAUDE_AGENT)
        self.board.resend_attempt(failed["attempt_id"])
        self.dispatcher.run_until_idle()

        self.assertEqual([a["state"] for a in self.attempts(first["intent_key"])], ["failed", "running"])
        self.assertEqual(self.fake.delivery_count("claude-1"), 1)

    def test_a_superseded_decision_sends_nothing_and_marks_the_intent_stale(self):
        decided = self.board.decide_and_dispatch(self.task, self.step, "keep empty", TARGET, event_id="click-1")
        self.board.record_decision(self.task, "fill with zero")  # the user changed their mind before dispatch
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "cancelled")
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "stale_input")
        self.assertEqual(self.fake.delivered, {})
        self.assertEqual(self.board.get_intent(decided["intent_key"])["status"], "stale")
        with self.assertRaises(IntentNotResendable):
            self.board.resend(decided["intent_key"])

    def test_a_tampered_input_file_blocks_the_step_and_sends_nothing(self):
        added = self.add_csv()
        intent = self.submit(inputs=[{"artifact_id": added["artifact_id"], "version": 1}])
        path = blob_path(self.board.store, added["sha256"])
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        path.write_text("tampered", encoding="utf-8")
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "failed")
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "input_corrupt")
        self.assertEqual(self.fake.delivered, {})
        self.assertEqual(self.board.get_intent(intent["intent_key"])["status"], "blocked")

    def test_a_missing_input_file_blocks_the_step_and_sends_nothing(self):
        added = self.add_csv()
        self.submit(inputs=[{"artifact_id": added["artifact_id"], "version": 1}])
        blob_path(self.board.store, added["sha256"]).unlink()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "input_missing")
        self.assertEqual(self.fake.delivered, {})


class DeliveryTest(DispatchBase):
    def test_a_queued_attempt_is_delivered_once_and_its_history_records_each_state(self):
        intent = self.submit()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "running")
        self.assertEqual(self.fake.delivery_count("claude-1"), 1)
        self.assertEqual([e["to"] for e in ended["events"]], ["queued", "claimed", "running"])
        self.assertIsNone(self.dispatcher.run_once())
        self.assertEqual(self.fake.delivery_count("claude-1"), 1)
        self.assertEqual(len(self.attempts(intent["intent_key"])), 1)

    def test_an_unobserved_turn_start_is_shown_as_sent_waiting_not_as_running(self):
        self.fake.unobserved_refs.add("claude-1")
        self.submit()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "accepted")
        self.assertEqual(ended["label"], "Sent, waiting for the turn to start")

    def test_a_shell_or_closed_target_gets_nothing_and_the_attempt_fails_with_the_reason(self):
        for ref, code in (("shell-1", "unsupported_target"), ("closed-1", "not_writable")):
            self.submit(target={"adapter": "fake", "session_ref": ref})
            ended = self.dispatcher.run_once()
            self.assertEqual(ended["state"], "failed")
            self.assertEqual(ended["events"][-1]["evidence"]["code"], code)
        self.assertEqual(self.fake.delivered, {})

    def test_an_adapter_without_a_transport_fails_cleanly(self):
        self.submit(target={"adapter": "missing", "session_ref": "x"})
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "no_transport")

    def test_a_lost_receipt_becomes_unknown_sent_and_is_never_resent_automatically(self):
        self.fake.ambiguous_refs.add("claude-1")
        self.submit()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "unknown_sent")
        self.assertEqual(ended["label"], "Not sure it was sent")
        self.assertEqual(ended["primary_action"], "reconcile")
        self.assertFalse(ended["can_resend"])
        for _ in range(3):
            self.assertIsNone(self.dispatcher.run_once())
        self.assertEqual(self.fake.delivery_count("claude-1"), 1)

    def test_reconciling_an_unknown_send_finds_the_delivery_without_sending_again(self):
        self.fake.ambiguous_refs.add("claude-1")
        self.submit()
        self.dispatcher.run_once()
        self.fake.ambiguous_refs.clear()
        resolved = self.dispatcher.recover(lease_seconds=0)
        self.assertEqual([v["state"] for v in resolved], ["running"])
        self.assertEqual(self.fake.delivery_count("claude-1"), 1)
        self.assertEqual(self.dispatcher.recover(lease_seconds=0), [])  # idempotent

    def test_the_user_can_resend_an_unknown_send_only_by_confirming_and_gets_a_separate_attempt(self):
        self.fake.ambiguous_refs.add("claude-1")
        intent = self.submit()
        self.dispatcher.run_once()
        self.fake.ambiguous_refs.clear()
        with self.assertRaises(AttemptActive):
            self.board.resend(intent["intent_key"])
        self.board.resend(intent["intent_key"], confirm_unknown=True)
        self.dispatcher.run_once()
        attempts = self.attempts(intent["intent_key"])
        self.assertEqual([a["number"] for a in attempts], [1, 2])
        self.assertEqual(attempts[0]["state"], "cancelled")
        self.assertEqual(attempts[0]["events"][-1]["evidence"]["reason"], "superseded_by_user")
        self.assertEqual(attempts[1]["state"], "running")
        self.assertNotEqual(attempts[0]["request_id"], attempts[1]["request_id"])

    def test_resend_is_allowed_after_a_failure_but_not_while_live_or_after_success(self):
        failing = self.submit(target={"adapter": "fake", "session_ref": "shell-1"})
        self.dispatcher.run_once()  # fails: a shell never gets a prompt
        self.assertTrue(self.attempts(failing["intent_key"])[0]["can_resend"])
        self.board.resend(failing["intent_key"])
        with self.assertRaises(AttemptActive):  # the new attempt is still queued
            self.board.resend(failing["intent_key"])
        self.dispatcher.run_until_idle()  # the resent attempt fails again, for the same reason
        self.assertEqual([a["state"] for a in self.attempts(failing["intent_key"])], ["failed", "failed"])

        good = self.submit()
        self.dispatcher.run_until_idle()
        attempt_id = self.attempts(good["intent_key"])[0]["attempt_id"]
        self.board.complete_attempt(attempt_id, "succeeded", {})
        with self.assertRaises(IntentNotResendable):
            self.board.resend(good["intent_key"])

    def test_an_outcome_report_can_resolve_an_unknown_send_and_terminal_states_are_final(self):
        self.fake.ambiguous_refs.add("claude-1")
        intent = self.submit()
        self.dispatcher.run_once()
        attempt_id = self.attempts(intent["intent_key"])[0]["attempt_id"]
        done = self.board.complete_attempt(attempt_id, "succeeded", {"via": "worker_done"})
        self.assertEqual(done["state"], "succeeded")
        with self.assertRaises(InvalidTransition):
            self.board.transition_attempt(attempt_id, "running", {})

    def test_two_workers_racing_deliver_every_attempt_exactly_once(self):
        keys = [self.submit(target={"adapter": "fake", "session_ref": "claude-1"}, decision_revision=None,
                            inputs=[], created_by=f"u{n}")["intent_key"] for n in range(1)]
        extra_steps = [self.board.add_step(self.task, f"s{n}", "researcher")["step_id"] for n in range(11)]
        for step in extra_steps:
            keys.append(self.submit(step_id=step)["intent_key"])
        lock = threading.Lock()
        original_send = self.fake.send

        def locked_send(*args, **kwargs):
            with lock:
                return original_send(*args, **kwargs)

        self.fake.send = locked_send

        def work(name):
            local = Board(self.home)
            try:
                Dispatcher(local, {"fake": self.fake}, worker_id=name).run_until_idle()
            finally:
                local.close()

        threads = [threading.Thread(target=work, args=(f"w{n}",)) for n in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.fake.delivery_count("claude-1"), 12)
        for key in keys:
            attempts = self.attempts(key)
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0]["state"], "running")


class StateMachineTest(DispatchBase):
    def test_terminal_states_have_no_exits_and_every_state_has_a_display(self):
        for state in ("succeeded", "failed", "cancelled"):
            self.assertEqual(TRANSITIONS[state], frozenset())
        self.assertEqual(set(DISPLAY), set(TRANSITIONS))
        for target in TRANSITIONS:
            for terminal in ("succeeded", "failed", "cancelled"):
                with self.assertRaises(InvalidTransition):
                    check_transition(terminal, target)

    def test_a_queued_attempt_cannot_jump_straight_to_running(self):
        self.submit()
        attempt_id = self.board.get_task(self.task) and self.board.store.conn.execute(
            "SELECT attempt_id FROM attempts").fetchone()[0]
        with self.assertRaises(InvalidTransition):
            self.board.transition_attempt(attempt_id, "running", {})

    def test_only_one_live_attempt_per_intent_is_possible_at_the_database_level(self):
        intent = self.submit()
        with self.assertRaises(Exception):
            self.board.store.conn.execute(
                "INSERT INTO attempts (attempt_id, intent_key, number, state, request_id, created_by, created_at,"
                " updated_at) VALUES ('AT-X', ?, 99, 'queued', 'req-x', 'test', 'now', 'now')",
                (intent["intent_key"],),
            )


class MigrationTest(TempDirTestCase):
    def test_a_version_1_database_is_upgraded_in_place_and_keeps_its_data(self):
        import sqlite3

        from agent_handoff.store import SCHEMA_PATH

        self.home.mkdir(parents=True)
        conn = sqlite3.connect(self.home / "board.sqlite3")
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA user_version=1")
        conn.execute("INSERT INTO repos VALUES ('r1', 'book', 'git', 'now')")
        conn.execute("INSERT INTO tasks (task_id, repo_id, title, created_at, updated_at) VALUES ('T-1', 'r1', 't', 'n', 'n')")
        conn.commit()
        conn.close()
        store = Store(self.home)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(store.conn.execute("SELECT title FROM tasks").fetchone()[0], "t")
        for table in ("attempts", "comments", "capabilities"):  # tables added by later migrations exist
            store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()


class CrashRecoveryTest(TempDirTestCase):
    """Real processes killed with os._exit, sharing one board database and one file-based host."""

    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(repo, "t")["task_id"]
        self.step = self.board.add_step(self.task, "s", "implementer")["step_id"]
        self.root = self.tmp / "host"

    def host(self, **kwargs) -> FileTransport:
        host = FileTransport(self.root, **kwargs)
        host.set_targets({"agent-1": "claude_agent"})
        return host

    def queue(self, step=None) -> str:
        step = step or self.step
        intent = self.board.submit_intent(self.task, step, {"adapter": "file", "session_ref": "agent-1"})
        return intent["intent_key"]

    def spawn(self, crash_point, mode="once") -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HERE / "crash_worker.py"), str(self.home), str(self.root), crash_point, mode],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)),
        )

    def state_of(self, key) -> str:
        return self.board.get_intent(key)["attempts"][-1]["state"]

    def test_killed_before_sending_then_proven_absent_requeues_and_delivers_exactly_once(self):
        host = self.host()
        key = self.queue()
        self.assertEqual(self.spawn("before_send").returncode, 137)
        self.assertEqual(self.state_of(key), "claimed")
        self.assertEqual(host.deliveries("agent-1"), [])
        dispatcher = Dispatcher(self.board, {"file": host}, worker_id="recoverer")
        self.assertEqual([v["state"] for v in dispatcher.recover(lease_seconds=0)], ["queued"])
        dispatcher.run_until_idle()
        self.assertEqual(self.state_of(key), "running")
        self.assertEqual(len(host.deliveries("agent-1")), 1)

    def test_killed_before_sending_without_proof_becomes_unknown_and_nothing_is_resent(self):
        host = self.host(absence_provable=False)
        key = self.queue()
        self.assertEqual(self.spawn("before_send").returncode, 137)
        dispatcher = Dispatcher(self.board, {"file": host}, worker_id="recoverer")
        self.assertEqual([v["state"] for v in dispatcher.recover(lease_seconds=0)], ["unknown_sent"])
        dispatcher.run_until_idle()
        self.assertEqual(self.state_of(key), "unknown_sent")
        self.assertEqual(host.deliveries("agent-1"), [])
        view = self.board.get_intent(key)["attempts"][-1]
        self.assertEqual((view["label"], view["primary_action"]), ("Not sure it was sent", "reconcile"))
        # Only the user can decide to send anyway, and it becomes a separate attempt.
        self.board.resend(key, confirm_unknown=True)
        dispatcher.run_until_idle()
        self.assertEqual(len(host.deliveries("agent-1")), 1)
        self.assertEqual([a["state"] for a in self.board.get_intent(key)["attempts"]], ["cancelled", "running"])

    def test_killed_right_after_sending_is_found_delivered_and_never_sent_twice(self):
        host = self.host()
        key = self.queue()
        self.assertEqual(self.spawn("after_send").returncode, 137)
        self.assertEqual(self.state_of(key), "claimed")
        self.assertEqual(len(host.deliveries("agent-1")), 1)
        dispatcher = Dispatcher(self.board, {"file": host}, worker_id="recoverer")
        self.assertEqual([v["state"] for v in dispatcher.recover(lease_seconds=0)], ["running"])
        dispatcher.run_until_idle()
        self.assertEqual(dispatcher.recover(lease_seconds=0), [])  # running it again changes nothing
        self.assertEqual(len(host.deliveries("agent-1")), 1)

    def test_a_live_worker_inside_its_lease_is_not_treated_as_dead(self):
        host = self.host()
        key = self.queue()
        self.assertEqual(self.spawn("before_send").returncode, 137)
        dispatcher = Dispatcher(self.board, {"file": host}, worker_id="recoverer")
        self.assertEqual(dispatcher.recover(lease_seconds=3600), [])
        self.assertEqual(self.state_of(key), "claimed")

    def test_two_worker_processes_over_many_attempts_deliver_each_exactly_once(self):
        host = self.host()
        keys = [self.queue(self.board.add_step(self.task, f"s{n}", "researcher")["step_id"]) for n in range(10)]
        workers = [
            subprocess.Popen(
                [sys.executable, str(HERE / "crash_worker.py"), str(self.home), str(self.root), "none", "idle"],
                env=dict(os.environ, PYTHONPATH=str(SRC)),
            )
            for _ in range(2)
        ]
        for worker in workers:
            self.assertEqual(worker.wait(timeout=60), 0)
        log = host.deliveries("agent-1")
        self.assertEqual(len(log), 10)
        self.assertEqual(len({d["request_id"] for d in log}), 10)
        for key in keys:
            self.assertEqual(self.state_of(key), "running")

    def test_after_a_full_restart_the_board_shows_the_same_states(self):
        host = self.host()
        key = self.queue()
        self.spawn("none")
        before = self.board.get_intent(key)
        reopened = Board(self.home)
        self.addCleanup(reopened.close)
        after = reopened.get_intent(key)
        self.assertEqual(json.dumps(before, sort_keys=True), json.dumps(after, sort_keys=True))
        self.assertEqual(len(host.deliveries("agent-1")), 1)
