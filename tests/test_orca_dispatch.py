import time

from orca_fake import FakeOrca
from support import SRC, TempDirTestCase, make_git_repo  # noqa: F401

from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_terminal import OrcaTerminalTransport


class OrcaDispatchTest(TempDirTestCase):
    """Dispatcher + real adapter code + a fake host: the wrong-target cases from the milestone 4 acceptance."""

    def setUp(self):
        super().setUp()
        self.fake = FakeOrca()
        self.fake.add("term-a", "claude")
        self.fake.add("term-b", "claude")
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(repo, "BOOK-17 normalize table")["task_id"]
        self.step = self.board.add_step(self.task, "normalize", "implementer")["step_id"]
        transport = OrcaTerminalTransport(OrcaCli(binary="/fake/orca", runner=self.fake), wait_submit_seconds=1)
        self.dispatcher = Dispatcher(self.board, {"orca-terminal": transport}, worker_id="w1")

    def target(self, ref="term-a", **expect):
        base = {"adapter": "orca-terminal", "session_ref": ref}
        if expect:
            base["expect"] = expect
        return base

    def submit(self, **kwargs):
        return self.board.submit_intent(self.task, self.step, kwargs.get("target") or self.target())

    def last_attempt(self, intent):
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]

    def test_a_correct_target_gets_the_prompt_once_and_the_attempt_runs(self):
        intent = self.submit(target=self.target(agent="claude", worktree_id="wt-1", host="local"))
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "running")
        self.assertEqual(self.fake.delivery_count("term-a"), 1)
        self.assertEqual(self.fake.delivery_count("term-b"), 0)
        self.assertIn(ended["request_id"], self.fake.deliveries["term-a"][0])
        self.assertEqual(self.last_attempt(intent)["state"], "running")

    def test_terminal_a_back_at_a_shell_right_before_sending_means_neither_terminal_gets_the_text(self):
        self.submit()
        self.fake.become_shell("term-a")
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "failed")
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "unsupported_target")
        self.assertEqual((self.fake.delivery_count("term-a"), self.fake.delivery_count("term-b")), (0, 0))

    def test_terminal_a_closed_right_before_sending_means_neither_terminal_gets_the_text(self):
        self.submit()
        self.fake.close("term-a")
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "not_writable")
        self.assertEqual((self.fake.delivery_count("term-a"), self.fake.delivery_count("term-b")), (0, 0))

    def test_a_target_that_moved_to_another_worktree_is_refused(self):
        self.submit(target=self.target(worktree_id="wt-1"))
        self.fake.terminals["term-a"]["worktree"] = "wt-OTHER-REPO"
        ended = self.dispatcher.run_once()
        evidence = ended["events"][-1]["evidence"]
        self.assertEqual(evidence["code"], "target_changed")
        self.assertIn("worktree_id", evidence["reason"])
        self.assertEqual((self.fake.delivery_count("term-a"), self.fake.delivery_count("term-b")), (0, 0))

    def test_a_replaced_process_with_a_different_incarnation_is_refused(self):
        self.submit(target=self.target(incarnation="inc-term-a"))
        self.fake.terminals["term-a"]["incarnation"] = "inc-brand-new-process"
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "target_changed")
        self.assertEqual(self.fake.delivery_count("term-a"), 0)

    def test_an_agent_of_the_wrong_kind_is_refused(self):
        self.fake.add("term-c", "codex")
        self.submit(target=self.target("term-c", agent="claude"))
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "target_changed")
        self.assertEqual(self.fake.delivery_count("term-c"), 0)

    def test_a_busy_agent_fails_the_attempt_and_nothing_is_typed(self):
        self.submit()
        self.fake.terminals["term-a"]["state"] = "working"
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["events"][-1]["evidence"]["code"], "target_busy")
        self.assertEqual(self.fake.delivery_count("term-a"), 0)

    def test_without_a_turn_start_the_attempt_is_accepted_and_later_observed_as_running(self):
        self.fake.never_started.add("term-a")
        self.submit()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "accepted")
        self.assertEqual(self.dispatcher.observe_progress(), [])  # the agent is still idle
        time.sleep(1.1)  # claimed_at has one-second resolution
        self.fake.terminals["term-a"]["state"] = "working"
        self.fake.terminals["term-a"]["state_started_ms"] = int(time.time() * 1000)
        upgraded = self.dispatcher.observe_progress()
        self.assertEqual([v["state"] for v in upgraded], ["running"])
        self.assertEqual(self.fake.delivery_count("term-a"), 1)

    def test_a_working_state_that_began_before_the_claim_does_not_count_as_this_attempts_start(self):
        self.fake.never_started.add("term-a")
        self.submit()
        self.dispatcher.run_once()
        self.fake.terminals["term-a"]["state"] = "working"
        self.fake.terminals["term-a"]["state_started_ms"] = int((time.time() - 3600) * 1000)
        self.assertEqual(self.dispatcher.observe_progress(), [])

    def test_a_lost_reply_then_recovery_finds_the_marker_and_never_resends(self):
        self.fake.lose_reply_for.add("term-a")
        self.submit()
        ended = self.dispatcher.run_once()
        self.assertEqual(ended["state"], "unknown_sent")
        self.assertEqual(self.dispatcher.run_once(), None)
        resolved = self.dispatcher.recover(lease_seconds=0)
        self.assertEqual([v["state"] for v in resolved], ["accepted"])  # found, but start not proven
        self.assertEqual(self.fake.delivery_count("term-a"), 1)

    def test_a_lost_reply_whose_marker_is_gone_stays_unknown_and_only_the_user_can_resend(self):
        self.fake.lose_reply_for.add("term-a")
        intent = self.submit()
        self.dispatcher.run_once()
        self.fake.terminals["term-a"]["tail"] = []  # scrolled away: nothing can be proven
        self.assertEqual(self.dispatcher.recover(lease_seconds=0), [])
        self.assertEqual(self.last_attempt(intent)["state"], "unknown_sent")
        self.assertEqual(self.fake.delivery_count("term-a"), 1)
