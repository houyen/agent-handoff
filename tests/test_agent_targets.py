from datetime import datetime, timezone

from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService, profile_targets


class ProfileTargetsTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        self.registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-3.8-flash-high"))

    def by_name(self):
        return {t["session_ref"]: t for t in profile_targets(self.registry)}

    def test_each_profile_is_a_target_the_dispatcher_can_check(self):
        got = self.by_name()["codex-main"]
        self.assertEqual(got["adapter"], "orca-orchestration")
        self.assertEqual(got["kind"], "profile")
        self.assertTrue(got["usable"])
        self.assertEqual(got["expect"], {"agent": "codex-main"})
        self.assertIn("gpt-6-luna", got["label"])

    def test_a_paused_profile_is_listed_but_not_usable_and_says_why(self):
        self.registry.block("agy", "quota", model="gemini-3.8-flash-high", when=datetime(2026, 12, 1, tzinfo=timezone.utc))
        got = self.by_name()["agy"]
        self.assertFalse(got["usable"])
        self.assertIn("usage limit", got["note"])
        self.assertIn("agent unblock", got["note"])

    def test_a_paused_model_with_a_fallback_leaves_the_profile_usable_and_says_which_model_will_run(self):
        self.registry.add(AgentProfile(name="fb", agent_cli="antigravity", model="m1", fallback_models=["m2"]))
        self.registry.block("fb", "quota", model="m1")
        got = self.by_name()["fb"]
        self.assertTrue(got["usable"])
        self.assertEqual(got["model"], "m2")
        self.assertIn("m2", got["note"])
        self.assertTrue(got["paused"])

    def test_disabled_and_expired_profiles_are_listed_with_their_reason(self):
        self.registry.set_enabled("agy", False)
        self.registry.add(AgentProfile(name="old", agent_cli="codex", model="gpt-6-luna", expires_on=datetime(2020, 1, 1).date()))
        got = self.by_name()
        self.assertEqual((got["agy"]["usable"], got["old"]["usable"]), (False, False))
        self.assertIn("disabled", got["agy"]["note"])
        self.assertIn("expired", got["old"]["note"])

    def test_a_profile_is_suggested_only_for_the_roles_the_user_set(self):
        self.assertEqual(self.by_name()["codex-main"]["suggested_for"], [])
        self.registry.set_suggested("codex-main", ["implementer", "recorder"])
        self.assertEqual(self.by_name()["codex-main"]["suggested_for"], ["implementer", "recorder"])

    def test_a_pool_is_suggested_instead_of_the_member_that_carries_the_setting(self):
        tiers = {"balanced": [["gemini-4-hydrogen-high"]]}
        for name in ("p1", "p2"):
            self.registry.add(AgentProfile(name=name, agent_cli="antigravity", launch="terminal", terminal_title=name,
                                           launch_command=name, pool="shared", model_tiers=tiers))
        self.registry.set_suggested("p2", ["implementer"])
        got = self.by_name()
        self.assertEqual((got["pool:shared"]["suggested_for"], got["p2"]["suggested_for"]), (["implementer"], []))

    def test_no_registry_file_means_no_profile_targets(self):
        self.assertEqual(profile_targets(AgentRegistry(self.tmp / "none.json")), [])

    def test_subprocess_profile_and_pool_targets_carry_subprocess_adapter(self):
        from agent_handoff.service import orca_targets_provider

        self.registry.add(AgentProfile(
            name="claude-sub", agent_cli="claude", host="subprocess", model="claude-sonnet-4-6",
            pool="subpool", model_tiers={"strong": [["claude-opus-4-6"]]},
        ))
        self.registry.add(AgentProfile(
            name="codex-sub", agent_cli="codex", host="subprocess", model="gpt-6-luna",
            pool="subpool", model_tiers={"strong": [["gpt-6-luna"]]},
        ))
        by_ref = self.by_name()
        self.assertEqual(by_ref["codex-main"]["adapter"], "orca-orchestration")
        self.assertEqual(by_ref["claude-sub"]["adapter"], "subprocess")
        self.assertEqual(by_ref["codex-sub"]["adapter"], "subprocess")
        self.assertEqual(by_ref["pool:subpool"]["adapter"], "subprocess")

        orca = FakeOrchestration()
        orca.add_terminal("term_1", "live-claude", "claude")
        provider = orca_targets_provider(self.registry, cli=OrcaCli(binary="/fake/orca", runner=orca))
        provided = {t["session_ref"]: t for t in provider()["targets"]}
        self.assertEqual(provided["term_1"]["adapter"], "orca-terminal")
        self.assertEqual(provided["codex-main"]["adapter"], "orca-orchestration")
        self.assertEqual(provided["claude-sub"]["adapter"], "subprocess")
        self.assertEqual(provided["pool:subpool"]["adapter"], "subprocess")


