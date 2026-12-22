import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import views


class VoidedStepTest(base.DispatchBase):
    """A voided step stays in the record but no longer counts toward the card's progress or status."""

    def setUp(self):
        super().setUp()
        self.second = self.board.add_step(self.task, "write the tests", "implementer")["step_id"]
        self.user_step = self.board.add_step(self.task, "choose", "user")["step_id"]

    def void(self, step_id, reason="added by mistake"):
        self.board.store.conn.execute(
            "UPDATE steps SET voided_at = ?, void_reason = ? WHERE step_id = ?", ("2026-12-02T10:00:00+00:00", reason, step_id)
        )

    def card(self):
        cards = [c for column in views.board_overview(self.board)["columns"].values() for c in column]
        return next(c for c in cards if c["task_id"] == self.task)

    def test_a_new_step_is_not_voided(self):
        steps = {s["step_id"]: s for s in self.board.get_task(self.task)["steps"]}
        self.assertIsNone(steps[self.second]["voided_at"])
        self.assertIsNone(steps[self.second]["void_reason"])

    def test_a_voided_step_is_still_listed_with_its_reason(self):
        self.void(self.second)
        steps = {s["step_id"]: s for s in self.board.get_task(self.task)["steps"]}
        self.assertEqual(steps[self.second]["void_reason"], "added by mistake")
        self.assertIsNotNone(steps[self.second]["voided_at"])

    def test_a_voided_step_does_not_count_in_progress_or_states(self):
        self.assertEqual(self.card()["steps_total"], 3)
        self.void(self.second)
        card = self.card()
        self.assertEqual(card["steps_total"], 2)
        self.assertEqual(card["step_states"], ["waiting", "waiting"])

    def test_a_voided_user_step_no_longer_asks_for_a_decision(self):
        self.board.complete_attempt(self._finished_attempt(), "succeeded", {"via": "test"})
        self.void(self.second)
        self.assertIn("step 3: a decision is needed", self.card()["reasons"])
        self.void(self.user_step)
        self.assertNotIn("step 3: a decision is needed", self.card()["reasons"])

    def test_a_task_whose_remaining_steps_are_done_is_done(self):
        self.board.complete_attempt(self._finished_attempt(), "succeeded", {"via": "test"})
        self.void(self.second)
        self.void(self.user_step)
        self.assertEqual(self.card()["status"], "done")

    def _finished_attempt(self):
        key = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)["intent_key"]
        self.dispatcher.run_once()
        return self.board.get_intent(key)["attempts"][-1]["attempt_id"]
