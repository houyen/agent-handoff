import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_board_actions import ServiceCase


class StepEditApiTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.task, (self.s1, self.s2) = self.make_card(steps=2)

    def steps(self):
        return self.result("GET", f"/api/tasks/{self.task}")["steps"]

    def test_update_changes_the_step_and_is_idempotent_on_event_id(self):
        body = {"title": "new title", "role": "researcher", "event_id": "u1"}
        self.result("POST", f"/api/tasks/{self.task}/steps/{self.s2}/update", body)
        self.result("POST", f"/api/tasks/{self.task}/steps/{self.s2}/update", body)
        step = next(s for s in self.steps() if s["step_id"] == self.s2)
        self.assertEqual((step["title"], step["role"]), ("new title", "researcher"))

    def test_update_with_an_approved_check_command_resolves_it_like_add(self):
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/steps/{self.s2}/update",
                                         {"acceptance": [{"text": "x", "command": "nope"}], "event_id": "u2"}), "invalid_input")

    def test_update_needs_an_event_id_and_a_user_token(self):
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/steps/{self.s2}/update", {"title": "x"}), "invalid_input")
        status_code = self.error_code("POST", f"/api/tasks/{self.task}/steps/{self.s2}/update",
                                      {"title": "x", "event_id": "u3"}, token="bogus")
        self.assertTrue(status_code)

    def test_remove_erases_an_unused_step_and_reports_the_mode(self):
        out = self.result("POST", f"/api/tasks/{self.task}/steps/{self.s1}/remove", {"event_id": "r1"})
        self.assertEqual(out["mode"], "deleted")
        self.assertEqual([s["step_id"] for s in self.steps()], [self.s2])
        self.assertEqual(self.steps()[0]["position"], 1)

    def test_move_swaps_two_unused_steps(self):
        self.result("POST", f"/api/tasks/{self.task}/steps/{self.s2}/move", {"direction": "up", "event_id": "m1"})
        self.assertEqual([s["step_id"] for s in self.steps()], [self.s2, self.s1])
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/steps/{self.s2}/move",
                                         {"direction": "up", "event_id": "m2"}, status=400), "invalid_input")

    def test_rename_changes_the_card_title(self):
        self.result("POST", f"/api/tasks/{self.task}/rename", {"title": "  Better name ", "event_id": "n1"})
        self.assertEqual(self.result("GET", f"/api/tasks/{self.task}")["task"]["title"], "Better name")
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/rename", {"title": " ", "event_id": "n2"}), "invalid_input")

    def test_unknown_step_is_not_found(self):
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/steps/nope/remove", {"event_id": "r2"}, status=404), "not_found")
