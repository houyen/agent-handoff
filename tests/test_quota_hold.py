import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_board_actions import ServiceCase

from agent_handoff import cli
from agent_handoff.agent_quota import QuotaGroup, QuotaSnapshot, Window
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import InvalidInput
from agent_handoff.transport import TargetInfo, TargetKind


class FakeQuotaReader:
    def __init__(self, lock):
        self.lock = lock
        self.calls = []
        self.snapshot = QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(.8, None))])
        self.error = None

    def read(self, command, *, fresh):
        self.calls.append((command, fresh, self.lock._is_owned()))
        if self.error:
            raise self.error
        return self.snapshot


class QuotaHoldTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.home / "agents.json")
        self.service._agent_registry = self.registry
        self.reader = FakeQuotaReader(self.service.lock)
        self.service._codex_quota_reader = self.reader
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.service._dispatcher_factory = lambda board: Dispatcher(
            board, {"orca-orchestration": self.fake, "fake": self.fake}, clock=lambda: self.now,
        )
        self.profile()

    def profile(self, name="codex-main", **options):
        self.registry.add(AgentProfile(name, "codex", model="gpt", **{"hold_for_quota": True, **options}),
                          replace=True)
        self.fake.add_target(name, TargetKind.CODEX_AGENT)

    def queue(self, *profiles):
        task, steps = self.make_card(steps=len(profiles))
        return [
            self.seed.submit_intent(task, step, {"adapter": "orca-orchestration", "session_ref": name})[
                "attempt_ids"
            ][0]
            for step, name in zip(steps, profiles)
        ]

    def held(self, attempt):
        return self.seed.get_attempt(attempt)["held"]

    def run_dispatch(self):
        return [row["attempt_id"] for row in self.service._run_dispatcher()]

    def test_flag_off_drains_the_queue_without_reading(self):
        self.profile(hold_for_quota=False)
        attempts = self.queue("codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), attempts)
        self.assertEqual(self.reader.calls, [])
        self.assertIsNone(self.held(attempts[0]))

    def test_three_steps_start_one_at_a_time_in_sequence_with_fresh_reads_outside_service_lock(self):
        attempts = self.queue("codex-main", "codex-main", "codex-main")
        for index, attempt in enumerate(attempts, start=1):
            self.assertEqual(self.run_dispatch(), [attempt])
            self.assertEqual(self.reader.calls, [("codex", True, False)] * index)
            self.assertIsNone(self.held(attempt))
            for queued in attempts[index:]:
                self.assertEqual(self.held(queued), {"reason": "busy", "until": None})
            self.seed.complete_attempt(attempt, "succeeded", {})
        self.assertEqual(self.run_dispatch(), [])

    def test_quota_low_at_the_floor_throttles_until_reset_and_does_not_block_other_profiles(self):
        self.profile(reserve_five_hour=.1)  # below the 20 % hold floor, so the floor decides
        self.profile("other", hold_for_quota=False)
        first, second = self.queue("codex-main", "other")
        reset = self.now + timedelta(minutes=2)
        self.reader.snapshot = QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(.2, reset))])
        self.assertEqual(self.run_dispatch(), [second])
        self.assertEqual(self.held(first), {"reason": "quota_low", "until": reset.isoformat()})
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(len(self.reader.calls), 1)
        self.now = reset
        self.reader.snapshot = QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(.21, None))])
        self.service.auto_dispatch = True
        self.service.collect_cycle()
        self.assertEqual(self.seed.get_attempt(first)["state"], "running")
        self.assertEqual(len(self.reader.calls), 2)
        self.assertIsNone(self.held(first))

    def test_each_group_must_pass_both_of_its_own_windows_and_throttle_is_at_most_five_minutes(self):
        self.profile(reserve_five_hour=.25, reserve_weekly=.3)
        attempt, = self.queue("codex-main")
        early = self.now + timedelta(minutes=20)
        late = self.now + timedelta(minutes=30)
        self.reader.snapshot = QuotaSnapshot([
            QuotaGroup("five-hour low", five_hour=Window(.25, late), weekly=Window(.8, early)),
            QuotaGroup("weekly low", five_hour=Window(.8, late), weekly=Window(.3, early)),
        ])
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(attempt), {"reason": "quota_low", "until": early.isoformat()})
        self.reader.snapshot.groups.append(QuotaGroup("room", weekly=Window(.31, early)))
        self.now += timedelta(minutes=4)
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(len(self.reader.calls), 1)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.run_dispatch(), [attempt])

    def test_two_slots_need_two_reads_and_unknown_delivery_occupies_a_slot(self):
        self.profile(max_active=2)
        first, second, third = self.queue("codex-main", "codex-main", "codex-main")
        self.fake.ambiguous_refs.add("codex-main")
        self.assertEqual(self.run_dispatch(), [first, second])
        self.assertEqual(self.seed.get_attempt(first)["state"], "unknown_sent")
        self.assertEqual(self.held(third), {"reason": "busy", "until": None})
        self.assertEqual(len(self.reader.calls), 2)
        self.seed.transition_attempt(first, "cancelled", {})
        self.assertEqual(self.run_dispatch(), [third])
        self.assertEqual(len(self.reader.calls), 3)

    def test_no_reading_and_read_failure_hold_unknown(self):
        first, = self.queue("codex-main")
        self.reader.snapshot = None
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(first), {"reason": "quota_unknown", "until": None})
        self.now += timedelta(minutes=5)
        self.reader.error = OSError("test error")
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(first), {"reason": "quota_unknown", "until": None})
        self.assertEqual(len(self.reader.calls), 2)

    def test_profile_pause_is_checked_before_reading(self):
        self.registry.block("codex-main", "quota", model="gpt")
        first, = self.queue("codex-main")
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(first), {"reason": "paused", "until": None})
        self.assertEqual(self.reader.calls, [])

    def test_last_failure_pauses_once_and_agent_unblock_resumes(self):
        first, second = self.queue("codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), [first])
        self.seed.complete_attempt(first, "failed", {})
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(second), {"reason": "previous_failed", "until": None})
        self.assertEqual(self.registry.get("codex-main").blocks["*"]["cause"], "failed")
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(len(self.reader.calls), 1)
        cli.run(["--home", str(self.home), "agent", "unblock", "--name", "codex-main"])
        self.assertEqual(self.run_dispatch(), [second])
        self.assertEqual(len(self.reader.calls), 2)

    def test_failed_profiles_pause_with_an_empty_queue_and_need_only_one_unblock(self):
        self.profile("other")
        first, second = self.queue("codex-main", "other")
        self.assertEqual(self.run_dispatch(), [first, second])
        self.seed.complete_attempt(first, "failed", {})
        self.seed.complete_attempt(second, "failed", {})
        reads = list(self.reader.calls)
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.reader.calls, reads)
        for name in ("codex-main", "other"):
            with self.subTest(name=name):
                self.assertEqual(self.registry.get(name).blocks.get("*", {}).get("cause"), "failed")
                cli.run(["--home", str(self.home), "agent", "unblock", "--name", name])
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.reader.calls, reads)
        self.assertEqual(self.registry.get("codex-main").blocks, {})
        self.assertEqual(self.registry.get("other").blocks, {})
        attempts = self.queue("codex-main", "other")
        self.assertEqual(self.run_dispatch(), attempts)

    def test_sign_in_pause_needs_one_unblock_and_a_new_failure_pauses_again(self):
        first, second, third = self.queue("codex-main", "codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), [first])
        self.registry.block("codex-main", "auth", when=self.now)
        self.seed.complete_attempt(first, "failed", {"cause": "auth"})
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(second), {"reason": "paused", "until": None})
        self.assertEqual(len(self.reader.calls), 1)
        cli.run(["--home", str(self.home), "agent", "unblock", "--name", "codex-main"])
        self.assertEqual(self.run_dispatch(), [second])
        self.seed.complete_attempt(second, "failed", {})
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(third), {"reason": "previous_failed", "until": None})
        cli.run(["--home", str(self.home), "agent", "unblock", "--name", "codex-main"])
        self.assertEqual(self.run_dispatch(), [third])

    def test_transport_quota_pause_ends_at_reset_and_reads_fresh_quota(self):
        first, second = self.queue("codex-main", "codex-main")
        ready = self.reader.snapshot
        self.assertEqual(self.run_dispatch(), [first])
        self.profile(max_active=2)
        self.reader.snapshot = None
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(second), {"reason": "quota_unknown", "until": None})
        reset = self.now + timedelta(minutes=2)
        self.registry.block("codex-main", "quota", model="gpt", until=reset, when=self.now)
        self.seed.complete_attempt(first, "failed", {"cause": "quota"})
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(second), {"reason": "paused", "until": None})
        self.assertEqual(len(self.reader.calls), 2)
        self.now = reset
        self.reader.snapshot = ready
        self.assertEqual(self.run_dispatch(), [second])
        self.assertEqual(self.reader.calls, [("codex", True, False)] * 3)

    def test_past_reset_waits_sixty_seconds_between_reads(self):
        attempt, = self.queue("codex-main")
        reset = self.now - timedelta(seconds=1)
        self.reader.snapshot = QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(.1, reset))])
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(attempt), {"reason": "quota_low", "until": reset.isoformat()})
        self.now += timedelta(seconds=59)
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(len(self.reader.calls), 1)
        self.now += timedelta(seconds=1)
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(len(self.reader.calls), 2)

    def test_board_card_holds_change_without_touching_task_metadata(self):
        first, second = self.queue("codex-main", "codex-main")

        def card():
            board = self.result("GET", "/api/board")
            return next(card for column in board["columns"].values() for card in column)

        initial = card()
        self.assertIsNone(initial["held"])
        self.reader.snapshot = None
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(card()["held"], {
            attempt: {"reason": "quota_unknown", "until": None} for attempt in (first, second)
        })
        self.registry.block("codex-main", "auth", when=self.now)
        self.assertEqual(self.run_dispatch(), [])
        paused = card()
        self.assertEqual(paused["held"], {
            attempt: {"reason": "paused", "until": None} for attempt in (first, second)
        })
        for key in ("revision", "updated_at"):
            self.assertEqual(paused[key], initial[key])

    def test_pool_member_cannot_hold_for_quota(self):
        with self.assertRaisesRegex(InvalidInput, "hold_for_quota.*pool"):
            AgentProfile("member", "codex", model="gpt", pool="shared",
                         model_tiers={"fast": [["gpt"]]}, hold_for_quota=True).validate()

    def test_held_attempt_can_be_withdrawn_and_step_can_be_resent_or_removed(self):
        attempt, = self.queue("codex-main")
        self.reader.snapshot = None
        self.assertEqual(self.run_dispatch(), [])
        self.assertIsNotNone(self.held(attempt))
        with self.assertRaises(InvalidInput):
            view = self.seed.get_attempt(attempt)
            self.seed.remove_step(view["task_id"], view["step_id"])

        def withdraw(attempt_id):
            self.assertEqual(self.result("POST", f"/api/attempts/{attempt_id}/abandon", {}),
                             {"attempt_id": attempt_id, "state": "cancelled"})

        withdraw(attempt)
        view = self.seed.get_attempt(attempt)
        self.assertEqual(view["events"][-1]["evidence"],
                         {"reason": "withdrawn", "via": "user", "delivered": "no"})
        self.assertIsNone(view["held"])
        resent = self.seed.resend(view["intent_key"])["attempt_id"]
        self.assertEqual(self.run_dispatch(), [])
        self.assertIsNotNone(self.held(resent))
        withdraw(resent)
        self.assertEqual(self.seed.remove_step(view["task_id"], view["step_id"])["mode"], "voided")
        self.assertEqual(self.registry.get("codex-main").blocks, {})
        self.assertEqual(self.fake.delivered, {})

    def test_expired_and_disabled_profiles_fail_through_the_existing_transport(self):
        from agent_handoff.orca_worker_transport import OrcaWorkerTransport

        self.profile(expires_on=date.today())
        self.profile("disabled", enabled=False)
        self.service._dispatcher_factory = lambda board: Dispatcher(
            board, {"orca-orchestration": OrcaWorkerTransport(None, self.registry)},
        )
        expired, disabled = self.queue("codex-main", "disabled")
        self.assertEqual(self.run_dispatch(), [expired, disabled])
        for attempt, code in ((expired, "agent_expired"), (disabled, "agent_disabled")):
            view = self.seed.get_attempt(attempt)
            self.assertEqual(view["state"], "failed")
            self.assertEqual(view["events"][-1]["evidence"]["code"], code)
            self.assertIsNone(view["held"])
        self.assertEqual(self.reader.calls, [])

    def test_cli_without_quota_reader_holds_and_does_not_call_orca(self):
        attempt, = self.queue("codex-main")
        result = cli.run(["--home", str(self.home), "dispatch", "run"])
        self.assertEqual(result, {"handled": []})
        self.assertEqual(self.held(attempt), {"reason": "quota_unknown", "until": None})

    def test_http_dispatch_background_holds_and_explicit_run_can_release(self):
        self.service.auto_dispatch = True
        finished = threading.Event()
        run = self.service._run_dispatcher

        def background():
            try:
                run()
            finally:
                finished.set()

        self.service._run_dispatcher = background
        task, (step,) = self.make_card()
        self.reader.snapshot = None
        sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "event_id": "quota-hold-test", "step_id": step, "text": "Run step",
            "target": {"adapter": "orca-orchestration", "session_ref": "codex-main", "isolation": "none"},
        })
        self.assertTrue(finished.wait(5))
        self.service._run_dispatcher = run
        attempt, = sent["attempt_ids"]
        view = self.result("GET", f"/api/attempts/{attempt}")
        self.assertEqual(view["state"], "queued")
        self.assertEqual(view["held"], {"reason": "quota_unknown", "until": None})
        ref = self.seed.get_attempt(attempt)["target"]["session_ref"]
        self.fake.targets[ref] = TargetInfo(ref, TargetKind.CODEX_AGENT, live=True, attributes={"agent": "codex-main"})
        self.now += timedelta(minutes=5)
        self.reader.snapshot = QuotaSnapshot([QuotaGroup("Codex", five_hour=Window(.8, None))])
        self.assertEqual(self.result("POST", "/api/dispatch/run", {})["handled"],
                         [{"attempt_id": attempt, "state": "running"}])
        self.assertIsNone(self.result("GET", f"/api/attempts/{attempt}")["held"])

    def test_claim_limit_is_atomic_across_connections(self):
        from agent_handoff.quota_hold import QuotaReading

        attempts = self.queue("codex-main", "codex-main")
        ready = threading.Barrier(2)

        def claim():
            board = Board(self.home)
            try:
                ready.wait(timeout=5)
                return board.claim_next("worker", QuotaReading(self.reader.snapshot, self.now), self.now)
            finally:
                board.close()

        with ThreadPoolExecutor(2) as workers:
            results = [workers.submit(claim) for _ in range(2)]
            claimed = [view["attempt_id"] for job in results if (view := job.result())]
        self.assertEqual(claimed, attempts[:1])
        self.assertEqual(self.held(attempts[1]), {"reason": "busy", "until": None})

    def test_agent_add_and_list_expose_flags_and_reject_invalid_profiles(self):
        args = ["--home", str(self.home), "agent"]
        profile = ["--name", "configured", "--model", "gpt", "--hold-for-quota", "--max-active", "2"]
        cli.run(args + ["add", "--orca-agent", "codex", *profile])
        listed = cli.run(args + ["list"])["agents"]
        configured = next(item for item in listed if item["name"] == "configured")
        self.assertTrue(configured["hold_for_quota"])
        self.assertEqual(configured["max_active"], 2)
        with self.assertRaises(InvalidInput):
            AgentProfile("other", "claude", model="claude", hold_for_quota=True).validate()
        for limit in (0, 11, True):
            with self.assertRaises(InvalidInput):
                AgentProfile("other", "codex", model="gpt", max_active=limit).validate()

    def test_accepting_a_failure_resumes_its_queue_without_clearing_another_profiles_pause(self):
        self.profile("other")
        first, second, other_first, other_second = self.queue("codex-main", "codex-main", "other", "other")
        self.assertEqual(self.run_dispatch(), [first, other_first])
        self.seed.complete_attempt(first, "failed", {})
        self.seed.complete_attempt(other_first, "failed", {})
        self.assertEqual(self.run_dispatch(), [])
        self.result("POST", f"/api/attempts/{first}/accept-result", {"event_id": "accept"})
        self.assertEqual(self.run_dispatch(), [second])
        self.assertEqual(self.held(other_second)["reason"], "previous_failed")

    def test_accepting_newer_failure_keeps_another_failure_on_the_same_profile_paused(self):
        self.profile(max_active=2)
        first, second, third = self.queue("codex-main", "codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), [first, second])
        self.seed.complete_attempt(first, "failed", {})
        self.seed.complete_attempt(second, "failed", {})
        self.result("POST", f"/api/attempts/{second}/accept-result", {"event_id": "accept-second"})
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(third)["reason"], "previous_failed")
        self.result("POST", f"/api/attempts/{first}/accept-result", {"event_id": "accept-first"})
        self.assertEqual(self.run_dispatch(), [third])

    def test_accept_clears_only_the_failure_that_owns_the_current_block(self):
        self.profile(max_active=2)
        first, second = self.queue("codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), [first, second])
        self.seed.complete_attempt(first, "failed", {})
        self.assertEqual(self.run_dispatch(), [])
        self.seed.complete_attempt(second, "failed", {})
        self.assertEqual(self.run_dispatch(), [])
        self.registry.block("codex-main", "quota", model="other-model")

        older = self.result("POST", f"/api/attempts/{first}/accept-result", {"event_id": "accept-first"})
        self.assertIsNone(older["profile_unblocked"])
        self.assertEqual(self.registry.get("codex-main").blocks["*"]["cause"], "failed")

        newer = self.result("POST", f"/api/attempts/{second}/accept-result", {"event_id": "accept-second"})
        self.assertEqual(newer["profile_unblocked"], "codex-main")
        self.assertEqual(set(self.registry.get("codex-main").blocks), {"other-model"})

    def test_undelivered_failure_does_not_pause_profile_or_hold_next_attempt(self):
        first, second = self.queue("codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), [first])
        self.seed.complete_attempt(
            first, "failed",
            {"code": "orca_unavailable", "reason": "Start the Orca app first.", "delivered": "no"},
        )
        self.assertEqual(self.seed.get_attempt(first)["state"], "failed")
        self.assertEqual(self.run_dispatch(), [second])
        self.assertIsNone(self.held(second))
        self.assertEqual(self.registry.get("codex-main").blocks, {})

    def test_delivered_or_missing_delivery_evidence_still_pauses_profile(self):
        variants = (
            ("missing-delivered", {"reason": "agent crashed"}),
            ("delivered-yes", {"delivered": "yes"}),
            ("delivered-unknown", {"delivered": "unknown"}),
        )
        for name, evidence in variants:
            with self.subTest(name=name):
                self.profile(name)
                first, second = self.queue(name, name)
                self.assertEqual(self.run_dispatch(), [first])
                self.seed.complete_attempt(first, "failed", evidence)
                self.assertEqual(self.run_dispatch(), [])
                self.assertEqual(self.held(second), {"reason": "previous_failed", "until": None})
                self.assertEqual(self.registry.get(name).blocks.get("*", {}).get("cause"), "failed")

    def test_unreadable_failure_evidence_pauses_the_profile_instead_of_crashing(self):
        first, second = self.queue("codex-main", "codex-main")
        self.assertEqual(self.run_dispatch(), [first])
        self.seed.complete_attempt(first, "failed", {"delivered": "no"})
        self.seed.store.conn.execute(
            "UPDATE attempt_events SET evidence_json = '{not json' WHERE attempt_id = ? AND to_state = 'failed'",
            (first,),
        )
        self.assertEqual(self.run_dispatch(), [])
        self.assertEqual(self.held(second), {"reason": "previous_failed", "until": None})

    def test_profile_without_hold_for_quota_is_unaffected_by_delivery_evidence(self):
        for suffix, evidence in (("no", {"delivered": "no"}), ("yes", {"delivered": "yes"}), ("none", {})):
            name = f"plain-{suffix}"
            with self.subTest(name=name):
                self.profile(name, hold_for_quota=False)
                first, = self.queue(name)
                self.assertEqual(self.run_dispatch(), [first])
                self.seed.complete_attempt(first, "failed", evidence)
                second, = self.queue(name)
                self.assertEqual(self.run_dispatch(), [second])
                self.assertIsNone(self.held(second))
                self.assertEqual(self.registry.get(name).blocks, {})
