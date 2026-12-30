import json
import threading
from datetime import datetime, timezone

from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo
from test_agent_quota import MODELS
from test_model_routing import MODELS_ALL, ROLE_TIERS, TIERS, USAGE_ALL
from test_orca_worker_transport import FakeClock
from test_board_actions import ServiceCase

from agent_handoff.agent_quota import ModelCatalog, QuotaReader
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.doctor import check_agents
from agent_handoff.errors import InvalidInput, TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService, profile_targets

POOL = "pool:antigravity"
# agy: Claude and GPT at 48% a week. agy2: everything nearly full.
USAGE_AGY = USAGE_ALL
USAGE_AGY2 = (USAGE_ALL.replace("0.4828", "1.0").replace("0.9657", "1.0").replace("0.971", "0.99")
              .replace("0.9899", "1.0"))


class ByCommand:
    """A fake `agy` that answers per account command, like the real wrappers do."""

    def __init__(self, usage_by_command):
        self.usage_by_command, self.calls = usage_by_command, []

    def __call__(self, argv, timeout_s):
        self.calls.append(argv)
        if "/usage" in argv:
            if argv[0] not in self.usage_by_command:
                raise OSError("no such command")
            return 0, self.usage_by_command[argv[0]]
        return 0, MODELS_ALL


class PoolBase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-3.8-flash-high", pool="antigravity",
                                       model_tiers=TIERS, role_tiers=ROLE_TIERS))
        self.registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal", terminal_title="agy2",
                                       launch_command="agy2", pool="antigravity", model_tiers=TIERS, role_tiers=ROLE_TIERS))
        self.orca = FakeOrchestration()
        self.orca.rewrite_titles_to = "agy2"
        self.agy = ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2})
        self.build()

    def build(self):
        clock = FakeClock()
        self.transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=self.orca), self.registry, namespace="ns",
            sleep=clock.sleep, monotonic=clock.monotonic,
            quota=QuotaReader(self.agy, clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)),
            clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))

    def send(self, request="r1", ref=POOL, **hints):
        hints = dict(hints)
        return self.transport.send(ref, "do it", request, hints=hints), hints


