import unittest

from support import SRC  # noqa: F401

from agent_handoff.lifecycle import Action, Decision, Opener, SessionFacts, decide


def facts(**overrides) -> SessionFacts:
    base = dict(
        opener=Opener.BOARD_SUPERVISED,
        state="done",
        role="researcher",
        artifact_submitted=True,
        worker_done_received=True,
    )
    base.update(overrides)
    return SessionFacts(**base)


class LifecycleDecisionTest(unittest.TestCase):
    def test_a_session_that_has_not_settled_is_never_touched(self):
        for opener in Opener:
            decision = decide(facts(opener=opener, state="working"))
            self.assertEqual(decision.action, Action.WAIT, opener)

    def test_read_only_supervised_roles_are_released_once_the_result_is_stored(self):
        for role in ("researcher", "verifier", "planner"):
            self.assertEqual(decide(facts(role=role)).action, Action.AUTO_RELEASE, role)

    def test_writing_roles_stay_open(self):
        for role in ("implementer", "recorder"):
            self.assertEqual(decide(facts(role=role)).action, Action.KEEP_OPEN, role)

    def test_nothing_is_released_before_the_artifact_is_stored(self):
        decision = decide(facts(artifact_submitted=False))
        self.assertEqual(decision.action, Action.KEEP_OPEN)
        self.assertIn("artifact", decision.reason)

    def test_without_a_worker_done_report_the_board_waits_and_does_not_release(self):
        self.assertEqual(decide(facts(worker_done_received=False)).action, Action.WAIT)

    def test_a_user_keep_open_request_wins_over_the_role_default(self):
        self.assertEqual(decide(facts(keep_open_requested=True)).action, Action.KEEP_OPEN)

    def test_a_session_the_user_is_using_is_kept_open(self):
        self.assertEqual(decide(facts(user_attached_recently=True)).action, Action.KEEP_OPEN)

    def test_failed_supervised_sessions_follow_the_same_rules_as_done_ones(self):
        self.assertEqual(decide(facts(state="failed")).action, Action.AUTO_RELEASE)

    def test_unsupervised_and_user_sessions_never_get_an_automatic_close(self):
        for opener in (Opener.BOARD_UNSUPERVISED, Opener.USER):
            for role in ("researcher", "implementer"):
                decision = decide(facts(opener=opener, role=role))
                self.assertEqual(decision.action, Action.OFFER_CLOSE, (opener, role))
                self.assertNotEqual(decision.action, Action.AUTO_RELEASE)

    def test_unsupervised_sessions_show_nothing_until_the_result_is_stored(self):
        decision = decide(facts(opener=Opener.USER, artifact_submitted=False))
        self.assertEqual(decision.action, Action.NONE)

    def test_unsupervised_sessions_the_user_is_using_get_no_offer(self):
        decision = decide(facts(opener=Opener.BOARD_UNSUPERVISED, user_attached_recently=True))
        self.assertEqual(decision.action, Action.NONE)

    def test_decision_is_a_plain_value(self):
        self.assertEqual(decide(facts()), Decision(Action.AUTO_RELEASE, "read-only role and result stored"))


if __name__ == "__main__":
    unittest.main()
