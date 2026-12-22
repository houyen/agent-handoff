"""F24: attempts already running on the same quota group count before another one starts there."""

import json
from datetime import datetime, timezone

from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, make_git_repo
from test_agent_quota import MODELS, USAGE
from test_orca_worker_transport import FakeClock

from agent_handoff.agent_quota import QuotaReader
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.model_router import DEFAULT_SPEND, estimate_spend
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.usage_report import usage_report

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
GEMINI = "Gemini Models"
CLAUDE = "Claude and GPT models"
# Only Gemini models: every send lands in the Gemini group, whose 5-hour window is set per test.
GEMINI_TIERS = {"balanced": [["gemini-4-neon-high"]]}


def usage(gemini_five_hour: float) -> str:
    return USAGE.replace("0.9899", str(gemini_five_hour))


class ByCommand:
    """A fake `agy` answering per account command; readings can change between calls."""

    def __init__(self, usage_by_command):
        self.usage_by_command = usage_by_command

    def __call__(self, argv, timeout_s):
        if "/usage" in argv:
            return 0, self.usage_by_command[argv[0]]
        return 0, MODELS


class InFlightBase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-4-neon-high",
                                       pool="antigravity", model_tiers=GEMINI_TIERS))
        self.registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal", terminal_title="agy2",
                                       launch_command="agy2", pool="antigravity", model_tiers=GEMINI_TIERS))
        self.orca = FakeOrchestration()
        self.orca.rewrite_titles_to = "agy2"
        self.agy = ByCommand({"agy": usage(0.30), "agy2": usage(0.30)})
        clock = FakeClock()
        self.transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=self.orca), self.registry, namespace="ns",
            sleep=clock.sleep, monotonic=clock.monotonic,
            quota=QuotaReader(self.agy, clock=lambda: NOW), clock=lambda: NOW)

    def send(self, ref="agy", request="r1", **hints):
        hints = {"role": "implementer", "tier": "auto", **hints}
        return self.transport.send(ref, "do it", request, hints=hints), hints


class TransportInFlightTest(InFlightBase):
    def test_an_in_flight_attempt_on_the_same_account_and_group_makes_the_send_wait(self):
        events = []
        with self.assertRaises(TransportError) as raised:
            self.send(in_flight=[{"account": "agy", "group": GEMINI, "attempt_id": "AT-1"}],
                      spend_estimates={GEMINI: {"weekly": 0.03, "five_hour": 0.10}}, routing_events=events)
        self.assertEqual(raised.exception.code, "quota_busy")
        self.assertEqual(self.orca.start_calls(), [])
        account = next(e for e in events if e[0] == "model_route_account")
        self.assertEqual(account[1], "quota_busy")
        self.assertEqual(account[2]["in_flight"], 1)
        route = next(e for e in events if e[0] == "model_route")
        self.assertEqual(route[1], "quota_busy")

    def test_the_routing_note_says_when_in_flight_attempts_were_counted(self):
        self.agy.usage_by_command["agy"] = usage(0.60)
        events = []
        _, hints = self.send(in_flight=[{"account": "agy", "group": GEMINI, "attempt_id": "AT-1"},
                                        {"account": "agy", "group": GEMINI, "attempt_id": "AT-2"}],
                             spend_estimates={GEMINI: {"weekly": 0.03, "five_hour": 0.10}}, routing_events=events)
        self.assertIn("2 running here, 40% left after them", hints["choice"]["reason"])
        # The reading before stays the raw reading, so the spend measured afterwards is the attempt's own.
        self.assertAlmostEqual(hints["choice"]["quota_before"]["five_hour"], 0.60)
        account = next(e for e in events if e[0] == "model_route_account")
        self.assertEqual((account[1], account[2]["in_flight"]), ("eligible", 2))

    def test_in_flight_attempts_on_another_group_or_account_do_not_count(self):
        receipt, hints = self.send(in_flight=[{"account": "agy", "group": CLAUDE, "attempt_id": "AT-1"},
                                              {"account": "agy2", "group": GEMINI, "attempt_id": "AT-2"}],
                                   spend_estimates={GEMINI: {"weekly": 0.03, "five_hour": 0.10}})
        self.assertEqual(hints["choice"]["model"], "gemini-4-neon-high")
        self.assertNotIn("running here", hints["choice"]["reason"])
        self.assertEqual(len(self.orca.start_calls()), 1)

    def test_missing_estimates_fall_back_to_the_defaults(self):
        with self.assertRaises(TransportError) as raised:
            self.send(in_flight=[{"account": "agy", "group": GEMINI, "attempt_id": "AT-1"}])
        self.assertEqual(raised.exception.code, "quota_busy")

    def test_a_raw_reading_below_the_reserve_still_means_no_model_available(self):
        self.agy.usage_by_command["agy"] = usage(0.20)
        with self.assertRaises(TransportError) as raised:
            self.send(in_flight=[{"account": "agy", "group": GEMINI, "attempt_id": "AT-1"}])
        self.assertEqual(raised.exception.code, "no_model_available")
        self.assertEqual(self.orca.start_calls(), [])

    def test_a_pool_spreads_a_burst_by_effective_headroom(self):
        self.agy.usage_by_command.update(agy=usage(0.60), agy2=usage(0.55))
        estimates = {GEMINI: {"weekly": 0.03, "five_hour": 0.10}}
        in_flight = []
        chosen = []
        for n in range(3):
            _, hints = self.send(ref="pool:antigravity", request=f"r{n}", in_flight=list(in_flight),
                                 spend_estimates=estimates)
            account = hints["choice"]["profile"]
            chosen.append(account)
            in_flight.append({"account": account, "group": GEMINI, "attempt_id": f"AT-{n}"})
        # 60/55 -> agy; 50/55 -> agy2; 50/45 -> agy.
        self.assertEqual(chosen, ["agy", "agy2", "agy"])

    def test_a_pool_whose_accounts_are_all_busy_waits(self):
        in_flight = [{"account": "agy", "group": GEMINI, "attempt_id": "AT-1"},
                     {"account": "agy2", "group": GEMINI, "attempt_id": "AT-2"}]
        with self.assertRaises(TransportError) as raised:
            self.send(ref="pool:antigravity", in_flight=in_flight)
        self.assertEqual(raised.exception.code, "quota_busy")
        self.assertEqual(self.orca.start_calls(), [])

    def test_a_profile_without_tiers_ignores_in_flight_attempts(self):
        self.registry.add(AgentProfile(name="plain", agent_cli="antigravity", model="gemini-4-neon-high"))
        self.agy.usage_by_command["agy"] = usage(0.01)
        receipt, _ = self.send(ref="plain", in_flight=[{"account": "agy", "group": GEMINI, "attempt_id": "AT-1"}])
        self.assertEqual(len(self.orca.start_calls()), 1)

    def test_a_profile_without_a_quota_command_ignores_in_flight_attempts(self):
        self.registry.add(AgentProfile(name="cl", agent_cli="claude", model="sonnet",
                                       model_tiers={"balanced": [["sonnet"]]}))
        _, hints = self.send(ref="cl", in_flight=[{"account": None, "group": GEMINI, "attempt_id": "AT-1"}])
        self.assertEqual(hints["choice"]["model"], "sonnet")
        self.assertEqual(len(self.orca.start_calls()), 1)