class PoolSelectionTest(PoolBase):
    def test_the_account_with_more_room_in_the_group_the_task_needs_is_chosen(self):
        receipt, hints = self.send(role="verifier", tier="auto")
        self.assertEqual(hints["choice"]["profile"], "agy2")  # agy has Claude at 48%; agy2 has it full
        self.assertEqual(hints["choice"]["model"], "claude-opus-5-5-high")
        self.assertEqual(receipt.ref["profile"], "agy2")

    def test_a_cheap_task_goes_where_the_gemini_group_has_more_room(self):
        _, hints = self.send(role="recorder", tier="auto")
        self.assertEqual(hints["choice"]["profile"], "agy2")  # 99% against 97%
        self.assertEqual(hints["choice"]["model"], "gemini-3.8-flash-medium")

    def test_an_account_that_is_paused_as_a_whole_is_skipped(self):
        self.registry.block("agy2", "auth")
        _, hints = self.send(role="verifier", tier="auto")
        self.assertEqual(hints["choice"]["profile"], "agy")

    def test_an_account_whose_group_is_spent_gives_way_to_the_other(self):
        self.agy = ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2.replace("0.99", "0.02", 1)})
        self.build()
        # agy2's Gemini group is spent but its Claude group is full: it still serves a task that fits Claude.
        _, hints = self.send(role="verifier", tier="auto")
        self.assertEqual(hints["choice"]["profile"], "agy2")
        self.assertEqual(hints["choice"]["model"], "claude-opus-5-5-high")

    def test_an_account_that_would_have_to_downgrade_loses_to_one_that_does_not(self):
        self.registry.block("agy2", "quota", model="gemini-4-neon-high")
        self.registry.block("agy2", "quota", model="claude-opus-5-5-high")
        _, hints = self.send(role="verifier", tier="auto")
        self.assertEqual(hints["choice"]["profile"], "agy")
        self.assertFalse(hints["choice"]["downgraded"])

    def test_the_pool_does_not_start_a_worker_if_every_reading_fails(self):
        self.agy = ByCommand({})
        self.build()
        with self.assertRaises(TransportError) as raised:
            self.send(role="verifier", tier="auto")
        self.assertEqual(raised.exception.code, "quota_unreadable")
        self.assertIn("quota", str(raised.exception).lower())
        self.assertEqual(self.orca.start_calls(), [])

    def test_pool_keeps_no_model_available_when_one_account_was_read_and_had_no_room(self):
        self.agy = ByCommand({"agy": USAGE_AGY.replace("0.971", "0.02").replace("0.4828", "0.02")})
        self.build()
        with self.assertRaises(TransportError) as raised:
            self.send(role="verifier", tier="auto")
        self.assertEqual(raised.exception.code, "no_model_available")
        self.assertEqual(self.orca.start_calls(), [])

    def test_pool_survives_failed_fresh_read_with_recent_good_reading_and_marks_stale_event(self):
        self.transport.preview(POOL, "verifier", "auto")
        self.agy = ByCommand({})  # fresh reads now fail for both accounts
        clock = FakeClock()
        # Keep the same QuotaReader so the recent reading is preserved.
        self.transport._quota._run = self.agy
        events = []
        receipt, hints = self.send(role="verifier", tier="auto", routing_events=events)
        self.assertEqual(receipt.ref["profile"], "agy2")
        self.assertNotIn("quota_before", hints["choice"])
        self.assertIn("earlier reading", hints["choice"]["reason"])
        route_event = next(e for e in events if e[0] == "model_route")
        self.assertEqual(route_event[1], "selected")
        self.assertTrue(route_event[2].get("quota_stale"))
        account_events = [e for e in events if e[0] == "model_route_account"]
        self.assertTrue(all(e[2].get("quota_stale") for e in account_events))
        # No account names or command output leaked into routing events.
        serialized = json.dumps(events)
        self.assertNotIn("agy2", serialized)
        self.assertNotIn("no such command", serialized)

    def test_pool_retries_once_on_transient_failure_with_no_prior_reading(self):
        calls = {"agy2": 0}
        base = ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2})

        def flaky(argv, timeout_s):
            if "/usage" in argv and argv[0] == "agy2":
                calls["agy2"] += 1
                if calls["agy2"] == 1:
                    return 1, "temporary glitch"
            return base(argv, timeout_s)

        self.agy = flaky
        self.build()
        events = []
        _, hints = self.send(role="verifier", tier="auto", routing_events=events)
        self.assertEqual(hints["choice"]["profile"], "agy2")
        self.assertIn("quota_before", hints["choice"])
        route_event = next(e for e in events if e[0] == "model_route")
        self.assertNotIn("quota_stale", route_event[2])

    def _stale_and_fresh(self, stale_command, usage_by_command, request="r1"):
        """Read both accounts once, then make only `stale_command` fail so the send falls back to its old reading."""
        self.transport.preview(POOL, "verifier", "auto")
        run = ByCommand(usage_by_command)
        self.transport._quota._run = lambda argv, timeout_s: (
            (_ for _ in ()).throw(OSError("down")) if "/usage" in argv and argv[0] == stale_command
            else run(argv, timeout_s))
        return self.send(request=request, role="verifier", tier="auto")

    def test_a_fresh_reading_beats_an_old_one_even_when_the_old_one_has_more_room(self):
        self.agy = ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2})
        self.build()
        receipt, hints = self._stale_and_fresh("agy2", {"agy": USAGE_AGY})
        self.assertEqual(hints["choice"]["profile"], "agy")
        self.assertIn("quota_before", hints["choice"])

    def test_with_equal_room_the_fresh_reading_wins_whatever_the_name_order(self):
        self.agy = ByCommand({"agy": USAGE_AGY2, "agy2": USAGE_AGY2})
        self.build()
        _, hints = self._stale_and_fresh("agy", {"agy2": USAGE_AGY2})
        self.assertEqual(hints["choice"]["profile"], "agy2")
        self.build()
        _, hints = self._stale_and_fresh("agy2", {"agy": USAGE_AGY2}, request="r2")
        self.assertEqual(hints["choice"]["profile"], "agy")

    def test_an_explicit_tier_is_kept_and_a_missing_tier_means_auto(self):
        _, hints = self.send(request="a", role="verifier", tier="fast")
        self.assertEqual(hints["choice"]["tier"], "fast")
        _, hints = self.send(request="b", role="verifier", tier=None)
        self.assertEqual(hints["choice"]["tier"], "strong")

    def test_no_usable_account_is_a_clear_error_and_starts_nothing(self):
        self.registry.block("agy", "auth")
        self.registry.block("agy2", "auth")
        with self.assertRaises(TransportError) as raised:
            self.send(role="verifier", tier="auto")
        self.assertEqual(raised.exception.code, "no_model_available")
        self.assertEqual(self.orca.start_calls(), [])

    def test_the_agent_check_sees_the_pool_as_an_antigravity_agent_that_is_live_while_any_account_is(self):
        info = self.transport.describe(POOL)
        self.assertTrue(info.live)
        self.assertEqual(info.attributes["agent"], POOL)
        self.registry.block("agy", "auth")
        self.registry.block("agy2", "auth")
        self.assertFalse(self.transport.describe(POOL).live)
        self.assertFalse(self.transport.describe("pool:nothing").live)


