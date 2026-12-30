from datetime import datetime, timezone

from orchestration_fake import FakeOrchestration
import json

from support import TempDirTestCase, make_git_repo
from test_agent_quota import MODELS, USAGE
from test_orca_worker_transport import FakeClock

from agent_handoff.agent_quota import QuotaReader
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.usage_report import usage_report
from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport

TIERS = {
    "strong": [["gemini-4-neon-high", "claude-opus-5-5-high"]],
    "balanced": [["gemini-4-argon-medium", "claude-sonnet-5-5-medium"]],
    "fast": [["gemini-3.8-flash-medium"]],
}
ROLE_TIERS = {"planner": "strong", "implementer": "balanced", "verifier": "strong", "recorder": "fast"}
# The reading in the fixtures knows only some ids; give the catalog the ones these tests route between.
MODELS_ALL = MODELS + "\n" + "\n".join([
    "gemini-4-argon-medium\tGemini 4 Argon (Medium)",
    "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)",
])
USAGE_ALL = USAGE.replace("Gemini 4 Hydrogen,", "Gemini 4 Hydrogen, Gemini 4 Argon,")


class FakeAgy:
    def __init__(self, usage=USAGE_ALL, models=MODELS_ALL, fail=False):
        self.usage, self.models, self.fail, self.calls = usage, models, fail, []

    def __call__(self, argv, timeout_s):
        self.calls.append(argv)
        if self.fail:
            raise OSError("agy is not installed")
        return 0, (self.usage if "/usage" in argv else self.models)


class RoutingBase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-3.8-flash-high",
                                       model_tiers=TIERS, role_tiers=ROLE_TIERS))
        self.registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal", terminal_title="agy2",
                                       launch_command="agy2", model_tiers=TIERS, role_tiers=ROLE_TIERS))
        self.orca = FakeOrchestration()
        self.agy = FakeAgy()
        self.build()

    def build(self, agy=None):
        clock = FakeClock()
        self.agy = agy or self.agy
        self.transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=self.orca), self.registry, namespace="ns",
            sleep=clock.sleep, monotonic=clock.monotonic,
            quota=QuotaReader(self.agy, clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)),
            clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
        )

    def started_model(self):
        argv = self.orca.start_calls()[-1]
        return argv[argv.index("--model") + 1] if "--model" in argv else None

    def send(self, ref="agy", request="r1", **hints):
        hints = dict(hints)
        receipt = self.transport.send(ref, "do it", request, hints=hints)
        return receipt, hints


