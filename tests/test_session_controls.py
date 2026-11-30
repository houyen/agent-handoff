from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase
from test_worktree_manager import ManagerBase

from agent_handoff import attempt_worktrees as store
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import InvalidInput
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService

TARGET = {"adapter": "orca-orchestration", "session_ref": "codex-main"}


class SessionControlsTest(ServiceCase):
    """The user's controls over a host session: keep it open, change their mind, or close it by hand."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", orca_agent="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        self.worker = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), registry, namespace="t")
        self.service = AgentHandoffService(
            self.home, dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": self.worker}, worker_id="svc"))
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token

    def delegated(self, role):
        task = self.seed.create_task(self.repo_a, "BOOK-1")["task_id"]
        step = self.seed.add_step(task, "do it", role)["step_id"]
        self.seed.submit_intent(task_id=task, step_id=step, target=TARGET)
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["attempt_id"]
        note = self.tmp / "note.md"
        note.write_text("found it\n", encoding="utf-8")
        self.seed.add_artifact(task, note, "research_note", name="note.md")
        return task, attempt

    def session(self, task):
        return self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["session"]

    def finish(self):
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.service.collect_now()

    # ---- keep open, and changing one's mind ---------------------------------------------------

    def test_undoing_keep_open_lets_a_read_only_session_close_as_the_policy_says(self):
        task, attempt = self.delegated("researcher")
        self.result("POST", f"/api/attempts/{attempt}/keep-open", {})
        self.finish()
        self.assertFalse(self.session(task)["released"])  # kept open at the user's request
        undone = self.result("POST", f"/api/attempts/{attempt}/keep-open/undo", {})
        self.assertFalse(undone["keep_open_requested"])
        self.service.collect_now()
        self.assertTrue(self.session(task)["released"])
        self.assertEqual(len(self.orca.releases), 1)

    def test_undoing_when_nothing_was_requested_changes_nothing(self):
        task, attempt = self.delegated("researcher")
        self.assertFalse(self.result("POST", f"/api/attempts/{attempt}/keep-open/undo", {})["keep_open_requested"])

    def test_a_session_already_released_cannot_be_asked_to_stay_or_to_go_back(self):
        task, attempt = self.delegated("researcher")
        self.finish()
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/keep-open/undo", {}, status=400), "session_released")

    # ---- closing by hand ----------------------------------------------------------------------

    def test_the_user_closes_the_session_of_a_finished_writing_attempt(self):
        task, attempt = self.delegated("implementer")
        self.finish()
        self.assertFalse(self.session(task)["released"])  # a writing role's session stays open for the user
        closed = self.result("POST", f"/api/attempts/{attempt}/close-session", {})
        self.assertTrue(closed["released"])
        self.assertTrue(self.session(task)["released"])
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/close-session", {}, status=400), "session_released")

    def test_a_session_whose_work_is_not_finished_is_not_closed_from_under_it(self):
        task, attempt = self.delegated("implementer")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/close-session", {}, status=400), "invalid_input")
        self.assertEqual(self.orca.stops + self.orca.releases, [])

    def test_a_worker_the_host_still_calls_unsettled_is_stopped_when_the_user_asks_to_close_it(self):
        task, attempt = self.delegated("implementer")
        self.seed.complete_attempt(attempt, "succeeded", {"via": "test"})  # the agent reported to the board only
        self.result("POST", f"/api/attempts/{attempt}/close-session", {})
        self.assertEqual(len(self.orca.stops), 1)

    def test_only_the_user_may_use_these_controls(self):
        task, attempt = self.delegated("implementer")
        token = self.seed.issue_capability(task, "comment", label="x")
        for path in ("keep-open/undo", "close-session"):
            self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/{path}", {}, token=token, status=403), "forbidden")


class KeepWorkingCopyTest(ManagerBase):
    """`kept` means the user pinned this working copy: no pass removes it, and the user can still remove it."""

    def captured(self):
        attempt = self.new_attempt()
        self.manager.prepare(attempt, str(self.repo))
        self.edit(attempt)
        self.finish(attempt)
        self.manager.capture(attempt)
        return attempt

    def test_a_kept_working_copy_survives_the_sweeps(self):
        attempt = self.captured()
        self.assertEqual(self.manager.keep(attempt)["state"], "kept")
        self.assertEqual(self.manager.sweep(), [])
        self.assertEqual(self.row(attempt)["state"], "kept")

    def test_the_user_can_remove_a_kept_working_copy_or_let_go_of_the_pin(self):
        attempt = self.captured()
        self.manager.keep(attempt)
        self.assertEqual(self.manager.unkeep(attempt)["state"], "captured")
        self.manager.keep(attempt)
        self.assertEqual(self.manager.remove(attempt)["state"], "removed")

    def test_keeping_is_repeatable_and_refused_once_the_copy_is_gone(self):
        attempt = self.captured()
        self.manager.keep(attempt)
        self.assertEqual(self.manager.keep(attempt)["state"], "kept")
        self.manager.remove(attempt)
        with self.assertRaises(InvalidInput):
            self.manager.keep(attempt)