class PoolParallelReadTest(PoolBase):
    def test_accounts_are_read_at_the_same_time(self):
        together = threading.Barrier(2, timeout=5)  # breaks if the second read waits for the first to finish
        answer = self.agy

        def run(argv, timeout_s):
            if "/usage" in argv:
                together.wait()
            return answer(argv, timeout_s)

        self.agy = run
        self.build()
        _, hints = self.send(role="verifier", tier="auto")
        self.assertEqual(hints["choice"]["profile"], "agy2")

    def test_routing_events_follow_the_account_order_whichever_read_ends_first(self):
        second_done = threading.Event()
        answer = self.agy

        def run(argv, timeout_s):
            if "/usage" in argv and argv[0] == "agy":
                second_done.wait(5)
                raise OSError("no such command")
            result = answer(argv, timeout_s)
            if "/usage" in argv:
                second_done.set()
            return result

        self.agy = run
        self.build()
        events = []
        self.send(role="verifier", tier="auto", routing_events=events)
        self.assertEqual([e[1] for e in events if e[0] == "model_route_account"], ["quota_unreadable", "eligible"])


class PoolReplayTest(PoolBase):
    def test_a_replay_reports_the_same_receipt_without_choosing_again(self):
        first, _ = self.send(role="verifier", tier="auto")
        self.registry.block("agy2", "auth")  # would now route to agy
        reads = len([c for c in self.agy.calls if "/usage" in c])
        replay, _ = self.send(role="verifier", tier="auto")
        self.assertEqual(first, replay)
        self.assertEqual(len(self.orca.start_calls()), 1)
        self.assertEqual(len([c for c in self.agy.calls if "/usage" in c]), reads)

    def test_reconcile_reports_the_same_receipt(self):
        first, _ = self.send(role="verifier", tier="auto")
        got = self.transport.reconcile(POOL, "r1")
        self.assertEqual(got.receipt, first)

    def test_a_stop_pauses_the_model_of_the_account_that_ran_not_the_pool(self):
        receipt, _ = self.send(role="verifier", tier="auto")
        dispatch = receipt.ref["dispatch_id"]
        self.orca.set_tail(dispatch, ["Third-party quota reached. Resets in 10m"])
        found = self.transport.diagnose_stop(POOL, receipt.ref)
        self.assertEqual(found["cause"], "quota")
        self.assertIn("claude-opus-5-5-high", self.registry.get("agy2").blocks)
        self.assertEqual(self.registry.get("agy").blocks, {})


class PoolRegistryTest(TempDirTestCase):
    def test_pool_names_are_plain_words_and_members_are_listed_in_order(self):
        registry = AgentRegistry(self.tmp / "agents.json")
        for name in ("b", "a"):
            registry.add(AgentProfile(name=name, agent_cli="codex", model="m", pool="p"))
        registry.add(AgentProfile(name="c", agent_cli="codex", model="m"))
        self.assertEqual([p.name for p in registry.pool_members("p")], ["a", "b"])
        for bad in ("pool:x", "A B", ""):
            with self.assertRaises(InvalidInput):
                registry.add(AgentProfile(name="d", agent_cli="codex", model="m", pool=bad), replace=True)

    @staticmethod
    def antigravity(name, command=None, pool="p"):
        launch = {"launch": "terminal", "terminal_title": name, "launch_command": command} if command else {"model": "m"}
        return AgentProfile(name=name, agent_cli="antigravity", pool=pool, **launch)

    def test_two_members_of_a_pool_cannot_read_the_same_account(self):
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(self.antigravity("agy"))
        with self.assertRaisesRegex(InvalidInput, "same account as 'agy'.*--launch-command"):
            registry.add(self.antigravity("agy2"))  # no launcher of its own: it would run on agy's login
        self.assertEqual([p.name for p in registry.list()], ["agy"])
        registry.add(self.antigravity("agy2", "agy2"))
        registry.add(self.antigravity("agy2", "agy2"), replace=True)  # replacing a member is not a clash with itself
        registry.add(self.antigravity("other", pool="q"))  # another pool may use the same account

    def test_subprocess_pool_members_cannot_share_default_account_and_hint_names_quota_command(self):
        from agent_handoff.agents import ANTIGRAVITY_PRESET
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(
            name="agy-h", agent_cli="antigravity", host="subprocess", pool="headless", **ANTIGRAVITY_PRESET,
        ))
        with self.assertRaisesRegex(InvalidInput, "same account as 'agy-h'.*--quota-command"):
            registry.add(AgentProfile(
                name="agy2-h", agent_cli="antigravity", host="subprocess", pool="headless", **ANTIGRAVITY_PRESET,
            ))
        registry.add(AgentProfile(
            name="agy2-h", agent_cli="antigravity", host="subprocess", quota_command="agy2",
            pool="headless", **ANTIGRAVITY_PRESET,
        ))
        registry.add(AgentProfile(
            name="agy3-h", agent_cli="antigravity", host="subprocess", quota_command="agy3",
            pool="headless", **ANTIGRAVITY_PRESET,
        ))
        self.assertEqual([p.name for p in registry.pool_members("headless")], ["agy-h", "agy2-h", "agy3-h"])

    def test_a_file_that_already_has_the_clash_still_loads_and_doctor_names_it(self):
        path = self.tmp / "agents.json"
        path.write_text(json.dumps({"agents": [self.antigravity(n).to_json() for n in ("agy", "agy2")]}), encoding="utf-8")
        registry = AgentRegistry(path)
        self.assertEqual(len(registry.pool_members("p")), 2)
        registry.add(AgentProfile(name="codex", agent_cli="codex", model="m"))  # unrelated changes still work
        found = check_agents(self.tmp)
        self.assertEqual(found["status"], "warn")
        self.assertIn("same account in pool p: agy, agy2", found["detail"])


