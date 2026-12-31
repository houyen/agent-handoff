import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import views
from agent_handoff.errors import InvalidInput, NotFound


class CardProgressTest(base.DispatchBase):
    """A card shows each step as a segment and says who is working, so the board can be read at a glance."""

    def setUp(self):
        super().setUp()
        self.second = self.board.add_step(self.task, "write the tests", "implementer")["step_id"]
        self.third = self.board.add_step(self.task, "verify", "verifier")["step_id"]

    def card(self):
        cards = [c for column in views.board_overview(self.board)["columns"].values() for c in column]
        return next(c for c in cards if c["task_id"] == self.task)

    def send(self, step, target=None, task=None):
        key = self.board.submit_intent(task_id=task or self.task, step_id=step, target=target or base.TARGET)["intent_key"]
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

    def test_a_stalled_agent_needs_attention_while_the_later_user_step_waits(self):
        self.board.add_step(self.task, "choose", "user")
        attempt = self.send(self.step)
        self.board.set_stall_state(attempt, {"first_idle": "2026-11-30T09:00:00+00:00", "last_seen": "2026-11-30T09:10:00+00:00",
                                             "flagged": True, "host_state": "ready", "stage": None})
        self.assertEqual(self.card()["step_states"], ["stalled", "waiting", "waiting", "waiting"])
        self.assertEqual(self.card()["reasons"], ["step 1: the agent stopped without finishing"])

    def test_a_step_sent_again_keeps_its_earlier_attempts(self):
        first = self.send(self.step)
        self.board.complete_attempt(first, "succeeded", {"via": "test"})
        second = self.send(self.step, target={**base.TARGET, "session_ref": "another"})
        step = views.card_detail(self.board, self.task)["steps"][0]
        self.assertEqual([a["attempt_id"] for a in step["intent"]["attempts"]], [second])
        self.assertEqual([(a["attempt_id"], a["label"]) for a in step["earlier_attempts"]], [(first, "Done")])

    def test_a_search_does_not_change_how_many_cards_need_the_user(self):
        self.board.complete_attempt(self.send(self.step), "failed", {"via": "test"})
        found = views.board_overview(self.board, query="no such card")
        self.assertEqual((found["counts"]["needs_user"], found["needs_user_total"]), (0, 1))
        self.assertEqual(views.board_overview(self.board, repo_id="other")["needs_user_total"], 0)

    def test_a_new_card_stays_ready_until_its_later_user_step_is_due(self):
        self.board.add_step(self.task, "approve release", "user")
        card = self.card()
        self.assertEqual(card["status"], "ready")
        self.assertEqual(card["step_states"], ["waiting"] * 4)
        self.assertEqual(card["reasons"], [])

    def test_user_only_card_asks_for_each_decision_in_order(self):
        task = self.board.create_task(self.repo, "two approvals")["task_id"]
        first = self.board.add_step(task, "approve", "user")["step_id"]
        self.board.add_step(task, "sign off", "user")

        status = views.derive_status(self.board.store.conn, task, self.board)
        self.assertEqual(status["status"], "needs_user")
        self.assertEqual(status["step_states"], ["attention", "waiting"])
        self.assertEqual(status["reasons"], ["step 1: a decision is needed"])
        self.board.complete_user_step(task, first, event_id="first-approval")
        status = views.derive_status(self.board.store.conn, task, self.board)
        self.assertEqual(status["step_states"], ["done", "attention"])
        self.assertEqual(status["reasons"], ["step 2: a decision is needed"])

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

    def test_card_with_agent_and_user_steps_reaches_done_when_user_step_is_marked_done(self):
        from agent_handoff.transport import TargetKind

        self.fake.add_target("verifier-1", TargetKind.CODEX_AGENT)
        verifier_target = {"adapter": "fake", "session_ref": "verifier-1"}
        user_step = self.board.add_step(self.task, "approve release", "user")["step_id"]
        for step, target in ((self.step, None), (self.second, None), (self.third, verifier_target)):
            attempt = self.send(step, target=target)
            self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        card = self.card()
        self.assertEqual(card["status"], "needs_user")
        self.assertEqual(card["step_states"], ["done", "done", "done", "attention"])

        marked = self.board.complete_user_step(self.task, user_step, note="ship it", event_id="done-1")
        self.assertEqual(marked["step_id"], user_step)
        self.assertEqual(marked["done"]["note"], "ship it")
        self.assertIsNone(marked["done"]["decision_revision"])
        # Repeating is idempotent and preserves the first completion record.
        again = self.board.complete_user_step(self.task, user_step, note="second note", event_id="done-2")
        self.assertEqual(again["done"], marked["done"])

        done_card = self.card()
        self.assertEqual(done_card["status"], "done")
        self.assertEqual(done_card["step_states"], ["done", "done", "done", "done"])
        self.assertEqual(done_card["steps_done"], 4)
        detail = views.card_detail(self.board, self.task)
        self.assertEqual(detail["steps"][-1]["done"], marked["done"])
        self.assertIsNone(detail["steps"][0]["done"])

    def test_decision_without_step_id_does_not_complete_user_step_and_mid_card_gate_surfaces(self):
        task = self.board.create_task(self.repo, "mid-card gate")["task_id"]
        step1 = self.board.add_step(task, "draft", "implementer")["step_id"]
        step2 = self.board.add_step(task, "review", "user")["step_id"]
        step3 = self.board.add_step(task, "ship", "verifier")["step_id"]

        # Save-and-send for step 1 creates a card-level decision without step_id.
        decided = self.board.decide_and_dispatch(
            task, step1, "start draft", base.TARGET, event_id="send-step1",
        )
        self.dispatcher.run_once()
        attempt1 = decided["attempt_ids"][0]
        during = views.derive_status(self.board.store.conn, task, self.board)
        self.assertEqual(during["status"], "in_progress")
        self.assertEqual(during["step_states"], ["running", "waiting", "waiting"])

        # Once step 1 finishes, step 2 (user) must surface in needs_user even though a decision exists.
        self.board.complete_attempt(attempt1, "succeeded", {"via": "test"})
        after_step1 = views.derive_status(self.board.store.conn, task, self.board)
        self.assertEqual(after_step1["status"], "needs_user")
        self.assertEqual(after_step1["step_states"], ["done", "attention", "waiting"])
        self.assertIn("step 2: a decision is needed", after_step1["reasons"])

        # Recording a decision bound to step 2 completes the user step atomically and readies step 3.
        saved = self.board.record_decision(task, "approved with minor tweak", step_id=step2, event_id="dec-step2")
        self.assertEqual(saved["revision"], 2)
        after_step2 = views.derive_status(self.board.store.conn, task, self.board)
        self.assertEqual(after_step2["status"], "ready")
        self.assertEqual(after_step2["step_states"], ["done", "done", "waiting"])
        detail = views.card_detail(self.board, task)
        self.assertEqual(detail["steps"][1]["done"]["decision_revision"], 2)

        # Completing step 3 finishes the whole card.
        from agent_handoff.transport import TargetKind

        self.fake.add_target("verifier-1", TargetKind.CODEX_AGENT)
        attempt3 = self.send(step3, target={"adapter": "fake", "session_ref": "verifier-1"}, task=task)
        self.board.complete_attempt(attempt3, "succeeded", {"via": "test"})
        final = views.derive_status(self.board.store.conn, task, self.board)
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["step_states"], ["done", "done", "done"])

    def test_completing_or_binding_decision_to_non_user_or_unknown_step_is_rejected(self):
        with self.assertRaises(InvalidInput):
            self.board.complete_user_step(self.task, self.step, event_id="bad-1")
        with self.assertRaises(NotFound):
            self.board.complete_user_step(self.task, f"{self.task}.S99", event_id="bad-2")

        decisions_before = self.board.store.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        with self.assertRaises(InvalidInput):
            self.board.record_decision(self.task, "nope", step_id=self.step, event_id="bad-3")
        with self.assertRaises(NotFound):
            self.board.record_decision(self.task, "nope", step_id=f"{self.task}.S99", event_id="bad-4")
        decisions_after = self.board.store.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        self.assertEqual(decisions_after, decisions_before)
