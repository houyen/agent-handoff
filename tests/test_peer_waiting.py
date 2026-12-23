"""An agent that ended its turn to wait for its peer is not a problem; the user hears about it only when nothing else
can wake it."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_peer_delivery import OrcaPeerBase

from agent_handoff import peers, views
from agent_handoff.dispatch import Dispatcher
from agent_handoff.intents import PAUSED_SUBJECT


class WaitingBase(OrcaPeerBase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
        self.enterContext(patch.object(peers, "utc_now", lambda: self.now.isoformat(timespec="seconds")))
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport}, worker_id="w1",
                                     clock=lambda: self.now)
        self.first_dispatch = next(iter(self.orca.dispatches))

    def works(self, dispatch) -> None:
        self.orca.set_state(dispatch, "ready", stage="input_accepted")
        self.orca.set_activity(dispatch, "working")

    def pauses(self, dispatch) -> dict:
        self.orca.set_state(dispatch, "ready", stage="input_accepted")
        self.orca.set_activity(dispatch, "idle")
        return self.orca.add_inbox_message(
            self.orca.dispatches[dispatch]["run_id"], "escalation", "The worker ended its turn.",
            dispatch_id=dispatch, subject=PAUSED_SUBJECT)

    def look(self, seconds=0) -> list:
        """Passes 15 seconds apart, as the service makes them. Returns the attempts flagged as stopped."""
        flagged = []
        for step in range(seconds // 15 + 1):
            if step:
                self.now += timedelta(seconds=15)
            self.dispatcher.deliver_peer_messages()
            flagged += self.dispatcher.watch_stalls()
            self.dispatcher.watch_inbox()
        return [view["attempt_id"] for view in flagged]

    def card(self) -> dict:
        return views.derive_status(self.board.store.conn, self.task, self.board)

    def peer(self, attempt=None) -> dict:
        return self.board.get_attempt(attempt or self.first)["peer"]


class PeerWaitingTest(WaitingBase):
    def test_waiting_for_a_working_peer_is_quiet_however_long_it_takes(self):
        self.start_other()
        self.works(self.other_dispatch)
        self.pauses(self.first_dispatch)
        self.assertEqual(self.look(1800), [])
        card = self.card()
        self.assertEqual((card["status"], card["reasons"]), ("in_progress", []))
        self.assertNotIn("Waiting", card["active_label"])  # the other step is working, and that is the news
        view = self.board.get_attempt(self.first)
        self.assertEqual((view["messages"], view["stalled"], view["peer"]["status"]), ([], None, "waiting"))
        self.assertEqual(view["peer"]["position"], 2)

    def test_the_terminal_of_a_waiting_agent_is_read_once(self):
        self.start_other()
        self.works(self.other_dispatch)
        self.pauses(self.first_dispatch)
        with patch.object(self.dispatcher, "_diagnose", return_value=None) as diagnose:
            self.look(1800)
        self.assertEqual(diagnose.call_count, 1)

    def test_a_usage_limit_is_reported_even_while_the_peer_works(self):
        self.start_other()
        self.works(self.other_dispatch)
        self.pauses(self.first_dispatch)
        with patch.object(self.dispatcher, "_diagnose", return_value={"cause": "quota", "excerpt": "limit"}):
            self.assertEqual(self.look(330), [self.first])
        self.assertIn("step 1: the agent hit a usage limit", self.card()["reasons"])

    def test_both_paused_with_nothing_on_the_way_needs_the_user(self):
        self.start_other()
        self.pauses(self.first_dispatch)
        self.pauses(self.other_dispatch)
        self.look(30)
        self.assertEqual((self.card()["status"], self.card()["active_label"]), ("in_progress", "Waiting for step 2"))
        self.look(60)
        self.assertEqual(self.card()["reasons"], [
            "step 1: the agent paused, no result yet; step 2 paused too",
            "step 2: the agent paused, no result yet; step 1 paused too"])
        self.assertEqual(len(self.board.get_attempt(self.first)["messages"]), 1)  # what `board wait` reports

    def test_a_message_gives_the_other_agent_time_to_wake(self):
        self.start_other()
        self.pauses(self.first_dispatch)
        self.pauses(self.other_dispatch)
        self.look(75)
        self.assertEqual(self.card()["status"], "needs_user")
        self.send()
        self.assertEqual(self.card()["status"], "in_progress")  # stored, about to be sent
        self.look()
        self.assertEqual(self.card()["status"], "in_progress")
        self.look(75)
        self.assertEqual(self.card()["status"], "needs_user")  # nobody woke

    def test_an_old_pause_says_nothing_once_the_agent_works_again(self):
        self.start_other()
        self.pauses(self.first_dispatch)
        self.pauses(self.other_dispatch)
        self.look(75)
        self.works(self.first_dispatch)
        self.look()
        self.assertEqual(self.card()["reasons"], [])
        self.assertEqual(self.peer()["status"], "working")
        self.assertEqual(self.peer(self.second)["status"], "waiting")

    def test_a_peer_that_ended_leaves_the_waiting_agent_to_the_user(self):
        for outcome in ("succeeded", "failed", "cancelled"):
            with self.subTest(outcome=outcome):
                self.setUp()
                second = self.start_other()
                self.pauses(self.first_dispatch)
                self.works(self.other_dispatch)
                self.look(90)
                if outcome == "cancelled":
                    self.board.transition_attempt(second, "cancelled", {"via": "test"})
                else:
                    self.board.complete_attempt(second, outcome, {"via": "test"})
                self.look()
                self.assertIn("step 1: the agent paused, no result yet; step 2 already ended", self.card()["reasons"])

    def test_a_peer_nobody_sent_is_reported_but_a_queued_one_is_not(self):
        self.pauses(self.first_dispatch)
        self.look(75)
        self.assertEqual(self.card()["reasons"], ["step 1: the agent paused, no result yet; step 2 was not sent"])
        self.submit(step_id=self.other, target={"adapter": "orca-orchestration",
                                                "session_ref": "claude-main@path:/work/book-2"})
        self.assertEqual(self.card()["reasons"], [])

    def test_an_agent_whose_process_ended_is_not_waiting(self):
        self.start_other()
        self.works(self.other_dispatch)
        self.pauses(self.first_dispatch)
        self.orca.set_activity(self.first_dispatch, "idle", liveness="exited")
        self.assertEqual(self.look(330), [self.first])
        self.assertIn("step 1: the agent stopped without finishing", self.card()["reasons"])

    def test_a_question_to_the_user_is_always_shown(self):
        self.start_other()
        self.works(self.other_dispatch)
        self.pauses(self.first_dispatch)
        self.orca.add_inbox_message(self.orca.dispatches[self.first_dispatch]["run_id"], "question", "Which format?",
                                    dispatch_id=self.first_dispatch)
        self.look(15)
        self.assertEqual(self.card()["reasons"], ["step 1: agent question: Which format?"])


class PeerLimitTest(WaitingBase):
    def run_into_the_limit(self):
        for number in range(peers.DEFAULT_MESSAGE_LIMIT):
            self.send(f"message {number}")
        self.assertEqual(self.card()["reasons"], [])  # using them all is fine; wanting more is what the user decides
        with self.assertRaises(peers.PeerLimitReached):
            self.send("one more")

    def test_wanting_more_messages_than_allowed_needs_the_user_until_more_are_allowed(self):
        self.run_into_the_limit()
        self.assertEqual(self.card()["reasons"], ["step 1: used all its 5 messages to the other step"])
        self.board.allow_more_peer_messages(self.task, self.step, 2)
        self.assertEqual(self.card()["reasons"], [])
        self.send("one more")

    def test_answering_the_agent_settles_it_too(self):
        self.run_into_the_limit()
        question = self.orca.add_inbox_message(self.orca.dispatches[self.first_dispatch]["run_id"], "question",
                                               "May I write more?", dispatch_id=self.first_dispatch)
        self.look()
        self.dispatcher.reply_to_attempt(self.first, question["id"], "No, finish alone.")
        self.assertEqual(self.card()["reasons"], [])


class NoPeerTest(WaitingBase):
    def test_a_step_without_a_peer_behaves_as_before(self):
        alone = self.board.add_step(self.task, "write notes", "implementer")["step_id"]
        known = set(self.orca.dispatches)
        attempt = self.start(alone, {"adapter": "orca-orchestration", "session_ref": "codex-main@path:/work/book-3"})
        dispatch = (set(self.orca.dispatches) - known).pop()
        self.works(self.first_dispatch)
        self.pauses(dispatch)
        self.look()
        self.assertIsNone(self.peer(attempt))
        self.assertEqual(self.card()["reasons"], ["step 3: the agent paused, no result yet"])
        self.assertEqual(self.look(330), [attempt])


if __name__ == "__main__":
    unittest.main()
