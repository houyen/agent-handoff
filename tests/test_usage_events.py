import json

import test_dispatch_recovery as base


class BoardUsageEventsTest(base.DispatchBase):
    """Board actions leave one usage event each, and a replayed request leaves none."""

    def events(self, kind=None):
        rows = [dict(r) for r in self.board.store.conn.execute("SELECT * FROM usage_events ORDER BY seq")]
        return [r for r in rows if kind is None or r["event"] == kind]

    def setUp(self):
        super().setUp()
        self.board.store.conn.execute("DELETE FROM usage_events")

    def test_creating_a_task_and_adding_steps_is_recorded_with_repo_task_and_role(self):
        with self.board.usage.acting("user", "ui"):
            task = self.board.create_task(self.repo, "another card")["task_id"]
            self.board.add_step(task, "work", "implementer")
        created, added = self.events()
        self.assertEqual((created["event"], created["task_id"], created["actor"], created["surface"]), ("task_created", task, "user", "ui"))
        self.assertTrue(created["repo_id"])
        self.assertEqual((added["event"], added["step_role"]), ("step_added", "implementer"))

    def test_edit_remove_move_rename_and_done_are_recorded(self):
        s2 = self.board.add_step(self.task, "second", "implementer")["step_id"]
        s3 = self.board.add_step(self.task, "choose", "user")["step_id"]
        self.board.store.conn.execute("DELETE FROM usage_events")
        self.board.update_step(self.task, s2, title="x", role="verifier")
        self.board.move_step(self.task, s3, "up")
        self.board.rename_task(self.task, "renamed")
        self.board.complete_user_step(self.task, s3)
        self.board.remove_step(self.task, s2)
        kinds = [e["event"] for e in self.events()]
        self.assertEqual(kinds, ["step_updated", "step_moved", "task_renamed", "step_done", "step_removed"])
        self.assertEqual(json.loads(self.events("step_updated")[0]["detail_json"]), {"title": True, "role": True, "acceptance": False})
        self.assertEqual(self.events("step_moved")[0]["outcome"], "up")
        self.assertEqual(self.events("step_removed")[0]["outcome"], "deleted")

    def test_a_replayed_request_records_nothing_the_second_time(self):
        self.board.add_step(self.task, "once", "implementer", event_id="e1")
        self.board.add_step(self.task, "once", "implementer", event_id="e1")
        self.assertEqual(len(self.events("step_added")), 1)

    def test_a_failed_action_records_nothing(self):
        with self.assertRaises(Exception):
            self.board.update_step(self.task, self.step, role="wizard")
        self.assertEqual(self.events(), [])

    def test_submitting_work_and_attempt_changes_are_recorded(self):
        key = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        submitted = self.events("dispatch_submitted")
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["step_role"], "implementer")
        states = [(e["attempt_id"], e["outcome"]) for e in self.events("attempt_state")]
        self.assertIn((attempt, "succeeded"), states)
        self.assertEqual(states[-1], (attempt, "succeeded"))


from test_board_actions import ServiceCase  # noqa: E402


class ApiUsageEventsTest(ServiceCase):
    def usage(self, kind=None):
        rows = [dict(r) for r in self.seed.store.conn.execute("SELECT * FROM usage_events ORDER BY seq")]
        return [r for r in rows if kind is None or r["event"] == kind]

    def post(self, path, body, client=None, token="user"):
        headers = {"X-Agent-Handoff-Client": client} if client else None
        return self.request("POST", path, body, token=token, headers=headers)

    def setUp(self):
        super().setUp()
        self.task, (self.s1, self.s2) = self.make_card(steps=2)
        self.seed.store.conn.execute("DELETE FROM usage_events")

    def test_a_click_from_the_page_is_an_action_by_the_user_on_the_ui_surface(self):
        self.post(f"/api/tasks/{self.task}/steps/{self.s2}/move", {"direction": "up", "event_id": "m1"}, client="ui")
        (action,) = self.usage("action")
        self.assertEqual((action["actor"], action["surface"], action["outcome"], action["task_id"]),
                         ("user", "ui", "step_move", self.task))
        self.assertTrue(action["repo_id"])
        self.assertIsNotNone(action["duration_ms"])
        self.assertEqual(self.usage("step_moved")[0]["surface"], "ui")

    def test_a_command_from_the_cli_is_a_coordinator_action(self):
        self.post(f"/api/tasks/{self.task}/rename", {"title": "new", "event_id": "n1"}, client="cli")
        (action,) = self.usage("action")
        self.assertEqual((action["actor"], action["surface"]), ("coordinator", "cli"))

    def test_polling_reads_are_not_counted(self):
        self.request("GET", "/api/board")
        self.request("GET", f"/api/tasks/{self.task}")
        self.assertEqual(self.usage("action"), [])

    def test_a_refused_request_records_an_error_with_its_code_and_no_action(self):
        self.post(f"/api/tasks/{self.task}/steps/{self.s2}/move", {"direction": "sideways", "event_id": "m2"}, client="ui")
        self.assertEqual(self.usage("action"), [])
        (error,) = self.usage("api_error")
        self.assertEqual(error["outcome"], "invalid_input")
        self.assertEqual(json.loads(error["detail_json"]), {"status": 400})

    def test_a_replayed_click_is_still_one_step_event_but_each_request_is_an_action(self):
        body = {"direction": "up", "event_id": "same"}
        self.post(f"/api/tasks/{self.task}/steps/{self.s2}/move", body, client="ui")
        self.post(f"/api/tasks/{self.task}/steps/{self.s2}/move", body, client="ui")
        self.assertEqual(len(self.usage("step_moved")), 1)
        self.assertEqual(len(self.usage("action")), 2)
