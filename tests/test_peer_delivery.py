"""Delivering peer messages: at most once, only to a working agent, and over HTTP with the sender's own token."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

import support
import test_orchestration_dispatch as base
from test_board_actions import ServiceCase

from agent_handoff.agents import AgentProfile
from agent_handoff.dispatch import PEER_MESSAGE_NOTE, Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.transport import PEER_WORKER_ENDED, AmbiguousSend, TargetKind

OTHER_TARGET = {"adapter": "orca-orchestration", "session_ref": "claude-main@path:/work/book-2"}


class OrcaPeerBase(base.OrchestrationBase):
    def setUp(self):
        super().setUp()
        self.registry.add(AgentProfile(name="claude-main", agent_cli="claude", model="claude-sonnet-5-5"))
        self.fail_with: TransportError | None = None
        self.fail_command = "send"

        def runner(argv, timeout_s):
            if self.fail_with is not None and argv[1:3] == ["orchestration", self.fail_command]:
                self.orca.calls.append(argv)
                raise self.fail_with
            return self.orca(argv, timeout_s)

        self.transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=runner, sender=lambda: "term_board"), self.registry)
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport}, worker_id="w1")
        self.other = self.board.add_step(self.task, "read the table", "implementer")["step_id"]
        self.board.pair_steps(self.task, self.step, self.other)
        self.first = self.start(self.step, base.TARGET)

    def start(self, step_id, target) -> str:
        attempt = self.submit(step_id=step_id, target=target)["attempt_ids"][0]
        self.dispatcher.run_once()
        self.assertEqual(self.board.get_attempt(attempt)["state"], "accepted")
        return attempt

    def start_other(self) -> str:
        known = set(self.orca.dispatches)
        self.second = self.start(self.other, OTHER_TARGET)
        self.other_dispatch = (set(self.orca.dispatches) - known).pop()
        return self.second

    def send(self, body="fields: id, total") -> int:
        return self.board.add_peer_message(self.first, body)["message_id"]

    def message(self, index=0) -> dict:
        return self.board.peer_messages(self.task)[index]


class DeliveryTest(OrcaPeerBase):
    def test_a_message_reaches_the_agent_on_the_other_step_once(self):
        self.start_other()
        number = self.send()
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [{"message_id": number, "state": "sent"}])
        sent = self.orca.sent_messages[0]
        self.assertEqual(sent["to"], f"dispatch:{self.other_dispatch}")
        self.assertEqual(sent["from"], "term_board")
        self.assertEqual(sent["subject"], "Message from step 1")
        self.assertEqual(sent["body"], PEER_MESSAGE_NOTE + "fields: id, total")
        self.assertEqual(self.message()["to_attempt_id"], self.second)
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [])
        self.assertEqual(len(self.orca.sent_messages), 1)

    def test_messages_go_out_in_the_order_they_were_written(self):
        self.start_other()
        for text in ("one", "two", "three"):
            self.send(text)
        self.dispatcher.deliver_peer_messages()
        self.assertEqual([m["body"].rsplit("\n", 1)[-1] for m in self.orca.sent_messages], ["one", "two", "three"])

    def test_a_message_waits_until_the_other_agent_has_started(self):
        self.send()
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [])
        self.assertEqual(self.message()["state"], "waiting")
        self.start_other()
        self.assertEqual([m["state"] for m in self.dispatcher.deliver_peer_messages()], ["sent"])

    def test_it_goes_to_the_current_attempt_after_the_other_step_was_sent_again(self):
        old = self.start_other()
        old_dispatch = self.other_dispatch
        self.board.complete_attempt(old, "failed", {"via": "test"})
        known = set(self.orca.dispatches)
        again = self.board.resend_attempt(old)["attempt_id"]
        self.dispatcher.run_once()
        new_dispatch = (set(self.orca.dispatches) - known).pop()
        self.send()
        self.dispatcher.deliver_peer_messages()
        self.assertEqual(self.orca.sent_messages[0]["to"], f"dispatch:{new_dispatch}")
        self.assertNotEqual(new_dispatch, old_dispatch)
        self.assertEqual(self.message()["to_attempt_id"], again)

    def test_a_peer_that_ended_after_the_message_was_stored_gets_nothing(self):
        second = self.start_other()
        self.send()
        self.board.complete_attempt(second, "succeeded", {"via": "test"})
        self.dispatcher.deliver_peer_messages()
        self.assertEqual((self.message()["state"], self.message()["reason"]), ("undeliverable", "peer_finished"))
        self.assertEqual(self.orca.sent_messages, [])

    def test_a_worker_the_host_already_settled_gets_nothing(self):
        # The board has not collected the result yet; the host would open a follow-up task for this message.
        self.start_other()
        self.send()
        for state in ("succeeded", "failed"):
            self.orca.set_state(self.other_dispatch, state)
            with self.assertRaises(TransportError) as caught:
                self.transport.send_peer_message({"dispatch_id": self.other_dispatch}, "s", "b")
            self.assertEqual(caught.exception.code, PEER_WORKER_ENDED)
        self.dispatcher.deliver_peer_messages()
        self.assertEqual((self.message()["state"], self.message()["reason"]), ("undeliverable", "peer_finished"))
        self.assertEqual(self.orca.sent_messages, [])

    def test_a_lost_reply_is_unknown_and_never_sent_again(self):
        self.start_other()
        self.send()
        self.fail_with = TransportError("timed out", code="timeout")
        with self.assertRaises(AmbiguousSend):
            self.transport.send_peer_message({"dispatch_id": self.other_dispatch}, "s", "b")
        self.dispatcher.deliver_peer_messages()
        self.assertEqual((self.message()["state"], self.message()["reason"]), ("unknown_sent", "reply_lost"))
        self.fail_with = None
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [])
        self.assertEqual(self.orca.sent_messages, [])

    def test_a_refusal_by_the_host_is_final_and_keeps_its_code(self):
        self.start_other()
        self.send()
        self.fail_with = TransportError("no such dispatch", code="task_not_found")
        self.dispatcher.deliver_peer_messages()
        self.assertEqual((self.message()["state"], self.message()["reason"]), ("undeliverable", "task_not_found"))

    def test_a_host_that_cannot_be_asked_leaves_the_message_waiting(self):
        self.start_other()
        self.send()
        self.fail_command = "worker-show"
        self.fail_with = TransportError("timed out", code="timeout")
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [])
        self.assertEqual(self.message()["state"], "waiting")
        self.fail_with = None
        self.assertEqual([m["state"] for m in self.dispatcher.deliver_peer_messages()], ["sent"])

    def test_a_pass_cut_off_while_sending_leaves_the_message_unknown(self):
        self.start_other()
        number = self.send()
        self.assertTrue(self.board.mark_peer_message(number, "waiting", "sending"))
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [])
        self.assertEqual((self.message()["state"], self.message()["reason"]), ("unknown_sent", "interrupted"))
        self.assertEqual(self.orca.sent_messages, [])

    def test_nothing_is_sent_while_sending_is_switched_off(self):
        self.start_other()
        self.send()
        self.board.set_dispatch_enabled(False)
        self.assertEqual(self.dispatcher.deliver_peer_messages(), [])
        self.assertEqual(self.message()["state"], "waiting")


class PeerHttpTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.fake.add_target("agent-2", TargetKind.CLAUDE_AGENT)
        self.delivered: list[tuple] = []
        self.fake.send_peer_message = lambda ref, subject, body: self.delivered.append((ref, subject, body))
        send = self.fake.send

        def send_with_ref(session_ref, text, request_id):
            from dataclasses import replace

            return replace(send(session_ref, text, request_id), ref={"dispatch_id": session_ref})

        self.fake.send = send_with_ref
        self.task, (self.one, self.two) = self.make_card(steps=2)
        self.seed.pair_steps(self.task, self.one, self.two)
        self.first = self.start(self.one, "agent-1")
        self.second = self.start(self.two, "agent-2")
        self.write = self.seed.write_capability(self.task, self.first, "implementer")

    def start(self, step, ref) -> str:
        attempt = self.seed.submit_intent(self.task, step, {"adapter": "fake", "session_ref": ref})["attempt_ids"][0]
        self.result("POST", "/api/dispatch/run", {})
        return attempt

    def path(self, attempt=None) -> str:
        return f"/api/attempts/{attempt or self.first}/peer-messages"

    def wait_for_delivery(self, count=1) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if [m["state"] for m in self.seed.peer_messages(self.task)].count("sent") >= count:
                return
            time.sleep(0.02)
        self.fail(f"not delivered: {self.seed.peer_messages(self.task)} {self.logs}")

    def test_an_agent_messages_its_peer_and_it_is_sent_without_waiting_for_a_pass(self):
        result = self.result("POST", self.path(), {"body": "fields: id", "event_id": "e-1"}, token=self.write)
        self.assertEqual((result["state"], result["remaining"]), ("waiting", 4))
        self.wait_for_delivery()
        self.assertEqual([(ref["dispatch_id"], body) for ref, _, body in self.delivered],
                         [("agent-2", PEER_MESSAGE_NOTE + "fields: id")])

    def test_the_same_event_id_is_one_message(self):
        for _ in range(2):
            self.result("POST", self.path(), {"body": "fields: id", "event_id": "e-1"}, token=self.write)
        self.wait_for_delivery()
        self.assertEqual(len(self.seed.peer_messages(self.task)), 1)

    def test_only_the_token_of_that_attempt_may_write(self):
        body = {"body": "hello", "event_id": "e-1"}
        self.assertEqual(self.error_code("POST", self.path(self.second), body, token=self.write, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", self.path(), body, status=403), "forbidden")  # the user's own token
        read = self.seed.issue_capability(self.task, "comment", attempt_id=self.first, label="x")
        self.assertEqual(self.error_code("POST", self.path(), body, token=read, status=403), "forbidden")
        self.assertEqual(self.seed.peer_messages(self.task), [])

    def test_a_missing_event_id_and_an_empty_body_are_refused(self):
        self.assertEqual(self.error_code("POST", self.path(), {"body": "x"}, token=self.write, status=400), "invalid_input")
        self.assertEqual(self.error_code("POST", self.path(), {"event_id": "e-1"}, token=self.write, status=400), "invalid_input")

    def test_the_collect_pass_sends_what_was_left_waiting(self):
        self.seed.add_peer_message(self.first, "stored directly")
        self.service.collect_now()
        self.assertEqual([m["state"] for m in self.seed.peer_messages(self.task)], ["sent"])

    def test_the_command_line_sends_and_reports_a_refusal_by_code(self):
        env = dict(os.environ, PYTHONPATH=str(support.SRC), AGENT_HANDOFF_URL=self.service.origin,
                   AGENT_HANDOFF_TOKEN=self.write)
        command = [sys.executable, "-m", "agent_handoff", "remote", "peer", "send", "--attempt", self.first, "--body"]
        done = subprocess.run([*command, "ready"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["result"]["to_step_id"], self.two)
        self.wait_for_delivery()
        self.seed.complete_attempt(self.second, "succeeded", {"via": "test"})
        late = subprocess.run([*command, "too late"], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(late.returncode, 0)
        self.assertIn("peer_finished", late.stdout + late.stderr)


if __name__ == "__main__":
    unittest.main()
