"""G3: right before an agent is woken, the board checks that the attempt is still wanted.

A newer decision saved while a transport routes or prepares a terminal, a step that already has its answer, and
a question already handled on the host must never wake an agent.
"""

from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from orchestration_fake import FakeOrchestration
from test_orca_worker_transport import FakeClock

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.intents import AlreadyReplied
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.subprocess_transport import SubprocessTransport
from agent_handoff.transport import AmbiguousSend

ORCA_TARGET = {"adapter": "orca-orchestration", "session_ref": "agy2@path:/work/book"}


class OrcaStillWantedTest(base.DispatchBase):
    """Gap A on the Orca worker transport: a decision saved while `send()` runs."""

    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal",
                                       terminal_title="agy2", launch_command="agy2"))
        self.orca = FakeOrchestration()
        clock = FakeClock()
        self.transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), self.registry,
                                             sleep=clock.sleep, monotonic=clock.monotonic)
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport}, worker_id="w1")

    def decide(self) -> str:
        return self.board.decide_and_dispatch(self.task, self.step, "keep empty", ORCA_TARGET,
                                              event_id="click-1")["attempt_ids"][0]

    def supersede_during(self, method: str) -> None:
        original = getattr(self.transport, method)

        def wrapped(*args, **kwargs):
            self.board.record_decision(self.task, "fill with zero")  # the user changed their mind meanwhile
            return original(*args, **kwargs)

        setattr(self.transport, method, wrapped)

    def assert_cancelled_unsent(self, ended: dict) -> None:
        self.assertEqual(ended["state"], "cancelled")
        evidence = ended["events"][-1]["evidence"]
        self.assertEqual(evidence["code"], "stale_input")
        self.assertEqual(evidence["delivered"], "no")
        self.assertEqual(self.orca.start_calls(), [])

    def test_a_decision_saved_during_routing_starts_no_terminal_and_no_worker(self):
        self.decide()
        self.supersede_during("_route_for_send")
        ended = self.dispatcher.run_once()
        self.assert_cancelled_unsent(ended)
        self.assertEqual(self.orca.created_terminals(), [])

    def test_a_decision_saved_while_the_terminal_settles_starts_no_worker(self):
        self.decide()
        self.supersede_during("_ready_terminal")
        ended = self.dispatcher.run_once()
        self.assert_cancelled_unsent(ended)

    def test_nothing_changing_in_between_sends_as_today(self):
        attempt_id = self.decide()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["attempt_id"], attempt_id)
        self.assertEqual(ended["state"], "accepted")
        self.assertEqual(len(self.orca.start_calls()), 1)

    def test_the_hook_saying_no_raises_a_plain_not_ambiguous_error(self):
        hints = {"still_wanted": lambda: "decision 1 was superseded by 2"}
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy2@path:/work/book", "do it", "r1", hints=hints)
        self.assertNotIsInstance(raised.exception, AmbiguousSend)
        self.assertEqual(raised.exception.code, "no_longer_wanted")
        self.assertIn("decision 1 was superseded by 2", str(raised.exception))
        self.assertEqual(self.orca.created_terminals(), [])
        self.assertEqual(self.orca.start_calls(), [])

    def test_without_the_hook_the_transport_behaves_as_today(self):
        self.transport.send("agy2@path:/work/book", "do it", "r1", hints={})
        self.assertEqual(len(self.orca.start_calls()), 1)


class SubprocessStillWantedTest(base.DispatchBase):
    """Gap A on the subprocess transport: a decision saved during routing starts no process."""

    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="claude-headless", agent_cli="claude", host="subprocess",
                                       model="claude-sonnet-4-6"))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake_cli = bin_dir / "claude"
        fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_cli.chmod(0o755)
        self.transport = SubprocessTransport(
            self.registry, state_dir=self.tmp / "subprocess", default_cwd=self.tmp,
            which=lambda cmd: str(bin_dir / cmd) if (bin_dir / cmd).is_file() else None,
        )
        self.dispatcher = Dispatcher(self.board, {"subprocess": self.transport}, worker_id="w1")

    def test_a_decision_saved_during_routing_starts_no_process(self):
        target = {"adapter": "subprocess", "session_ref": "claude-headless"}
        self.board.decide_and_dispatch(self.task, self.step, "keep empty", target, event_id="click-1")
        original = self.transport._route_for_send

        def wrapped(*args, **kwargs):
            self.board.record_decision(self.task, "fill with zero")
            return original(*args, **kwargs)

        self.transport._route_for_send = wrapped
        with patch("agent_handoff.subprocess_transport.subprocess.Popen") as popen:
            ended = self.dispatcher.run_once()
        popen.assert_not_called()
        self.assertEqual(ended["state"], "cancelled")
        evidence = ended["events"][-1]["evidence"]
        self.assertEqual(evidence["code"], "stale_input")
        self.assertEqual(evidence["delivered"], "no")
        self.assertEqual(list((self.tmp / "subprocess").glob("*.json")) if (self.tmp / "subprocess").is_dir() else [],
                         [])

    def test_the_hook_saying_no_starts_no_process(self):
        with patch("agent_handoff.subprocess_transport.subprocess.Popen") as popen:
            with self.assertRaises(TransportError) as raised:
                self.transport.send("claude-headless", "do it", "r1",
                                    hints={"still_wanted": lambda: "step already has a result"})
        popen.assert_not_called()
        self.assertNotIsInstance(raised.exception, AmbiguousSend)
        self.assertEqual(raised.exception.code, "no_longer_wanted")


