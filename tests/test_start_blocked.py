import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import views
from agent_handoff.prompts import ContextPrompt
from agent_handoff.roles import RoleBriefs

BLOCKED = {
    "message_id": "m1", "type": "escalation", "subject": "Worker needs a person before it can start",
    "body": 'Worker term_1 needs a person before it can start task "board task" (task_1): its agent is showing a '
            "workspace trust prompt. Orca has not typed the brief.\nWorker's screen:\nTrust this repository?",
}


class StartBlockedTest(base.DispatchBase):
    def unsure_attempt(self, *messages):
        self.submit()
        attempt = self.board.attempts_in_states(("queued",))[-1]["attempt_id"]
        self.board.transition_attempt(attempt, "claimed", {"worker": "w"})
        self.board.transition_attempt(attempt, "unknown_sent", {"delivery": "unknown"})
        self.board.set_inbox_state(attempt, {"messages": list(messages)})
        return attempt

    def reasons(self):
        return views.derive_status(self.board.store.conn, self.task, self.board)["reasons"]

    def test_the_card_says_which_screen_waits_for_the_user(self):
        attempt = self.unsure_attempt(BLOCKED)
        self.assertEqual(self.reasons(), [
            "step 1: the agent has not started: answer the workspace trust prompt in its Orca terminal"])
        view = self.board.get_attempt(attempt)
        self.assertEqual(view["label"], "Needs you in its terminal")
        self.assertIsNone(view["primary_action"], "sending again would stop at the same screen")
        self.assertEqual([message["message_id"] for message in view["messages"]], ["m1"])

    def test_an_unknown_screen_is_still_reported(self):
        self.unsure_attempt({**BLOCKED, "body": "the host changed its wording"})
        self.assertEqual(self.reasons(), [
            "step 1: the agent has not started: answer the question in its Orca terminal"])

    def test_an_unsure_send_without_that_message_still_asks_to_check_first(self):
        attempt = self.unsure_attempt({**BLOCKED, "subject": "Worker lost without reporting"})
        self.assertEqual(self.reasons(), ["step 1: not sure it was sent"])
        self.assertEqual(self.board.get_attempt(attempt)["primary_action"], "reconcile")

    def test_the_notice_ends_once_the_agent_runs(self):
        attempt = self.unsure_attempt(BLOCKED)
        self.board.transition_attempt(attempt, "running", {"via": "test"})
        self.assertEqual(self.board.get_attempt(attempt)["label"], "Running")
        self.assertFalse([reason for reason in self.reasons() if "has not started" in reason])


class VerifierCriteriaTest(base.DispatchBase):
    def prompt(self, role):
        step = self.board.add_step(self.task, "x", role, [{"text": "rules hold", "check": "human"}])["step_id"]
        self.submit(step_id=step)
        return ContextPrompt(self.board)(self.board.attempts_in_states(("queued",))[-1])

    def test_a_verifier_is_not_told_that_a_criterion_is_for_a_human(self):
        self.assertIn("- rules hold\n", self.prompt("verifier"))

    def test_other_roles_still_see_who_checks_a_criterion(self):
        self.assertIn("- rules hold [human]", self.prompt("implementer"))

    def test_the_brief_asks_for_pass_when_a_check_found_nothing_wrong(self):
        text = RoleBriefs().snapshot("verifier")["text"]
        self.assertIn("checked and found nothing wrong is `pass`", text)
        self.assertNotIn("needs human judgment is marked", text)
