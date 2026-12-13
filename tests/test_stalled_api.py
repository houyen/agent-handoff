from unittest.mock import patch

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
        registry.add(AgentProfile(name="codex-fb", orca_agent="codex", model="gpt-6-luna", fallback_models=["gpt-6.2-sol"]))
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

    def test_withdrawal_refuses_a_claim_committed_after_it_reads_queued(self):
        task = self.seed.create_task(self.repo_a, "Race a claim")["task_id"]
        step = self.seed.add_step(task, "write it", "implementer")["step_id"]
        target = {"adapter": "orca-orchestration", "session_ref": "codex-main"}
        queued = self.seed.submit_intent(task, step, target)
        attempt, = queued["attempt_ids"]
        read_attempt = self.service.board.get_attempt

        def claim_after_read(attempt_id):
            view = read_attempt(attempt_id)
            self.assertEqual(view["state"], "queued")
            board = Board(self.home)
            try:
                self.assertEqual(board.claim_next("competing-worker")["attempt_id"], attempt_id)
            finally:
                board.close()
            return view

        with patch.object(self.service.board, "get_attempt", side_effect=claim_after_read):
            self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/abandon", {}, status=400),
                             "not_stalled")
        view = self.seed.get_attempt(attempt)
        self.assertEqual(view["state"], "claimed")
        self.assertEqual([event["to"] for event in view["events"]], ["queued", "claimed"])
        self.assertEqual(self.orca.start_calls(), [])
        self.assertEqual(self.orca.stops, [])

    def test_unknown_attempts_and_non_user_tokens_are_refused(self):
        task, attempt = self.sent_attempt()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        self.assertEqual(self.error_code("POST", "/api/attempts/AT-999/abandon", {}, status=404), "not_found")
        token = self.seed.issue_capability(task, "comment", label="codex-worker")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/abandon", {}, token=token, status=403), "forbidden")

    # ---- why the agent stopped -------------------------------------------------------------

    def stall_with_tail(self, lines):
        task, attempt = self.sent_attempt()
        self.orca.set_tail(self.dispatch_id, lines)
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        return task, attempt

    def test_a_quota_message_in_the_terminal_becomes_the_stated_cause(self):
        task, _ = self.stall_with_tail(["thinking", "Third-party quota reached. Please switch to Gemini models"])
        stalled = self.shown(task)["stalled"]
        self.assertEqual(stalled["cause"], "quota")
        self.assertIn("quota reached", stalled["excerpt"])
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertTrue(any("usage limit" in r for r in detail["task"]["reasons"]))

    def test_a_quota_stop_pauses_the_profile_until_it_is_unblocked(self):
        task, _ = self.stall_with_tail(["quota reached"])
        profile = AgentRegistry(self.tmp / "agents.json").get("codex-main")
        self.assertEqual(profile.blocks["gpt-6-luna"]["cause"], "quota")
        # A new send to the same profile is refused before anything reaches the host.
        starts = len(self.orca.start_calls())
        step = self.seed.add_step(task, "again", "implementer")["step_id"]
        self.seed.submit_intent(task_id=task, step_id=step,
                                target={"adapter": "orca-orchestration", "session_ref": "codex-main"})
        self.result("POST", "/api/dispatch/run", {})
        self.assertEqual(len(self.orca.start_calls()), starts)

    def test_a_stop_without_a_known_cause_is_reported_as_before_and_blocks_nothing(self):
        task, _ = self.stall_with_tail(["all done", "waiting for input"])
        stalled = self.shown(task)["stalled"]
        self.assertIsNone(stalled["cause"])
        self.assertEqual(AgentRegistry(self.tmp / "agents.json").get("codex-main").blocks, {})

    def test_the_terminal_is_read_once_per_stall_not_on_every_pass(self):
        self.stall_with_tail(["quota reached"])
        before = len(self.orca.read_calls())
        self.service.collect_now()
        self.service.collect_now()
        self.assertEqual(len(self.orca.read_calls()), before)

    def test_a_failed_read_still_flags_the_stall(self):
        task, _ = self.sent_attempt()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.orca.fail_read = True
        self.service.collect_now()
        self.assertIsNotNone(self.shown(task)["stalled"])
        self.assertIsNone(self.shown(task)["stalled"]["cause"])

    def sent_attempt_to(self, profile):
        task = self.seed.create_task(self.repo_a, "BOOK-4")["task_id"]
        step = self.seed.add_step(task, "write it", "implementer")["step_id"]
        intent = self.seed.submit_intent(task_id=task, step_id=step,
                                         target={"adapter": "orca-orchestration", "session_ref": profile})
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["attempt_id"]
        self.dispatch_id = next(reversed(self.orca.dispatches))
        return task, attempt, intent["intent_key"]

    def test_the_stopped_model_is_paused_for_the_time_the_agent_announced_and_the_next_send_uses_the_fallback(self):
        task, attempt, key = self.sent_attempt_to("codex-fb")
        self.orca.set_state(self.dispatch_id, "ready")
        self.orca.set_tail(self.dispatch_id, ["Third-party quota reached. Resets in 10m43s."])
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        block = AgentRegistry(self.tmp / "agents.json").get("codex-fb").blocks["gpt-6-luna"]
        self.assertEqual(block["cause"], "quota")
        self.assertIsNotNone(block["until"])
        self.result("POST", f"/api/attempts/{attempt}/abandon", {})
        self.seed.resend(key, created_by="user")
        self.result("POST", "/api/dispatch/run", {})
        argv = self.orca.start_calls()[-1]
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.2-sol")

    def test_a_signed_out_agent_pauses_the_whole_profile_even_with_fallbacks(self):
        task, _, _ = self.sent_attempt_to("codex-fb")
        self.orca.set_state(self.dispatch_id, "ready")
        self.orca.set_tail(self.dispatch_id, ["Error: not logged in"])
        self.orca.set_activity(self.dispatch_id, "idle")
        self.service.collect_now()
        self.assertEqual(self.shown(task)["stalled"]["cause"], "auth")
        self.assertIn("*", AgentRegistry(self.tmp / "agents.json").get("codex-fb").blocks)
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertTrue(any("sign in" in r for r in detail["task"]["reasons"]))