class EstimateSpendTest(TempDirTestCase):
    def test_median_of_the_last_fifty_samples_per_window(self):
        # Oldest first: 10 samples spending 0.5, then 50 spending 0.02 (5h) / 0.01 (weekly).
        samples = [(GEMINI, {"weekly": 1.0, "five_hour": 1.0}, {"weekly": 0.5, "five_hour": 0.5})] * 10
        samples += [(GEMINI, {"weekly": 0.9, "five_hour": 0.9}, {"weekly": 0.89, "five_hour": 0.88})] * 50
        got = estimate_spend(samples)[GEMINI]
        self.assertAlmostEqual(got["weekly"], 0.01)
        self.assertAlmostEqual(got["five_hour"], 0.02)

    def test_negative_and_outlier_spends_are_dropped(self):
        samples = [(GEMINI, {"weekly": 0.5, "five_hour": 0.5}, {"weekly": 0.45, "five_hour": 0.3})] * 5
        samples += [(GEMINI, {"weekly": 0.2, "five_hour": 0.2}, {"weekly": 0.9, "five_hour": 0.9})] * 3  # reset
        samples += [(GEMINI, {"weekly": 1.0, "five_hour": 1.0}, {"weekly": 0.048, "five_hour": 0.05})] * 3  # AT-331
        got = estimate_spend(samples)[GEMINI]
        self.assertAlmostEqual(got["weekly"], 0.05)
        self.assertAlmostEqual(got["five_hour"], 0.2)

    def test_fewer_than_five_samples_use_the_defaults(self):
        samples = [(GEMINI, {"weekly": 0.5, "five_hour": 0.5}, {"weekly": 0.1, "five_hour": 0.1})] * 4
        samples += [(CLAUDE, {"weekly": 0.5, "five_hour": 0.5}, {"weekly": 0.4, "five_hour": None})] * 6
        got = estimate_spend(samples)
        self.assertEqual(got[GEMINI], DEFAULT_SPEND)
        self.assertAlmostEqual(got[CLAUDE]["weekly"], 0.1)
        self.assertEqual(got[CLAUDE]["five_hour"], DEFAULT_SPEND["five_hour"])
        self.assertEqual(DEFAULT_SPEND, {"weekly": 0.03, "five_hour": 0.10})


