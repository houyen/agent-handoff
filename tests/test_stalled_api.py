from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService


class StalledApiTest(ServiceCase):
    """The user's way out of a stalled attempt, over HTTP, and the periodic pass that raises the signal."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", orca_agent="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), registry, namespace="ns")
        self.logs = []
        self.service = AgentHandoffService(
            self.home,
            # stall_after_seconds=0: the first sighting of an idle agent already counts, so no waiting in tests
            dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}, worker_id="svc",
                                                        stall_after_seconds=0),
            log=self.logs.append,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token

    def sent_attempt(self):
        task = self.seed.create_task(self.repo_a, "BOOK-3")["task_id"]
        step = self.seed.add_step(task, "write it", "implementer")["step_id"]
        self.seed.submit_intent(task_id=task, step_id=step,
                                target={"adapter": "orca-orchestration", "session_ref": "codex-main"})
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["attempt_id"]
        self.dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(self.dispatch_id, "ready")
        return task, attempt

    def shown(self, task):
        return self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]

    def test_an_idle_agent_is_flagged_on_the_card_and_the_card_needs_the_user(self):
        task, _ = self.sent_attempt()
        self.assertIsNone(self.shown(task)["stalled"])
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        self.assertEqual(self.shown(task)["stalled"]["host_state"], "ready")
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["task"]["status"], "needs_user")
        self.assertTrue(any("stopped" in r for r in detail["task"]["reasons"]))

    def test_abandoning_cancels_the_attempt_and_stops_the_worker(self):
        task, attempt = self.sent_attempt()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        done = self.result("POST", f"/api/attempts/{attempt}/abandon", {})
        self.assertEqual(done["state"], "cancelled")
        self.assertEqual(self.orca.stops, [self.dispatch_id])
        self.assertTrue(self.shown(task)["can_resend"])
        self.assertFalse(self.shown(task)["session"]["can_keep_open"])  # the worker is stopped: nothing to keep

    def test_a_working_agent_cannot_be_abandoned(self):
        _, attempt = self.sent_attempt()
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/abandon", {}, status=400), "not_stalled")
        self.assertEqual(self.orca.stops, [])

    def test_unknown_attempts_and_non_user_tokens_are_refused(self):
        task, attempt = self.sent_attempt()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        self.assertEqual(self.error_code("POST", "/api/attempts/AT-999/abandon", {}, status=404), "not_found")
        token = self.seed.issue_capability(task, "comment", label="codex-worker")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/abandon", {}, token=token, status=403), "forbidden")
