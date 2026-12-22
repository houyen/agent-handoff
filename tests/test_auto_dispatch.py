import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_board_actions import ServiceCase


class AutoDispatchTest(ServiceCase):
    """A dispatching service starts work that is ready without anyone calling the API, so a chain of steps runs."""

    auto_dispatch = True

    def attempt_state(self, task):
        return self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["state"]

    def test_a_queued_attempt_is_sent_on_the_next_cycle(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task_id=task, step_id=step, target={"adapter": "fake", "session_ref": "agent-1"})
        self.assertEqual(self.attempt_state(task), "queued")
        self.service.collect_cycle()
        self.assertEqual(self.attempt_state(task), "running")

    def test_a_step_waiting_for_an_input_starts_once_the_input_exists(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task_id=task, step_id=step, target={"adapter": "fake", "session_ref": "agent-1"},
                                inputs=[{"artifact_name": "late.csv"}])
        self.service.collect_cycle()
        self.assertEqual(self.fake.delivery_count("agent-1"), 0)  # nothing to send yet
        self.add_csv(task, name="late.csv")
        self.service.collect_cycle()
        self.assertEqual(self.fake.delivery_count("agent-1"), 1)

    def test_nothing_is_sent_when_nothing_is_ready_or_sending_is_paused(self):
        task, (step,) = self.make_card()
        self.service.collect_cycle()
        self.assertEqual(self.fake.delivery_count("agent-1"), 0)
        self.seed.submit_intent(task_id=task, step_id=step, target={"adapter": "fake", "session_ref": "agent-1"})
        self.seed.set_dispatch_enabled(False)
        self.service.collect_cycle()
        self.assertEqual(self.fake.delivery_count("agent-1"), 0)


class RecordingOnlyServiceTest(ServiceCase):
    auto_dispatch = False

    def test_a_service_that_only_records_never_sends_by_itself(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task_id=task, step_id=step, target={"adapter": "fake", "session_ref": "agent-1"})
        self.service.collect_cycle()
        self.assertEqual(self.fake.delivery_count("agent-1"), 0)