class DispatchInFlightTest(InFlightBase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.tmp / "board", agent_registry=self.registry)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "inflight-repo")
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport})

    def queue(self, n: int, ref: str = "agy") -> list[str]:
        attempts = []
        for index in range(n):
            task = self.board.create_task(self.repo, f"Send {index}")["task_id"]
            step = self.board.add_step(task, "Implement", "implementer")["step_id"]
            self.board.submit_intent(task, step, {"adapter": "orca-orchestration", "session_ref": ref, "tier": "auto"})
            attempts.append(self.board.store.conn.execute(
                "SELECT a.attempt_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
                " WHERE i.task_id = ?", (task,)).fetchone()["attempt_id"])
        return attempts

    def state(self, attempt_id):
        return self.board.get_attempt(attempt_id)

    def test_a_burst_on_one_account_waits_and_goes_out_after_the_first_ends(self):
        first, second, third = self.queue(3)
        self.dispatcher.run_until_idle()
        self.assertEqual(self.state(first)["state"], "accepted")
        for waiting in (second, third):
            view = self.state(waiting)
            self.assertEqual(view["state"], "queued")
            self.assertEqual(json.loads(self.board.store.conn.execute(
                "SELECT value FROM settings WHERE key = ?", (f"held:{waiting}",)).fetchone()["value"])["reason"],
                "quota_busy")
            requeued = [e for e in view["events"] if e["to"] == "queued" and e["from"] == "claimed"]
            self.assertEqual(requeued[-1]["evidence"]["code"], "quota_busy")
            self.assertEqual(requeued[-1]["evidence"]["delivered"], "no")
        self.assertEqual(len(self.orca.start_calls()), 1)  # nothing was sent for the waiting ones

        # Another pass while the first still runs sends nothing.
        self.assertEqual(self.dispatcher.run_until_idle(), 0)
        self.assertEqual(len(self.orca.start_calls()), 1)

        self.board.complete_attempt(first, "succeeded", {"via": "test"})
        self.dispatcher.run_until_idle()
        self.assertEqual(self.state(second)["state"], "accepted")
        self.assertEqual(self.state(third)["state"], "queued")  # now the second one is in flight
        self.assertEqual(len(self.orca.start_calls()), 2)

        report = usage_report(self.board)["model_routing"]
        self.assertGreaterEqual(report["decisions"]["quota_busy"], 2)
        self.assertGreaterEqual(report["quota_busy_waits"], 2)

    def test_a_collect_pass_lets_a_waiting_attempt_try_again(self):
        first, second = self.queue(2)
        self.dispatcher.run_until_idle()
        self.assertEqual(self.state(second)["state"], "queued")
        self.assertEqual(self.dispatcher.run_until_idle(), 0)
        self.agy.usage_by_command["agy"] = usage(0.90)  # the window reset meanwhile
        self.transport._quota = QuotaReader(self.agy, clock=lambda: NOW)
        # A pass right after the wait began leaves it alone: retrying every 15 s would read quota and log each time.
        self.dispatcher.collect_completions()
        self.dispatcher.run_until_idle()
        self.assertEqual(self.state(second)["state"], "queued")
        with self.board.store.transaction() as conn:
            conn.execute("UPDATE settings SET updated_at = '2000-01-01T00:00:00+00:00' WHERE key = ?",
                         (f"quota_busy:{second}",))
        self.dispatcher.collect_completions()
        self.dispatcher.run_until_idle()
        self.assertEqual(self.state(second)["state"], "accepted")
        self.assertEqual(len(self.orca.start_calls()), 2)

    def test_a_raw_reading_below_the_reserve_still_fails_the_attempt(self):
        self.agy.usage_by_command["agy"] = usage(0.20)
        (attempt,) = self.queue(1)
        self.dispatcher.run_until_idle()
        view = self.state(attempt)
        self.assertEqual(view["state"], "failed")
        self.assertEqual(view["events"][-1]["evidence"]["code"], "no_model_available")

    def test_hints_carry_in_flight_attempts_and_spend_estimates(self):
        first, second = self.queue(2)
        seen = []
        send = self.transport.send

        def spy(ref, text, request, hints=None):
            seen.append({key: hints.get(key) for key in ("in_flight", "spend_estimates")})
            return send(ref, text, request, hints=hints)

        self.transport.send = spy
        self.dispatcher.run_until_idle()
        self.assertEqual(seen[0]["in_flight"], [])
        self.assertEqual(seen[1]["in_flight"], [{"account": "agy", "group": GEMINI, "attempt_id": first}])
        self.assertIsInstance(seen[1]["spend_estimates"], dict)

    def test_board_spend_estimates_read_finished_attempts_and_their_marks(self):
        attempts = self.queue(5)
        for attempt in attempts:
            self.board.claim_next("w", None, NOW)
            choice = {"profile": "agy", "model": "gemini-4-neon-high", "tier": "balanced", "group": GEMINI,
                      "reason": "x", "downgraded": False, "quota_before": {"weekly": 0.8, "five_hour": 0.7}}
            self.board.transition_attempt(attempt, "accepted", {"model_choice": choice})
            self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
            self.board.set_quota_mark(attempt, {"group": GEMINI, "weekly": 0.78, "five_hour": 0.62})
        got = self.board.spend_estimates()[GEMINI]
        self.assertAlmostEqual(got["weekly"], 0.02)
        self.assertAlmostEqual(got["five_hour"], 0.08)