class PoolOnTheCardTest(ServiceCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        self.registry = AgentRegistry(self.tmp / "agents.json")
        for name, kw in (("agy", {}), ("agy2", {"launch": "terminal", "terminal_title": "agy2", "launch_command": "agy2"})):
            self.registry.add(AgentProfile(
                name=name, agent_cli="antigravity", pool="antigravity", model_tiers=TIERS, role_tiers=ROLE_TIERS,
                **({"model": "gemini-3.8-flash-high"} if not kw else kw)))
        self.orca = FakeOrchestration()
        self.orca.rewrite_titles_to = "agy2"
        reader = self.reader = QuotaReader(ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2}))
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), self.registry,
                                        namespace="ns", quota=reader,
                                        clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}, worker_id="svc"),
            targets_provider=lambda: {"available": True, "note": "",
                                      "targets": profile_targets(self.registry, quota=reader)},
            agent_registry=self.registry, quota_reader=reader,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token
        self.task = self.seed.create_task(self.repo_a, "BOOK-1")["task_id"]
        self.step = self.seed.add_step(self.task, "check it", "verifier")["step_id"]

    def dispatch(self, session_ref, **extra):
        body = {"text": "go", "step_id": self.step, "event_id": f"e-{session_ref}-{extra}",
                "target": {"adapter": "orca-orchestration", "session_ref": session_ref, "isolation": "none", **extra}}
        self.result("POST", f"/api/tasks/{self.task}/dispatch", body)
        self.result("POST", "/api/dispatch/run", {})
        return self.result("GET", f"/api/tasks/{self.task}")["steps"][0]["intent"]["attempts"][-1]

    def test_the_target_list_offers_the_pool_with_every_accounts_quota(self):
        self.reader.read("agy")  # the list shows what is remembered; the first look only starts the reading
        self.reader.read("agy2")
        targets = {t["session_ref"]: t for t in self.result("GET", "/api/targets")["targets"]}
        pool = targets[POOL]
        self.assertTrue(pool["usable"] and pool["tiers"])
        self.assertEqual(pool["kind"], "profile")
        names = [g["name"] for g in pool["quota"]]
        self.assertIn("agy · Gemini Models", names)
        self.assertIn("agy2 · Claude and GPT models", names)
        self.assertEqual(pool["members"], ["agy", "agy2"])  # the card filters pause actions by these names

    def test_choosing_the_pool_runs_on_the_best_account_and_the_card_says_which(self):
        attempt = self.dispatch(POOL, tier="auto")
        self.assertEqual(attempt["target"]["session_ref"].split("@")[0], POOL)
        self.assertEqual(attempt["model_choice"]["profile"], "agy2")
        self.assertIn("agy2", attempt["model_choice"]["reason"])

    def test_the_pool_defaults_to_auto_and_an_empty_pool_is_refused(self):
        self.assertEqual(self.dispatch(POOL)["target"]["tier"], "auto")
        body = {"text": "go", "step_id": self.step, "event_id": "empty",
                "target": {"adapter": "orca-orchestration", "session_ref": "pool:nothing", "isolation": "none"}}
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/dispatch", body, status=400), "invalid_input")


    def refusal(self, session_ref, tier="strong", event_id="refused"):
        body = {"text": "go", "step_id": self.step, "event_id": event_id,
                "target": {"adapter": "orca-orchestration", "session_ref": session_ref, "isolation": "none", "tier": tier}}
        status, _, data = self.request("POST", f"/api/tasks/{self.task}/dispatch", body)
        return status, json.loads(data).get("error", {})

    def list_only(self, *commands):
        for command in commands:
            self.reader._catalogs[command] = ModelCatalog({"some-other-model": "Other"})

    def test_an_account_known_to_lack_the_tier_is_refused_when_sending_and_nothing_is_saved(self):
        self.list_only("agy")
        status, error = self.refusal("agy")
        self.assertEqual((status, error["code"]), (400, "no_model_available"))
        self.assertIn("model_tiers", error["message"])
        self.assertEqual((self.counts()["attempts"], self.counts()["decisions"]), (0, 0))

    def test_a_pool_is_refused_only_when_every_account_lacks_the_tier(self):
        self.list_only("agy")
        self.reader.catalog("agy2")
        self.assertEqual(self.refusal(POOL, event_id="one")[0], 200)
        self.list_only("agy2")
        self.assertEqual(self.refusal(POOL, event_id="both")[1]["code"], "no_model_available")

    def locked(self, model, session_ref=POOL, event_id="locked"):
        body = {"text": "go", "step_id": self.step, "event_id": event_id,
                "target": {"adapter": "orca-orchestration", "session_ref": session_ref, "isolation": "none", "model": model}}
        status, _, data = self.request("POST", f"/api/tasks/{self.task}/dispatch", body)
        return status, json.loads(data)

    def test_a_model_lock_is_kept_with_the_send_so_a_resend_repeats_it(self):
        status, data = self.locked("gemini")
        self.assertEqual(status, 200)
        attempt = self.service.board.get_attempt(data["result"]["attempt_ids"][0])
        self.assertEqual((attempt["target"]["model"], attempt["target"]["tier"]), ("gemini", "auto"))

    def test_a_malformed_model_lock_is_refused(self):
        self.assertEqual(self.locked("gemini; rm")[1]["error"]["code"], "invalid_input")

    def test_a_model_no_account_offers_is_refused_when_sending(self):
        for command in ("agy", "agy2"):
            self.reader.catalog(command)
        status, data = self.locked("claude-opus-9")
        self.assertEqual((status, data["error"]["code"]), (400, "no_model_available"))
        self.assertIn("claude-opus-9", data["error"]["message"])

    def test_an_unknown_catalog_does_not_block_sending(self):
        self.assertEqual(self.refusal("agy")[0], 200)

    def test_a_repeated_click_gets_its_first_answer_after_the_catalog_changed(self):
        self.assertEqual(self.refusal("agy", event_id="same")[0], 200)
        self.list_only("agy")
        self.assertEqual(self.refusal("agy", event_id="same")[0], 200)


