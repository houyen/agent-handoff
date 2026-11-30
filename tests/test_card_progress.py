import test_dispatch_recovery as base

from agent_handoff import views


class CardProgressTest(base.DispatchBase):
    """A card shows each step as a segment and says who is working, so the board can be read at a glance."""

    def setUp(self):
        super().setUp()
        self.second = self.board.add_step(self.task, "write the tests", "implementer")["step_id"]
        self.third = self.board.add_step(self.task, "verify", "verifier")["step_id"]

    def card(self):
        cards = [c for column in views.board_overview(self.board)["columns"].values() for c in column]
        return next(c for c in cards if c["task_id"] == self.task)

    def send(self, step):
        key = self.board.submit_intent(task_id=self.task, step_id=step, target=base.TARGET)["intent_key"]
        self.dispatcher.run_once()
        return self.board.get_intent(key)["attempts"][-1]["attempt_id"]

    def test_every_step_is_listed_in_order_as_waiting_before_anything_is_sent(self):
        self.assertEqual(self.card()["step_states"], ["waiting", "waiting", "waiting"])

    def test_the_states_follow_each_steps_latest_attempt(self):
        first = self.send(self.step)
        self.assertEqual(self.card()["step_states"], ["running", "waiting", "waiting"])
        self.board.complete_attempt(first, "succeeded", {"via": "test"})
        second = self.send(self.second)
        self.assertEqual(self.card()["step_states"], ["done", "running", "waiting"])
        self.board.complete_attempt(second, "failed", {"via": "test"})
        self.assertEqual(self.card()["step_states"], ["done", "failed", "waiting"])

    def test_a_stalled_agent_and_a_decision_nobody_made_need_attention(self):
        self.board.add_step(self.task, "choose", "user")
        attempt = self.send(self.step)
        self.board.set_stall_state(attempt, {"first_idle": "2026-11-30T09:00:00+00:00", "last_seen": "2026-11-30T09:10:00+00:00",
                                             "flagged": True, "host_state": "ready", "stage": None})
        self.assertEqual(self.card()["step_states"], ["stalled", "waiting", "waiting", "attention"])

    def test_the_card_names_the_agent_working_on_the_active_step_and_only_then(self):
        self.assertIsNone(self.card()["agent"])
        attempt = self.send(self.step)
        self.assertEqual(self.card()["agent"], "claude-1")
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.assertIsNone(self.card()["agent"])

    def test_the_agent_label_prefers_the_account_and_model_the_board_chose(self):
        label = views.agent_label
        self.assertEqual(label({"target": {"session_ref": "pool:antigravity@path:/r"},
                                "model_choice": {"profile": "agy2", "model": "gemini-4-neon-high"}}),
                         "agy2 · gemini-4-neon-high")
        self.assertEqual(label({"target": {"session_ref": "codex-sol@isolated:/r"}, "model_choice": None}), "codex-sol")
        self.assertEqual(label({"target": {"session_ref": "term_123"}, "model_choice": None}), "term_123")
        self.assertIsNone(label({"target": {"session_ref": "pool:antigravity"}, "model_choice": None}))  # not chosen yet
