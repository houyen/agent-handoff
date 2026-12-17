from datetime import datetime, timezone

from support import TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff import adapters, intents
from agent_handoff.agent_quota import QuotaGroup, QuotaSnapshot, Window
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.quota_hold import QuotaReading
from agent_handoff.session_cleanup import SessionCleanup


class FakeRegistry:
    """Minimal AgentRegistry double for testing intents capability handling."""

    def __init__(self, profiles: list[AgentProfile]):
        self._profiles = {p.name: p for p in profiles}

    def list(self) -> list[AgentProfile]:
        return list(self._profiles.values())

    def get(self, name: str) -> AgentProfile:
        return self._profiles[name]

    def usable_model(self, name: str, *, today=None, now=None):
        profile = self._profiles[name]
        if "*" in profile.blocks:
            from agent_handoff.errors import TransportError

            raise TransportError("agent blocked", code="agent_blocked")
        return profile, profile.model

    def block(self, name: str, cause: str, *, when=None, model: str = "*") -> None:
        self._profiles[name].blocks[model] = {"cause": cause, "at": (when or datetime.now(timezone.utc)).isoformat()}

    def clear_blocked(self, name: str, *, model: str = "*", cause: str | None = None) -> None:
        blocks = self._profiles[name].blocks
        if model in blocks and (cause is None or blocks[model].get("cause") == cause):
            del blocks[model]


class AdapterCapabilitiesTest(TempDirTestCase):
    def test_capability_table_and_has_capability(self):
        self.assertTrue(adapters.has_capability("orca-orchestration", "profiles"))
        self.assertTrue(adapters.has_capability("orca-orchestration", "workspace"))
        self.assertFalse(adapters.has_capability("orca-orchestration", "live_sessions"))

        self.assertTrue(adapters.has_capability("orca-terminal", "live_sessions"))
        self.assertFalse(adapters.has_capability("orca-terminal", "profiles"))
        self.assertFalse(adapters.has_capability("orca-terminal", "workspace"))

        self.assertTrue(adapters.has_capability("subprocess", "profiles"))
        self.assertFalse(adapters.has_capability("subprocess", "workspace"))
        self.assertFalse(adapters.has_capability("subprocess", "live_sessions"))

        self.assertFalse(adapters.has_capability("unknown-adapter", "profiles"))
        self.assertFalse(adapters.has_capability("unknown-adapter", "live_sessions"))
        self.assertFalse(adapters.has_capability("unknown-adapter", "workspace"))
        self.assertFalse(adapters.has_capability("orca-orchestration", "unknown-capability"))

    def test_adapters_with_capability(self):
        self.assertEqual(set(adapters.adapters_with_capability("profiles")), {"orca-orchestration", "subprocess"})
        self.assertEqual(set(adapters.adapters_with_capability("live_sessions")), {"orca-terminal"})
        self.assertEqual(set(adapters.adapters_with_capability("workspace")), {"orca-orchestration"})
        self.assertEqual(adapters.adapters_with_capability("nonexistent"), ())

    def test_adapter_for_profile_maps_host_to_adapter(self):
        from agent_handoff.errors import InvalidInput

        self.assertEqual(
            adapters.adapter_for_profile(AgentProfile("orca-p", "codex", model="m1", host="orca")),
            "orca-orchestration",
        )
        self.assertEqual(
            adapters.adapter_for_profile(AgentProfile("sub-p", "claude", model="m1", host="subprocess")),
            "subprocess",
        )
        with self.assertRaises(InvalidInput):
            adapters.adapter_for_profile(AgentProfile("bad-p", "codex", model="m1", host="unknown"))


class SubprocessIntentsCapabilityTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.profile = AgentProfile("codex-sub", "codex", model="gpt", host="subprocess", hold_for_quota=True)
        self.registry = FakeRegistry([self.profile])

    def _queue_subprocess(self, count: int = 1, ref: str | None = None) -> list[str]:
        task = self.board.create_task(self.repo, "Subprocess card")["task_id"]
        steps = [self.board.add_step(task, f"Step {i}", "implementer")["step_id"] for i in range(count)]
        self.board.record_decision(task, "go", created_by="user")
        session_ref = ref or self.profile.name
        return [
            self.board.submit_intent(task, step, {"adapter": "subprocess", "session_ref": session_ref})["attempt_ids"][0]
            for step in steps
        ]

    def test_subprocess_attempt_is_treated_as_profile_by_quota_read_needed_and_claim_next(self):
        first, second = self._queue_subprocess(count=2, ref=f"{self.profile.name}@path:{self.repo}")
        conn = self.board.store.conn

        self.assertTrue(intents.quota_read_needed(conn, self.registry, self.now))

        # Without a quota reading, claim_next holds the subprocess attempt instead of claiming it.
        with self.board.store.transaction() as tx:
            claimed = intents.claim_next(tx, "worker-1", self.registry, reading=None, now=self.now)
        self.assertIsNone(claimed)
        self.assertEqual(self.board.get_attempt(first)["held"], {"reason": "quota_unknown", "until": None})

        # With room in quota, claim_next claims the first attempt and holds the second as busy.
        reading = QuotaReading(QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(0.8, None))]), self.now)
        with self.board.store.transaction() as tx:
            claimed = intents.claim_next(tx, "worker-1", self.registry, reading=reading, now=self.now)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["attempt_id"], first)

        with self.board.store.transaction() as tx:
            next_claimed = intents.claim_next(tx, "worker-1", self.registry, reading=reading, now=self.now)
        self.assertIsNone(next_claimed)
        self.assertEqual(self.board.get_attempt(second)["held"], {"reason": "busy", "until": None})

    def test_subprocess_failure_blocks_profile_and_lift_accepted_failure_block_clears_it(self):
        first, second = self._queue_subprocess(count=2)
        reading = QuotaReading(QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(0.8, None))]), self.now)

        with self.board.store.transaction() as tx:
            claimed = intents.claim_next(tx, "worker-1", self.registry, reading=reading, now=self.now)
        self.assertEqual(claimed["attempt_id"], first)
        self.board.complete_attempt(first, "failed", {"reason": "boom"})

        # Next claim_next sees the failed subprocess attempt via the profile SQL filter and blocks the profile.
        with self.board.store.transaction() as tx:
            next_claimed = intents.claim_next(tx, "worker-1", self.registry, reading=reading, now=self.now)
        self.assertIsNone(next_claimed)
        self.assertEqual(self.board.get_attempt(second)["held"], {"reason": "previous_failed", "until": None})
        self.assertEqual(self.profile.blocks.get("*", {}).get("cause"), "failed")

        # Accepting the failed attempt lifts the block via lift_accepted_failure_block.
        with self.board.store.transaction() as tx:
            lifted = intents.lift_accepted_failure_block(tx, self.registry, self.board.get_attempt(first))
        self.assertEqual(lifted, self.profile.name)
        self.assertEqual(self.profile.blocks, {})


class SubprocessServiceDispatchTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.home / "agents.json")
        self.registry.add(AgentProfile("codex-sub", "codex", model="gpt", host="subprocess"), replace=True)
        self.registry.add(AgentProfile("codex-orca", "codex", model="gpt", host="orca"), replace=True)
        self.service._agent_registry = self.registry

    def test_dispatch_resolves_subprocess_profile_target_and_isolation(self):
        task, (step,) = self.make_card()
        untracked = self.repo_a / "notes.tmp"
        untracked.write_text("scratch", encoding="utf-8")
        result = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "event_id": "sub-dispatch-1",
            "step_id": step,
            "text": "Run via subprocess",
            "target": {"adapter": "subprocess", "session_ref": "codex-sub", "isolation": "working_tree"},
            "exclude": ["notes.tmp"],
        })
        attempt_id, = result["attempt_ids"]
        view = self.seed.get_attempt(attempt_id)
        self.assertEqual(view["target"]["adapter"], "subprocess")
        self.assertEqual(view["target"]["session_ref"], f"codex-sub@isolated-wt:{self.repo_a}")
        self.assertEqual(view["target"]["expect"], {"agent": "codex-sub"})
        self.assertEqual(view["target"]["exclude"], ["notes.tmp"])

    def test_profile_target_derives_adapter_from_profile_host(self):
        task, (step1, step2) = self.make_card(steps=2)
        res_sub = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "event_id": "derive-sub",
            "step_id": step1,
            "text": "Derive subprocess adapter",
            "target": {"adapter": "orca-orchestration", "session_ref": "codex-sub", "isolation": "none"},
        })
        res_orca = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "event_id": "derive-orca",
            "step_id": step2,
            "text": "Derive orca adapter",
            "target": {"adapter": "subprocess", "session_ref": "codex-orca", "isolation": "none"},
        })
        self.assertEqual(self.seed.get_attempt(res_sub["attempt_ids"][0])["target"]["adapter"], "subprocess")
        self.assertEqual(self.seed.get_attempt(res_orca["attempt_ids"][0])["target"]["adapter"], "orca-orchestration")


class SessionCleanupLiveBindingTest(TempDirTestCase):
    def test_orca_terminal_binding_still_holds_session_in_cleanup(self):
        board = Board(self.home)
        self.addCleanup(board.close)
        repo = make_git_repo(self.tmp, "book")
        task = board.create_task(repo, "Done card")["task_id"]
        step = board.add_step(task, "Work", "implementer")["step_id"]
        board.record_decision(task, "go", created_by="user")
        attempt_id, = board.submit_intent(
            task, step, {"adapter": "orca-orchestration", "session_ref": "codex-main"},
        )["attempt_ids"]
        board.claim_next("worker-1")
        board.transition_attempt(attempt_id, "running", {})
        board.complete_attempt(attempt_id, "succeeded", {})
        board.bind_session(task, "orca-terminal", "term_handed_1")

        cleanup = SessionCleanup(board, {}, clock=lambda: datetime.now(timezone.utc), stopping=lambda: False)
        view = board.get_attempt(attempt_id)
        self.assertEqual(cleanup._local_hold(view, handle="term_handed_1"), "terminal handed to the user")
        self.assertIsNone(cleanup._local_hold(view, handle="term_other"))