class ProfileDispatchTest(ServiceCase):
    """Choosing a profile and a worktree mode in the card becomes the target string the transport understands."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), registry, namespace="ns")
        self.registry = registry
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}, worker_id="svc"),
            targets_provider=lambda: {"available": True, "note": "", "targets": profile_targets(registry)},
            agent_registry=registry,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token
        self.task = self.seed.create_task(self.repo_a, "BOOK-1")["task_id"]
        self.step = self.seed.add_step(self.task, "write it", "implementer")["step_id"]
        self.checkout = self.seed.repo_checkout_path(self.task)

    def send(self, isolation=None, **target):
        body = {"text": "go", "step_id": self.step, "event_id": f"e-{isolation}",
                "target": {"adapter": "orca-orchestration", "session_ref": "codex-main", **target}}
        if isolation is not None:
            body["target"]["isolation"] = isolation
        self.result("POST", f"/api/tasks/{self.task}/dispatch", body)
        shown = self.result("GET", f"/api/tasks/{self.task}")
        return shown["steps"][0]["intent"]["attempts"][-1]["target"]

    def test_the_provider_serves_profiles_over_http(self):
        targets = self.result("GET", "/api/targets")["targets"]
        self.assertEqual([t["session_ref"] for t in targets], ["codex-main"])

    def test_own_worktree_from_head(self):
        self.assertEqual(self.send("head")["session_ref"], f"codex-main@isolated:{self.checkout}")

    def test_own_worktree_from_the_working_tree(self):
        self.assertEqual(self.send("working_tree")["session_ref"], f"codex-main@isolated-wt:{self.checkout}")

    def test_shared_checkout_is_the_explicit_no_isolation_choice(self):
        self.assertEqual(self.send("none")["session_ref"], f"codex-main@path:{self.checkout}")

    def test_the_host_never_decides_the_checkout_and_expect_is_set_by_the_server(self):
        got = self.send("head", expect={"agent": "someone-else"})
        self.assertEqual(got["expect"], {"agent": "codex-main"})

    def test_a_missing_or_unknown_isolation_is_refused_instead_of_guessed(self):
        for bad in (None, "sideways"):
            body = {"text": "go", "step_id": self.step, "event_id": f"bad-{bad}",
                    "target": {"adapter": "orca-orchestration", "session_ref": "codex-main", "isolation": bad}}
            if bad is None:
                del body["target"]["isolation"]
            self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/dispatch", body, status=400), "invalid_input")

    def test_a_profile_name_cannot_smuggle_its_own_worktree(self):
        body = {"text": "go", "step_id": self.step, "event_id": "smuggle",
                "target": {"adapter": "orca-orchestration", "session_ref": "codex-main@path:/etc", "isolation": "head"}}
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/dispatch", body, status=400), "invalid_input")

    def test_unblock_lifts_the_pauses_of_one_profile_for_the_user_only(self):
        self.registry.block("codex-main", "quota", model="gpt-6-luna")
        self.assertFalse(self.result("GET", "/api/targets")["targets"][0]["usable"])
        token = self.seed.issue_capability(self.task, "comment", label="codex-worker")
        self.assertEqual(self.error_code("POST", "/api/agents/codex-main/unblock", {}, token=token, status=403), "forbidden")
        self.result("POST", "/api/agents/codex-main/unblock", {})
        self.assertTrue(self.result("GET", "/api/targets")["targets"][0]["usable"])

    def test_unblocking_an_unknown_profile_is_not_found(self):
        self.assertEqual(self.error_code("POST", "/api/agents/nope/unblock", {}, status=404), "not_found")