class StepAlreadyAnsweredTest(base.DispatchBase):
    """Gap B1: a second attempt on a step that already has its answer is never sent."""

    OTHER = {"adapter": "fake", "session_ref": "codex-1"}

    def assert_cancelled_as_answered(self, ended: dict) -> None:
        self.assertEqual(ended["state"], "cancelled")
        evidence = ended["events"][-1]["evidence"]
        self.assertEqual(evidence["code"], "stale_input")
        self.assertEqual(evidence["reason"], "step already has a result")
        self.assertEqual(evidence["delivered"], "no")
        self.assertEqual(self.fake.delivery_count("codex-1"), 0)

    def test_a_step_answered_while_this_attempt_waited_sends_nothing_more(self):
        first = self.submit()
        self.assertEqual(self.dispatcher.run_once()["state"], "running")
        second = self.submit(target=self.OTHER)  # queued while the first still runs
        self.board.complete_attempt(first["attempt_ids"][0], "succeeded", {"via": "cli"})
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["attempt_id"], second["attempt_ids"][0])
        self.assert_cancelled_as_answered(ended)
        self.assertEqual(self.board.get_intent(second["intent_key"])["status"], "stale")

    def test_a_new_send_after_the_step_succeeded_is_a_deliberate_redo_and_goes_out(self):
        # The coordinator sends a step again with clearer instructions after reading its result.
        first = self.submit()
        self.dispatcher.run_once()
        self.board.complete_attempt(first["attempt_ids"][0], "succeeded", {"via": "cli"})
        with self.board.store.transaction() as conn:
            conn.execute("UPDATE attempt_events SET created_at = '2026-01-01T00:00:00+00:00' WHERE attempt_id = ?",
                         (first["attempt_ids"][0],))
        self.submit(target=self.OTHER)
        self.assertEqual(self.dispatcher.run_once()["state"], "running")
        self.assertEqual(self.fake.delivery_count("codex-1"), 1)

    def test_a_step_marked_done_sends_nothing_more(self):
        self.submit(target=self.OTHER)
        with self.board.store.transaction() as conn:
            conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, '{}', '2026-12-22T00:00:00Z')",
                         (f"step_done:{self.step}",))
        self.assert_cancelled_as_answered(self.dispatcher.run_once())

    def test_a_voided_step_sends_nothing(self):
        intent = self.submit(target=self.OTHER)
        attempt_id = intent["attempt_ids"][0]
        with self.board.store.transaction() as conn:
            conn.execute("UPDATE steps SET voided_at = '2026-12-22T00:00:00Z' WHERE step_id = ?", (self.step,))
        check = self.board.check_attempt_inputs(attempt_id)
        self.assertFalse(check["ok"])
        self.assertEqual((check["kind"], check["code"], check["reason"]),
                         ("stale", "stale_input", "step already has a result"))

    def test_a_failed_attempt_whose_result_was_not_accepted_does_not_block_another(self):
        first = self.submit()
        self.dispatcher.run_once()
        self.board.complete_attempt(first["attempt_ids"][0], "failed", {"via": "cli"})
        self.submit(target=self.OTHER)
        self.assertEqual(self.dispatcher.run_once()["state"], "running")
        self.assertEqual(self.fake.delivery_count("codex-1"), 1)

    def test_the_attempt_being_checked_never_counts_against_itself(self):
        first = self.submit()
        attempt_id = first["attempt_ids"][0]
        self.dispatcher.run_once()
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "cli"})
        self.assertEqual(self.board.check_attempt_inputs(attempt_id), {"ok": True})


class ReplyAlreadyHandledTest(base.DispatchBase):
    """Gap B2: a question answered on the host after the last inbox poll gets no second reply."""

    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna", effort="low"))
        self.orca = FakeOrchestration()
        cli = OrcaCli(binary="/fake/orca", runner=self.orca, sender=lambda: "term_board")
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": OrcaWorkerTransport(cli, self.registry)},
                                     worker_id="w1")
        intent = self.submit(target={"adapter": "orca-orchestration", "session_ref": "codex-main@path:/work/book"})
        self.dispatcher.run_once()
        self.attempt = intent["attempt_ids"][0]
        self.dispatch_id = next(iter(self.orca.dispatches))
        self.run_id = self.orca.dispatches[self.dispatch_id]["run_id"]
        self.orca.set_state(self.dispatch_id, "running")
        self.question = self.orca.add_inbox_message(self.run_id, "question", "Use sqlite or json?",
                                                    dispatch_id=self.dispatch_id, subject="Storage")
        self.dispatcher.watch_inbox()
        self.assertEqual(len(self.board.get_attempt(self.attempt)["messages"]), 1)

    def test_a_question_handled_on_the_host_raises_already_replied_and_sends_nothing(self):
        self.question["read"] = 1  # the user answered it in Orca after the last poll
        with self.assertRaises(AlreadyReplied):
            self.dispatcher.reply_to_attempt(self.attempt, self.question["id"], "Use sqlite.")
        self.assertEqual(self.orca.replies, [])
        self.assertEqual(self.orca.sent_messages, [])
        self.assertEqual(self.board.get_attempt(self.attempt)["messages"], [])

    def test_when_the_host_read_fails_the_reply_is_sent_as_today(self):
        self.orca.fail_inbox_code = "orca_down"
        result = self.dispatcher.reply_to_attempt(self.attempt, self.question["id"], "Use sqlite.")
        self.assertTrue(result["replied"])
        self.assertEqual(len(self.orca.replies), 1)

    def test_a_question_still_pending_on_the_host_is_answered(self):
        result = self.dispatcher.reply_to_attempt(self.attempt, self.question["id"], "Use sqlite.")
        self.assertTrue(result["replied"])
        self.assertEqual(len(self.orca.replies), 1)