class ModelRoutingTest(RoutingBase):
    def test_without_a_tier_the_profile_still_checks_quota(self):
        _, hints = self.send(role="verifier", tier=None)
        self.assertEqual(self.started_model(), "gemini-4-neon-high")
        self.assertEqual(hints["choice"]["tier"], "strong")

    def test_auto_follows_the_role_and_picks_the_group_with_more_room(self):
        receipt, hints = self.send(role="verifier", tier="auto")
        self.assertEqual(self.started_model(), "gemini-4-neon-high")  # Claude and GPT is at 48% a week
        self.assertEqual(hints["choice"]["tier"], "strong")
        self.assertIn("Gemini Models", hints["choice"]["reason"])
        self.assertEqual(receipt.ref["model"], "gemini-4-neon-high")

    def test_a_tier_the_user_picked_overrides_the_role(self):
        self.send(role="verifier", tier="fast")
        self.assertEqual(self.started_model(), "gemini-3.8-flash-medium")

    def test_a_send_locked_to_one_family_uses_it_although_the_other_group_has_more_room(self):
        _, hints = self.send(role="verifier", tier="auto", model="claude")
        self.assertTrue(self.started_model().startswith("claude-"))
        self.assertEqual(hints["choice"]["only"], "claude")

    def test_a_locked_send_with_no_quota_left_fails_instead_of_switching_family(self):
        self.build(FakeAgy(usage=USAGE_ALL.replace("0.971", "0.04")))
        with self.assertRaises(TransportError) as raised:
            self.send(role="verifier", tier="auto", model="gemini")
        self.assertEqual(raised.exception.code, "no_model_available")
        self.assertIn("only 'gemini'", str(raised.exception))
        self.assertEqual(self.orca.start_calls(), [])

    def test_a_missing_model_pauses_only_that_model_on_a_tiered_profile(self):
        self.transport.record_stop_cause("agy", {"profile": "agy", "model": "gemini-4-neon-high"},
                                         {"cause": "model", "excerpt": "x"})
        self.assertEqual(list(self.registry.active_blocks("agy")), ["gemini-4-neon-high"])

    def test_a_missing_model_on_a_fixed_profile_says_the_profile_needs_another_model(self):
        self.registry.add(AgentProfile(name="ops", agent_cli="claude", model="claude-old"))
        self.transport.record_stop_cause("ops", {"profile": "ops", "model": "claude-old"}, {"cause": "model", "excerpt": "x"})
        with self.assertRaises(TransportError) as raised:
            self.send("ops")
        self.assertEqual(raised.exception.code, "agent_model_missing")
        self.assertIn("change the profile's model", str(raised.exception))

    def test_a_paused_model_is_routed_around(self):
        self.registry.block("agy", "quota", model="gemini-4-neon-high")
        self.send(role="verifier", tier="auto")
        self.assertEqual(self.started_model(), "claude-opus-5-5-high")

    def test_a_spent_group_is_left_alone_for_every_model_in_it(self):
        spent = USAGE_ALL.replace("0.971", "0.02")
        self.build(FakeAgy(usage=spent))
        self.send(role="implementer", tier="auto")
        self.assertEqual(self.started_model(), "claude-sonnet-5-5-medium")

    def test_when_the_reading_fails_a_worker_is_not_started(self):
        self.build(FakeAgy(fail=True))
        with self.assertRaises(TransportError) as raised:
            self.send(role="recorder", tier="auto")
        self.assertEqual(raised.exception.code, "quota_unreadable")
        self.assertEqual(self.orca.start_calls(), [])

    def test_fresh_quota_on_send_overrides_a_healthy_preview(self):
        preview = self.transport.preview("agy", "implementer", "auto")
        self.assertEqual(preview["choice"]["model"], "gemini-4-argon-medium")
        self.agy.usage = USAGE_ALL.replace("0.971", "0.02")
        self.send(role="implementer", tier="auto")
        self.assertEqual(self.started_model(), "claude-sonnet-5-5-medium")

    def test_a_quota_pause_applies_to_other_models_in_the_same_group(self):
        self.registry.block("agy", "quota", model="gemini-4-neon-high")
        self.send(role="implementer", tier="auto")
        self.assertEqual(self.started_model(), "claude-sonnet-5-5-medium")

    def test_a_replayed_request_neither_reroutes_nor_reads_quota_again(self):
        self.send(role="verifier", tier="auto")
        reads = len([c for c in self.agy.calls if "/usage" in c])
        self.registry.block("agy", "quota", model="gemini-4-neon-high")
        self.send(role="verifier", tier="auto")
        self.assertEqual(len(self.orca.start_calls()), 1)
        self.assertEqual(len([c for c in self.agy.calls if "/usage" in c]), reads)

    def test_nothing_left_in_the_tier_is_a_clear_error_and_starts_nothing(self):
        self.registry.block("agy", "quota", model="gemini-3.8-flash-medium")
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy", "do it", "r2", hints={"role": "recorder", "tier": "fast"})
        self.assertEqual(raised.exception.code, "no_model_available")
        self.assertEqual(self.orca.start_calls(), [])

    def lane_terminals(self):
        return len(self.orca.created_terminals())

    def test_a_terminal_profile_gets_one_terminal_per_model_started_with_that_model(self):
        receipt, _ = self.send("agy2", role="verifier", tier="auto")
        created = self.orca.created_terminals()
        self.assertEqual(len(created), 1)
        self.assertIn("agy2 --model gemini-4-neon-high", created[0])
        self.assertNotIn("--model", self.orca.start_calls()[-1])  # the host refuses a model for a reused terminal
        self.assertEqual(receipt.ref["model"], "gemini-4-neon-high")

    def test_a_lane_is_found_again_even_though_the_agent_renames_its_terminal(self):
        # The agy TUI retitles its terminal to "agy2", so the board remembers the handle it created instead.
        self.orca.rewrite_titles_to = "agy2"
        self.send("agy2", request="a", role="verifier", tier="auto")
        self.send("agy2", request="b", role="verifier", tier="auto")
        self.assertEqual(self.lane_terminals(), 1)

    def test_each_model_and_each_worktree_gets_its_own_lane(self):
        self.orca.rewrite_titles_to = "agy2"
        self.send("agy2", request="a", role="verifier", tier="auto")  # neon
        self.send("agy2", request="b", role="recorder", tier="auto")  # flash
        self.send("agy2@path:/elsewhere", request="c", role="verifier", tier="auto")
        self.assertEqual(self.lane_terminals(), 3)

    def test_the_lane_survives_a_restart_of_the_service(self):
        self.orca.rewrite_titles_to = "agy2"
        self.send("agy2", request="a", role="verifier", tier="auto")
        self.build()  # a new transport over the same registry directory
        self.send("agy2", request="b", role="verifier", tier="auto")
        self.assertEqual(self.lane_terminals(), 1)

    def test_a_lane_whose_terminal_was_closed_is_started_again(self):
        self.orca.rewrite_titles_to = "agy2"
        self.send("agy2", request="a", role="verifier", tier="auto")
        self.orca.terminals.clear()
        self.send("agy2", request="b", role="verifier", tier="auto")
        self.assertEqual(self.lane_terminals(), 2)

    def test_a_damaged_lane_file_is_ignored_not_fatal(self):
        (self.tmp / "lanes.json").write_text("{not json", encoding="utf-8")
        self.build()
        self.send("agy2", request="a", role="verifier", tier="auto")
        self.assertEqual(self.lane_terminals(), 1)

    def test_the_account_quota_is_read_with_the_profiles_own_command(self):
        self.send("agy2", role="verifier", tier="auto")
        self.assertEqual(self.agy.calls[0][0], "agy2")
        self.send("agy", request="r3", role="verifier", tier="auto")
        self.assertIn("agy", [c[0] for c in self.agy.calls])


