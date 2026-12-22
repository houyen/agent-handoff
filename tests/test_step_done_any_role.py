import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import views
from agent_handoff.errors import InvalidInput
from test_board_actions import ServiceCase


class StepDoneAnyRoleTest(base.DispatchBase):
    """A step the coordinator did by hand, never sent to an agent, can be marked done with a note."""

    def setUp(self):
        super().setUp()
        self.second = self.board.add_step(self.task, "verify", "verifier")["step_id"]

    def card(self):
        cards = [c for column in views.board_overview(self.board)["columns"].values() for c in column]
        return next(c for c in cards if c["task_id"] == self.task)

    def test_an_unsent_implementer_step_is_marked_done_with_a_note_and_counted_done(self):
        marked = self.board.complete_user_step(self.task, self.step, note="  Done by hand.  ", event_id="hand-1")
        self.assertEqual(marked["step_id"], self.step)
        self.assertEqual(marked["done"]["note"], "Done by hand.")
        self.assertEqual(self.board.complete_user_step(self.task, self.step, note="again", event_id="hand-2")["done"],
                         marked["done"])
        card = self.card()
        self.assertEqual(card["step_states"], ["done", "waiting"])
        self.assertEqual(card["steps_done"], 1)
        self.assertTrue(views.step_is_done(self.board.store.conn, self.task, self.step))
        self.assertEqual(views.card_detail(self.board, self.task)["steps"][0]["done"], marked["done"])
        self.board.complete_user_step(self.task, self.second, note="Checked it myself.", event_id="hand-3")
        card = self.card()
        self.assertEqual((card["status"], card["steps_done"]), ("done", 2))

    def test_a_non_user_step_needs_a_note(self):
        for note in ("", "   ", None):
            with self.assertRaises(InvalidInput):
                self.board.complete_user_step(self.task, self.step, note=note, event_id=f"empty-{note!r}")
        self.assertIsNone(self.board.step_done(self.step))

    def test_a_step_that_ever_had_an_attempt_cannot_be_marked_done(self):
        key = self.submit()["intent_key"]
        attempt = self.attempts(key)[-1]["attempt_id"]
        self.board.withdraw_attempt(attempt)
        self.assertEqual(self.board.get_attempt(attempt)["state"], "cancelled")
        with self.assertRaises(InvalidInput):
            self.board.complete_user_step(self.task, self.step, note="by hand", event_id="after-attempt")
        self.assertIsNone(self.board.step_done(self.step))

    def test_user_steps_still_need_no_note(self):
        user_step = self.board.add_step(self.task, "approve", "user")["step_id"]
        marked = self.board.complete_user_step(self.task, user_step, event_id="user-1")
        self.assertEqual(marked["done"]["note"], "")


class StepDoneAnyRoleHttpTest(ServiceCase):
    def test_http_marks_an_unsent_implementer_step_done_only_with_a_note(self):
        task, (step,) = self.make_card()
        path = f"/api/tasks/{task}/steps/{step}/done"
        self.assertEqual(self.error_code("POST", path, {"event_id": "no-note"}, status=400), "invalid_input")
        done = self.result("POST", path, {"event_id": "with-note", "note": "Did it by hand"})
        self.assertEqual(done["done"]["note"], "Did it by hand")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["status"], "done")
        (card,) = self.result("GET", "/api/board")["columns"]["done"]
        self.assertEqual((card["task_id"], card["steps_done"]), (task, 1))