class SharedQuotaReaderTest(TempDirTestCase):
    def test_make_dispatcher_shares_quota_reader_across_dispatches(self):
        from agent_handoff import cli as handoff_cli

        registry = AgentRegistry(self.home / "agents.json")
        registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-3.8-flash-high",
                                  pool="antigravity", model_tiers=TIERS, role_tiers=ROLE_TIERS))
        registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal", terminal_title="agy2",
                                  launch_command="agy2", pool="antigravity", model_tiers=TIERS, role_tiers=ROLE_TIERS))
        agy = ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2})
        shared = QuotaReader(agy, clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))

        board = Board(self.home)
        self.addCleanup(board.close)
        dispatcher_1 = handoff_cli._make_dispatcher(board, str(self.home), lock=False, quota=shared)
        dispatcher_2 = handoff_cli._make_dispatcher(board, str(self.home), lock=False, quota=shared)
        transport_1 = dispatcher_1.transports["orca-orchestration"]
        transport_2 = dispatcher_2.transports["orca-orchestration"]

        self.assertIs(transport_1._quota, shared)
        self.assertIs(transport_2._quota, shared)
        transport_1._resolve_pool(POOL, {"role": "verifier", "tier": "auto"})
        transport_2._resolve_pool(POOL, {"role": "verifier", "tier": "auto"})
        self.assertEqual(sorted(c[0] for c in agy.calls if "/usage" in c), ["agy", "agy2"])
