import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff.errors import InvalidInput, NotFound


class StepEditTest(base.DispatchBase):
    """Edit, remove and reorder steps; a step with history is never erased."""

    def setUp(self):
        super().setUp()
        self.s2 = self.board.add_step(self.task, "write the tests", "implementer")["step_id"]
        self.s3 = self.board.add_step(self.task, "choose", "user")["step_id"]

    def steps(self, include_void=False):
        return [s for s in self.board.get_task(self.task)["steps"] if include_void or not s["voided_at"]]

    def run_first_step(self):
        key = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)["intent_key"]
        self.dispatcher.run_once()
        return self.board.get_intent(key)["attempts"][-1]["attempt_id"]

    # update
    def test_an_unrun_step_can_change_title_role_and_acceptance(self):
        self.board.update_step(self.task, self.s2, title=" better title ", role="researcher",
                               acceptance=[{"text": "it works", "check": "human"}])
        step = next(s for s in self.steps() if s["step_id"] == self.s2)
        self.assertEqual((step["title"], step["role"]), ("better title", "researcher"))
        self.assertEqual(step["acceptance"][0]["text"], "it works")

    def test_an_edit_bumps_the_task_revision(self):
        before = self.board.get_task(self.task)["revision"]
        self.board.update_step(self.task, self.s2, title="x")
        self.assertEqual(self.board.get_task(self.task)["revision"], before + 1)

    def test_a_step_with_an_attempt_only_takes_a_new_title(self):
        self.run_first_step()
        self.board.update_step(self.task, self.step, title="renamed")
        self.assertEqual(self.steps()[0]["title"], "renamed")
        with self.assertRaises(InvalidInput):
            self.board.update_step(self.task, self.step, role="verifier")
        with self.assertRaises(InvalidInput):
            self.board.update_step(self.task, self.step, acceptance=[])

    def test_bad_input_and_unknown_steps_are_rejected(self):
        with self.assertRaises(InvalidInput):
            self.board.update_step(self.task, self.s2, title="  ")
        with self.assertRaises(InvalidInput):
            self.board.update_step(self.task, self.s2, role="wizard")
        with self.assertRaises(InvalidInput):
            self.board.update_step(self.task, self.s2)
        with self.assertRaises(NotFound):
            self.board.update_step(self.task, "nope", title="x")

    # remove
    def test_removing_an_unrun_step_erases_it_and_closes_the_gap(self):
        result = self.board.remove_step(self.task, self.s2)
        self.assertEqual(result["mode"], "deleted")
        self.assertEqual([s["position"] for s in self.steps(True)], [1, 2])
        self.assertEqual([s["step_id"] for s in self.steps(True)], [self.step, self.s3])

    def test_a_step_added_after_a_removal_never_collides_with_an_existing_id(self):
        self.board.remove_step(self.task, self.s2)
        added = self.board.add_step(self.task, "more", "verifier")
        ids = [s["step_id"] for s in self.steps(True)]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(added["position"], 3)

    def test_removing_a_step_that_ran_voids_it_with_a_reason(self):
        attempt = self.run_first_step()
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        result = self.board.remove_step(self.task, self.step, reason="wrong scope")
        self.assertEqual(result["mode"], "voided")
        voided = self.steps(True)[0]
        self.assertEqual(voided["void_reason"], "wrong scope")
        self.assertEqual([s["step_id"] for s in self.steps()], [self.s2, self.s3])
        self.assertEqual(self.remove_again(), "voided")

    def remove_again(self):
        return self.board.remove_step(self.task, self.step)["mode"]

    def test_a_step_with_an_active_attempt_cannot_be_removed(self):
        self.run_first_step()
        with self.assertRaises(InvalidInput):
            self.board.remove_step(self.task, self.step)
        self.assertEqual(len(self.steps()), 3)

    def test_voiding_cancels_an_intent_that_is_still_waiting(self):
        key = self.board.submit_intent(task_id=self.task, step_id=self.s2, target=base.TARGET)["intent_key"]
        conn = self.board.store.conn
        conn.execute("UPDATE attempts SET state = 'cancelled' WHERE intent_key = ?", (key,))
        conn.execute("UPDATE dispatch_intents SET status = 'waiting' WHERE intent_key = ?", (key,))
        self.board.remove_step(self.task, self.s2)
        self.assertNotEqual(self.board.get_intent(key)["status"], "waiting")

    def test_a_done_user_step_is_voided_not_erased(self):
        self.board.complete_user_step(self.task, self.s3)
        self.assertEqual(self.board.remove_step(self.task, self.s3)["mode"], "voided")

    # move
    def test_two_unrun_steps_swap_places(self):
        self.board.move_step(self.task, self.s3, "up")
        self.assertEqual([s["step_id"] for s in self.steps()], [self.step, self.s3, self.s2])
        self.assertEqual([s["position"] for s in self.steps()], [1, 2, 3])
        self.board.move_step(self.task, self.s3, "down")
        self.assertEqual([s["step_id"] for s in self.steps()], [self.step, self.s2, self.s3])

    def test_a_step_cannot_move_past_the_ends_or_over_a_step_that_ran(self):
        with self.assertRaises(InvalidInput):
            self.board.move_step(self.task, self.s3, "down")
        self.run_first_step()
        with self.assertRaises(InvalidInput):
            self.board.move_step(self.task, self.s2, "up")
        with self.assertRaises(InvalidInput):
            self.board.move_step(self.task, self.s2, "sideways")

    def test_a_step_added_after_a_removal_can_move_up(self):
        self.board.remove_step(self.task, self.s2)
        s4 = self.board.add_step(self.task, "later", "verifier")["step_id"]
        self.board.move_step(self.task, s4, "up")
        self.assertEqual([s["step_id"] for s in self.steps()], [self.step, s4, self.s3])


class StepCapabilitiesTest(base.DispatchBase):
    """The card detail tells the UI what each step allows, so the page never guesses."""

    def setUp(self):
        super().setUp()
        self.s2 = self.board.add_step(self.task, "second", "implementer")["step_id"]
        self.s3 = self.board.add_step(self.task, "third", "user")["step_id"]

    def caps(self):
        from agent_handoff import views

        return {s["step_id"]: s["edit"] for s in views.card_detail(self.board, self.task)["steps"]}

    def test_unused_steps_allow_everything_that_fits_their_place(self):
        caps = self.caps()
        self.assertEqual(caps[self.step], {"full": True, "remove": "delete", "up": False, "down": True})
        self.assertEqual(caps[self.s2], {"full": True, "remove": "delete", "up": True, "down": True})
        self.assertEqual(caps[self.s3], {"full": True, "remove": "delete", "up": True, "down": False})

    def test_a_sent_step_only_renames_and_voids_and_blocks_moves_around_it(self):
        key = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)["intent_key"]
        self.dispatcher.run_once()
        caps = self.caps()
        self.assertEqual(caps[self.step], {"full": False, "remove": None, "up": False, "down": False})
        self.assertFalse(caps[self.s2]["up"])
        self.board.complete_attempt(self.board.get_intent(key)["attempts"][-1]["attempt_id"], "succeeded", {"via": "test"})
        self.assertEqual(self.caps()[self.step]["remove"], "void")

    def test_a_voided_step_allows_nothing(self):
        self.board.complete_user_step(self.task, self.s3)
        self.board.remove_step(self.task, self.s3)
        self.assertEqual(self.caps()[self.s3], {"full": False, "remove": None, "up": False, "down": False})