from support import make_git_repo  # noqa: E402
from test_board_actions import ServiceCase  # noqa: E402

from agent_handoff.board import Board  # noqa: E402
from agent_handoff.dispatch import Dispatcher  # noqa: E402
from agent_handoff.service import AgentHandoffService, profile_targets  # noqa: E402


class ModelChoiceOnTheCardTest(ServiceCase):
    """The user picks Auto, Strongest, ... on the card; the card says which model ran and why."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-3.8-flash-high",
                                  model_tiers=TIERS, role_tiers=ROLE_TIERS))
        registry.add(AgentProfile(name="plain", agent_cli="codex", model="gpt-6-luna"))
        self.registry = registry
        self.orca = FakeOrchestration()
        self.agy = FakeAgy()
        # Same fixed clock as the transport: a real clock turns the fixture's past reset times into a full quota.
        reader = self.reader = QuotaReader(self.agy, clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), registry, namespace="ns",
                                        quota=reader, clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}, worker_id="svc"),
            targets_provider=lambda: {"available": True, "note": "", "targets": profile_targets(registry, quota=reader)},
            agent_registry=registry,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token
        self.task = self.seed.create_task(self.repo_a, "BOOK-1")["task_id"]
        self.step = self.seed.add_step(self.task, "check it", "verifier")["step_id"]

    def dispatch(self, session_ref="agy", **extra):
        body = {"text": "go", "step_id": self.step, "event_id": f"e-{session_ref}-{extra}",
                "target": {"adapter": "orca-orchestration", "session_ref": session_ref, "isolation": "none", **extra}}
        self.result("POST", f"/api/tasks/{self.task}/dispatch", body)
        self.result("POST", "/api/dispatch/run", {})
        return self.result("GET", f"/api/tasks/{self.task}")["steps"][0]["intent"]["attempts"][-1]

    def test_auto_runs_the_roles_tier_and_the_card_carries_the_reason(self):
        attempt = self.dispatch(tier="auto")
        self.assertEqual(attempt["target"]["tier"], "auto")
        self.assertEqual(attempt["model_choice"]["model"], "gemini-4-neon-high")  # verifier: strong tier
        self.assertIn("Gemini Models", attempt["model_choice"]["reason"])

    def test_a_profile_with_tiers_defaults_to_auto_when_the_card_sends_no_tier(self):
        self.assertEqual(self.dispatch()["target"]["tier"], "auto")

    def test_an_explicit_tier_is_kept(self):
        self.assertEqual(self.dispatch(tier="fast")["model_choice"]["model"], "gemini-3.8-flash-medium")

    def test_unknown_tiers_and_tiers_on_a_profile_without_any_are_refused(self):
        for session, tier in (("agy", "huge"), ("plain", "strong")):
            body = {"text": "go", "step_id": self.step, "event_id": f"bad-{tier}",
                    "target": {"adapter": "orca-orchestration", "session_ref": session, "isolation": "none", "tier": tier}}
            self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/dispatch", body, status=400), "invalid_input")

    def test_a_profile_without_tiers_has_no_model_choice(self):
        attempt = self.dispatch("plain")
        self.assertIsNone(attempt["model_choice"])
        self.assertNotIn("tier", attempt["target"])

    def test_the_target_list_shows_each_groups_room_and_whether_tiers_are_offered(self):
        self.reader.read("agy")  # the list shows what is remembered; the first look only starts the reading
        targets = {t["session_ref"]: t for t in self.result("GET", "/api/targets")["targets"]}
        self.assertTrue(targets["agy"]["tiers"])
        self.assertFalse(targets["plain"]["tiers"])
        groups = {g["name"]: g for g in targets["agy"]["quota"]}
        self.assertEqual(groups["Gemini Models"]["weekly"], 97)
        self.assertEqual(groups["Claude and GPT models"]["weekly"], 48)
        self.assertEqual(targets["plain"]["quota"], [])

    def test_an_unreadable_quota_is_an_empty_list_not_an_error(self):
        self.agy.fail = True
        self.reader.read("agy")
        targets = {t["session_ref"]: t for t in self.result("GET", "/api/targets")["targets"]}
        self.assertEqual(targets["agy"]["quota"], [])


class PreviewAndPresetTest(RoutingBase):
    def test_the_preview_says_what_would_run_and_the_quota_it_saw_and_starts_nothing(self):
        got = self.transport.preview("agy", role="verifier", tier=None)
        self.assertEqual(got["choice"]["model"], "gemini-4-neon-high")
        self.assertEqual({g["name"] for g in got["quota"]}, {"Gemini Models", "Claude and GPT models"})
        self.assertEqual(self.orca.start_calls(), [])
        self.assertEqual(self.orca.created_terminals(), [])

    def test_the_preview_of_a_profile_without_tiers_is_refused(self):
        self.registry.add(AgentProfile(name="plain", agent_cli="codex", model="gpt-6-luna"))
        with self.assertRaises(TransportError):
            self.transport.preview("plain", role="verifier", tier=None)

    def test_the_antigravity_preset_is_valid_and_covers_every_role(self):
        from agent_handoff.agents import ANTIGRAVITY_PRESET
        profile = AgentProfile(name="x", agent_cli="antigravity", model="gemini-3.8-flash-medium", **ANTIGRAVITY_PRESET)
        profile.validate()
        self.assertEqual(set(profile.role_tiers), {"planner", "researcher", "implementer", "verifier", "recorder"})
        self.assertEqual(set(profile.model_tiers), {"strong", "balanced", "fast"})


class IdleLaneTest(RoutingBase):
    """One terminal per model piles up; those nobody has used for a while are closed."""

    HOUR_MS = 3600 * 1000

    def lane(self, request="a", role="verifier"):
        self.orca.rewrite_titles_to = "agy2"
        self.send("agy2", request=request, role=role, tier="auto")
        return self.orca.terminals[-1]

    def test_a_lane_nobody_has_written_to_for_hours_is_closed_and_forgotten(self):
        terminal = self.lane()
        terminal["lastOutputAt"] = 1_000_000_000_000
        closed = self.transport.close_idle_lanes(max_idle_seconds=7200, now_ms=1_000_000_000_000 + 3 * self.HOUR_MS)
        self.assertEqual(closed, [terminal["handle"]])
        self.assertEqual(self.orca.closed, [terminal["handle"]])
        self.assertEqual(self.transport.close_idle_lanes(now_ms=1_000_000_000_000 + 9 * self.HOUR_MS), [])  # forgotten

    def test_a_lane_with_recent_output_is_left_alone(self):
        terminal = self.lane()
        terminal["lastOutputAt"] = 1_000_000_000_000
        self.assertEqual(self.transport.close_idle_lanes(max_idle_seconds=7200, now_ms=1_000_000_000_000 + self.HOUR_MS), [])
        self.assertEqual(self.orca.closed, [])

    def test_a_lane_whose_terminal_is_gone_is_forgotten_without_closing_anything(self):
        self.lane()
        self.orca.terminals.clear()
        self.assertEqual(self.transport.close_idle_lanes(now_ms=2_000_000_000_000), [])
        self.assertEqual(self.orca.closed, [])
        self.orca.rewrite_titles_to = "agy2"
        self.send("agy2", request="b", role="verifier", tier="auto")  # a new terminal is made, not a stale handle reused
        self.assertEqual(len(self.orca.created_terminals()), 2)

    def test_a_terminal_that_does_not_say_when_it_last_printed_is_not_touched(self):
        self.lane()
        self.assertEqual(self.transport.close_idle_lanes(now_ms=9_000_000_000_000), [])

    def test_with_no_lanes_the_host_is_not_asked_anything(self):
        calls = len(self.orca.calls)
        self.assertEqual(self.transport.close_idle_lanes(), [])
        self.assertEqual(len(self.orca.calls), calls)


class TrustTheWorkingCopyTest(RoutingBase):
    """A terminal agent asks whether to trust a folder it has not seen. Every attempt gets a new working copy, so the
    board trusts that one folder for that session instead of leaving a dialog for the user."""

    def command(self, ref):
        self.orca.rewrite_titles_to = "agy2"
        self.send(ref, role="verifier", tier="auto")
        return self.orca.created_terminals()[-1][self.orca.created_terminals()[-1].index("--command") + 1]

    def test_the_lane_is_started_with_the_working_copy_listed_as_trusted_for_that_session_only(self):
        import json
        import shlex
        parts = shlex.split(self.command("agy2@path:/work/checkouts/attempt-7"))
        self.assertIn("--settings", parts)
        settings = json.loads(parts[parts.index("--settings") + 1])
        self.assertEqual(settings, {"trustedWorkspaces": ["/work/checkouts/attempt-7"]})
        self.assertEqual(parts[:3], ["agy2", "--model", "gemini-4-neon-high"])

    def test_a_folder_name_with_spaces_or_quotes_cannot_break_out_of_the_command(self):
        import json
        import shlex
        nasty = "/work/it's a dir; echo gotcha"
        parts = shlex.split(self.command(f"agy2@path:{nasty}"))
        self.assertEqual(json.loads(parts[parts.index("--settings") + 1])["trustedWorkspaces"], [nasty])
        self.assertNotIn("gotcha", parts[:parts.index("--settings")])

    def test_a_selector_that_is_not_a_folder_adds_no_trust(self):
        self.assertNotIn("--settings", self.command("agy2"))  # "current": the user's own, already known folder


class RoutingUsageTest(RoutingBase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.tmp / "board")
        self.addCleanup(self.board.close)
        repo = make_git_repo(self.tmp, "routing-repo")
        self.task = self.board.create_task(repo, "Route an attempt")["task_id"]
        self.step = self.board.add_step(self.task, "Implement", "implementer")["step_id"]
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport})

    def dispatch(self):
        self.board.submit_intent(self.task, self.step, {
            "adapter": "orca-orchestration", "session_ref": "agy", "tier": "auto",
        })
        return self.dispatcher.run_once()

    def test_dispatch_records_verified_quota_and_rejections_with_attempt_context(self):
        self.agy.usage = USAGE_ALL.replace("0.971", "0.02")
        attempt = self.dispatch()
        rows = self.board.store.conn.execute(
            "SELECT * FROM usage_events WHERE event IN ('model_route', 'model_route_account') ORDER BY seq"
        ).fetchall()
        self.assertEqual([(r["event"], r["outcome"]) for r in rows],
                         [("model_route_account", "eligible"), ("model_route", "selected")])
        self.assertTrue(all(r["attempt_id"] == attempt["attempt_id"] and r["task_id"] == self.task for r in rows))
        detail = json.loads(rows[1]["detail_json"])
        self.assertEqual(detail["model"], "claude-sonnet-5-5-medium")
        self.assertEqual(detail["weekly_pct"], 48.28)
        self.assertNotIn("reason", detail)
        report = usage_report(self.board)["model_routing"]
        self.assertEqual(report["candidate_rejections"]["below_reserve_models"], 1)
        self.assertEqual(report["selected_models"][0]["remaining_quota"]["weekly_pct"]["min"], 48.28)
        self.board.complete_attempt(attempt["attempt_id"], "failed", {"cause": "quota"})
        report = usage_report(self.board)["model_routing"]
        self.assertEqual(report["attempts_hitting_quota"], 1)
        self.assertEqual(report["selected_models"][0]["attempts_hitting_quota"], 1)
        self.assertEqual(report["quota_limits_without_route"], 0)

    def test_unreadable_quota_is_counted_without_starting_a_worker(self):
        self.agy.fail = True
        self.dispatch()
        report = usage_report(self.board)["model_routing"]
        self.assertEqual(report["decisions"], {"quota_unreadable": 1})
        self.assertEqual(report["account_outcomes"], {"quota_unreadable": 1})
        self.assertEqual(self.orca.start_calls(), [])

    def test_stale_fallback_records_quota_stale_event_and_omits_quota_before_while_preserving_errors(self):
        from datetime import timedelta
        from agent_handoff.model_report import model_report
        from agent_handoff.service import quota_overview

        now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        clock = FakeClock()
        reader = QuotaReader(self.agy, clock=lambda: now)
        self.transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=self.orca), self.registry, namespace="ns",
            sleep=clock.sleep, monotonic=clock.monotonic, quota=reader, clock=lambda: now,
        )
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport})

        # Warm the reader with a good reading and catalog, then fail fresh reads 5 minutes later.
        self.assertIsNotNone(reader.read("agy"))
        self.assertTrue(reader.catalog("agy"))
        now += timedelta(minutes=5)
        self.agy.fail = True

        attempt = self.dispatch()
        self.assertEqual(attempt["state"], "accepted")
        self.assertNotIn("quota_before", attempt["model_choice"])
        self.assertIn("earlier reading", attempt["model_choice"]["reason"])

        rows = self.board.store.conn.execute(
            "SELECT * FROM usage_events WHERE event IN ('model_route', 'model_route_account') ORDER BY seq"
        ).fetchall()
        self.assertEqual([(r["event"], r["outcome"]) for r in rows],
                         [("model_route_account", "eligible"), ("model_route", "selected")])
        for row in rows:
            detail = json.loads(row["detail_json"])
            self.assertTrue(detail.get("quota_stale"))
            self.assertNotIn("weekly_pct", detail)
            self.assertNotIn("five_hour_pct", detail)

        # last_error and quota_overview still show that the latest read failed.
        self.assertEqual(reader.last_error("agy"), "command failed")
        overview = quota_overview(self.registry, reader, fresh=False, now=now)
        agy_view = next(a for a in overview["accounts"] if a["name"] == "agy")
        self.assertEqual(agy_view["error"], "command failed")
        self.assertEqual(agy_view["groups"], [])

        # quota_reading() still requires a true fresh reading, never an old one.
        with self.assertRaises(TransportError) as raised:
            self.transport.quota_reading(attempt["model_choice"])
        self.assertEqual(raised.exception.code, "quota_unreadable")

        # model_report copes when quota_before is absent.
        self.board.complete_attempt(attempt["attempt_id"], "succeeded", {"via": "test"})
        self.dispatcher.record_quota()
        summary = model_report(self.board)
        self.assertEqual(len(summary["models"]), 1)
        self.assertIsNone(summary["models"][0]["avg_weekly_spent_points"])
        self.assertEqual(summary["models"][0]["quota_readings"], 0)

    def test_stale_fallback_respects_reset_windows_reserves_and_paused_groups(self):
        from datetime import timedelta

        now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        clock = FakeClock()
        # Gemini 5h window is at 2% and resets at 13:46:28Z; Claude weekly is at 48.28%.
        spent_5h = USAGE_ALL.replace("0.9899", "0.02")
        self.agy = FakeAgy(usage=spent_5h)
        reader = QuotaReader(self.agy, clock=lambda: now)
        transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=self.orca), self.registry, namespace="ns",
            sleep=clock.sleep, monotonic=clock.monotonic, quota=reader, clock=lambda: now,
        )
        # Take reading at 13:42Z (before 5h reset at 13:46:28Z).
        now = datetime(2026, 11, 30, 13, 42, tzinfo=timezone.utc)
        self.assertIsNotNone(reader.read("agy"))
        self.assertIsNotNone(reader.catalog("agy"))

        # At 13:44Z (still before reset), fresh read fails: Gemini is below reserve, so Claude is chosen.
        now = datetime(2026, 11, 30, 13, 44, tzinfo=timezone.utc)
        self.agy.fail = True
        hints1 = {"role": "implementer", "tier": "auto"}
        transport.send("agy", "do it", "r-before-reset", hints=hints1)
        self.assertEqual(hints1["choice"]["model"], "claude-sonnet-5-5-medium")

        # At 13:47Z (5 minutes after reading, past the 13:46:28Z 5h reset), Gemini 5h counts as 100%, so Gemini wins.
        now = datetime(2026, 11, 30, 13, 47, tzinfo=timezone.utc)
        hints2 = {"role": "implementer", "tier": "auto"}
        transport.send("agy", "do it", "r-after-reset", hints=hints2)
        self.assertEqual(hints2["choice"]["model"], "gemini-4-argon-medium")

        # Pausing one Gemini model pauses the whole Gemini group even on stale fallback.
        self.registry.block("agy", "quota", model="gemini-4-neon-high", when=now)
        hints3 = {"role": "implementer", "tier": "auto"}
        transport.send("agy", "do it", "r-paused-group", hints=hints3)
        self.assertEqual(hints3["choice"]["model"], "claude-sonnet-5-5-medium")

    def test_send_retries_once_on_transient_failure_and_skips_retry_on_command_not_found(self):
        import subprocess

        calls = []
        outcomes = [subprocess.TimeoutExpired(["agy"], 20.0), (0, USAGE_ALL)]

        def flaky(argv, timeout_s):
            calls.append(argv)
            if "/usage" not in argv:
                return 0, MODELS_ALL
            item = outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        self.build(flaky)
        hints = {"role": "verifier", "tier": "auto", "routing_events": []}
        self.transport.send("agy", "do it", "r-retry", hints=hints)
        self.assertEqual(hints["choice"]["model"], "gemini-4-neon-high")
        self.assertIn("quota_before", hints["choice"])
        self.assertEqual(len([c for c in calls if "/usage" in c]), 2)

        def missing(argv, timeout_s):
            calls.append(argv)
            raise FileNotFoundError(2, "No such file", argv[0])

        calls.clear()
        self.build(missing)
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy", "do it", "r-missing", hints={"role": "verifier", "tier": "auto"})
        self.assertEqual(raised.exception.code, "quota_unreadable")
        self.assertEqual(len([c for c in calls if "/usage" in c]), 1)
