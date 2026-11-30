import re

from orchestration_fake import FakeOrchestration
from support import SRC, TempDirTestCase, make_git_repo  # noqa: F401
from test_board_actions import ServiceCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import WEB_DIR, AgentHandoffService
from agent_handoff.transport import TargetKind
from agent_handoff.transport_fake import FakeTransport

TARGET = {"adapter": "orca-orchestration", "session_ref": "codex-main"}


class KeepOpenTest(ServiceCase):
    """The user's "keep open" button: HTTP in, lifecycle policy out, against the orchestration fake."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", orca_agent="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        self.worker = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), registry, namespace="t")
        self.fake = FakeTransport()
        self.fake.add_target("agent-1", TargetKind.CODEX_AGENT)
        self.logs = []
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(
                board, {"orca-orchestration": self.worker, "fake": self.fake}, worker_id="svc"
            ),
            log=self.logs.append,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token

    def delegated_attempt(self, role="researcher", target=TARGET) -> tuple[str, str]:
        task = self.seed.create_task(self.repo_a, "BOOK-1")["task_id"]
        step = self.seed.add_step(task, "look it up", role)["step_id"]
        self.seed.submit_intent(task_id=task, step_id=step, target=target)
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]
        return task, attempt["attempt_id"]

    def store_artifact(self, task: str) -> None:
        note = self.tmp / "note.md"
        note.write_text("found it\n", encoding="utf-8")
        self.seed.add_artifact(task, note, "research_note", name="note.md")

    def finish_on_host(self) -> None:
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.service.collect_now()

    def session(self, task: str) -> dict:
        return self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["session"]

    def test_a_delegated_attempt_offers_the_button_and_a_plain_one_does_not(self):
        task, _ = self.delegated_attempt()
        self.assertEqual(self.session(task), {"can_keep_open": True, "keep_open_requested": False, "released": False, "reusable": False, "closes_after_result": True})
        plain_task, _ = self.delegated_attempt(target={"adapter": "fake", "session_ref": "agent-1"})
        self.assertIsNone(self.session(plain_task))

    def test_pressing_it_is_remembered_and_pressing_twice_is_harmless(self):
        task, attempt = self.delegated_attempt()
        first = self.result("POST", f"/api/attempts/{attempt}/keep-open", {})
        second = self.result("POST", f"/api/attempts/{attempt}/keep-open", {})
        self.assertEqual(first, second)
        self.assertEqual(self.session(task), {"can_keep_open": False, "keep_open_requested": True, "released": False, "reusable": False, "closes_after_result": True})

    def test_a_requested_session_is_not_released_even_for_a_read_only_role_with_its_artifact(self):
        task, attempt = self.delegated_attempt()
        self.result("POST", f"/api/attempts/{attempt}/keep-open", {})
        self.store_artifact(task)
        self.finish_on_host()
        self.service.collect_now()
        self.assertEqual(self.orca.releases, [])
        self.assertFalse(self.session(task)["released"])

    def test_without_the_request_the_same_session_is_released(self):
        task, _ = self.delegated_attempt()
        self.store_artifact(task)
        self.finish_on_host()
        self.assertEqual(len(self.orca.releases), 1)
        self.assertEqual(self.session(task), {"can_keep_open": False, "keep_open_requested": False, "released": True, "reusable": False, "closes_after_result": True})

    def test_asking_after_the_release_says_so_instead_of_pretending(self):
        task, attempt = self.delegated_attempt()
        self.store_artifact(task)
        self.finish_on_host()
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/keep-open", {}, status=400), "session_released")

    def test_an_attempt_the_board_does_not_supervise_cannot_be_kept_open(self):
        _, attempt = self.delegated_attempt(target={"adapter": "fake", "session_ref": "agent-1"})
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/keep-open", {}, status=400), "not_supervised")

    def test_unknown_attempts_and_read_only_tokens_are_refused(self):
        task, attempt = self.delegated_attempt()
        self.assertEqual(self.error_code("POST", "/api/attempts/AT-999/keep-open", {}, status=404), "not_found")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/keep-open", {}, token="bogus", status=401), "unauthorized")
        token = self.seed.issue_capability(task, "comment", label="codex-worker")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/keep-open", {}, token=token, status=403), "forbidden")

    def test_a_shared_terminal_has_no_keep_open_button_because_it_is_never_closed(self):
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="agy2", orca_agent="antigravity", launch="terminal",
                                  terminal_title="agy2", launch_command="agy2"))
        task, attempt = self.delegated_attempt(target={"adapter": "orca-orchestration", "session_ref": "agy2"})
        self.assertEqual(self.session(task),
                         {"can_keep_open": False, "keep_open_requested": False, "released": False, "reusable": True, "closes_after_result": False})
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/keep-open", {}, status=400), "not_supervised")

    def test_a_writing_role_is_never_closed_by_the_board_so_it_offers_no_button(self):
        task, _ = self.delegated_attempt(role="implementer")
        self.assertEqual(self.session(task), {"can_keep_open": False, "keep_open_requested": False,
                                              "released": False, "reusable": False, "closes_after_result": False})

    def test_the_page_offers_the_button_without_building_markup_from_strings(self):
        source = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("/keep-open", source)
        self.assertIsNone(re.search(r"innerHTML", source))
