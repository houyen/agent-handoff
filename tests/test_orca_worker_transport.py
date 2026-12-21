import unittest
from datetime import date

from support import SRC, TempDirTestCase  # noqa: F401

from orchestration_fake import FakeOrchestration
from transport_contract import Harness, SessionTransportContract

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.errors import InvalidInput, TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.transport import AmbiguousSend, Presence, Tri


class FakeClock:
    """Time that only moves when the transport sleeps, so waits cost nothing in tests."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def build(tmp, profiles=None, fake=None, namespace="", clock=None):
    registry = AgentRegistry(tmp / "agents.json")
    for profile in profiles or [
        AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna", effort="low"),
        AgentProfile(name="claude-main", agent_cli="claude", model="m1"),
        AgentProfile(name="zsh-main", agent_cli="zsh", model="m1"),
        AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal", terminal_title="agy2"),
    ]:
        registry.add(profile)
    fake = fake or FakeOrchestration()
    clock = clock or FakeClock()
    transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=fake), registry, namespace=namespace,
                                    sleep=clock.sleep, monotonic=clock.monotonic)
    return transport, fake, registry


class WorkerTransportContractTest(TempDirTestCase, SessionTransportContract):
    def make_harness(self) -> Harness:
        transport, fake, _ = build(self.tmp)
        keys = {"codex-main": "codex", "claude-main": "claude", "zsh-main": "zsh", "agy2": "term_none"}
        return Harness(
            transport=transport, agent_ref="codex-main", other_agent_ref="claude-main", shell_ref="zsh-main",
            closed_ref="agy2", delivery_count=lambda ref: fake.deliveries.get(keys[ref], 0),
            absence_provable=False,
        )


class WorkerTransportTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.transport, self.fake, self.registry = build(self.tmp)

    def test_the_profile_decides_agent_model_effort_and_the_worktree_selector(self):
        timings = {}
        self.transport.send("codex-main@path:/work/repo", "do it", "r1", hints={"timings_ms": timings})
        self.assertEqual(set(timings), {"model_routing", "worker_start_call"})
        self.assertTrue(all(isinstance(ms, int) and ms >= 0 for ms in timings.values()))
        argv = self.fake.start_calls()[0]
        self.assertEqual(argv[argv.index("--agent") + 1], "codex")
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6-luna")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertEqual(argv[argv.index("--worktree") + 1], "path:/work/repo")

    def test_two_boards_sharing_one_host_never_see_each_others_requests(self):
        # Request ids are only unique inside one board database; the host is shared by every board.
        dirs = []
        for name in ("a", "b"):
            directory = self.tmp / name
            directory.mkdir()
            dirs.append(directory)
        first, _, _ = build(dirs[0], fake=self.fake, namespace="board-a")
        second, _, _ = build(dirs[1], fake=self.fake, namespace="board-b")
        first.send("codex-main", "same text", "req-AT-1")
        second.send("codex-main", "same text", "req-AT-1")  # same id, same text: still a new worker
        second.send("codex-main", "other text", "req-AT-2")
        first.send("codex-main", "unrelated", "req-AT-2")  # same id, different text: no mismatch across boards
        self.assertEqual(len(self.fake.start_calls()), 4)
        self.assertEqual(first.reconcile("codex-main", "req-AT-1").presence, Presence.DELIVERED)
        self.assertEqual(self.transport.reconcile("codex-main", "req-AT-1").presence, Presence.UNKNOWN)

    def test_a_profile_without_effort_sends_no_effort_flag(self):
        self.transport.send("claude-main", "do it", "r1")
        self.assertNotIn("--effort", self.fake.start_calls()[0])

    def test_receipt_carries_the_host_references_and_only_acceptance(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        self.assertEqual(receipt.accepted, Tri.YES)
        self.assertEqual(receipt.started, Tri.UNKNOWN)
        self.assertEqual(set(receipt.ref), {"run_id", "task_id", "dispatch_id", "model", "profile"})
        self.assertEqual(receipt.ref["model"], "gpt-6-luna")  # the model that ran, read back from the host record

    def test_expired_disabled_and_unknown_agents_get_their_own_error_and_receive_nothing(self):
        self.registry.add(AgentProfile(name="old", agent_cli="codex", model="m", expires_on=date(2020, 1, 1)))
        self.registry.add(AgentProfile(name="off", agent_cli="codex", model="m", enabled=False))
        for name, code in (("old", "agent_expired"), ("off", "agent_disabled"), ("ghost", "unknown_agent")):
            with self.subTest(name=name):
                self.assertEqual(self.transport.describe(name).attributes["unavailable_code"], code)
                with self.assertRaises(TransportError) as raised:
                    self.transport.send(name, "x", f"r-{name}")
                self.assertEqual(raised.exception.code, code)
        self.assertEqual(self.fake.start_calls(), [])

    def test_a_prepared_terminal_is_reused_without_model_or_effort(self):
        self.fake.add_terminal("term_agy2", "agy2", "antigravity")
        info = self.transport.describe("agy2")
        self.assertTrue(info.live)
        self.transport.send("agy2", "do it", "r1")
        argv = self.fake.start_calls()[0]
        self.assertEqual(argv[argv.index("--terminal") + 1], "term_agy2")
        for flag in ("--agent", "--model", "--effort"):
            self.assertNotIn(flag, argv)

    def test_two_terminals_with_the_same_title_are_refused_as_ambiguous(self):
        self.fake.add_terminal("t1", "agy2", "antigravity")
        self.fake.add_terminal("t2", "agy2", "antigravity")
        self.assertFalse(self.transport.describe("agy2").live)

    def test_a_terminal_running_a_different_agent_is_not_the_target(self):
        self.fake.add_terminal("t1", "agy2", "codex")
        self.assertFalse(self.transport.describe("agy2").live)

    def test_a_start_whose_turn_was_not_observed_is_an_ambiguous_send_and_never_retried(self):
        self.fake.start_state = "outcome_unknown"
        with self.assertRaises(AmbiguousSend) as raised:
            self.transport.send("codex-main", "do it", "r1")
        self.assertEqual(raised.exception.request_id, "r1")
        self.assertEqual(len(self.fake.start_calls()), 1)

    def test_a_lost_start_reply_is_ambiguous_and_reconcile_finds_the_worker(self):
        self.fake.lose_start_reply = True
        with self.assertRaises(AmbiguousSend):
            self.transport.send("codex-main", "do it", "r1")
        self.fake.lose_start_reply = False
        found = self.transport.reconcile("codex-main", "r1")
        self.assertEqual(found.presence, Presence.DELIVERED)
        self.assertEqual(len(self.fake.start_calls()), 1)

    def test_reconcile_stays_unknown_while_the_host_state_is_unconfirmed(self):
        self.fake.start_state = "outcome_unknown"
        with self.assertRaises(AmbiguousSend):
            self.transport.send("codex-main", "do it", "r1")
        self.assertEqual(self.transport.reconcile("codex-main", "r1").presence, Presence.UNKNOWN)

    def test_a_host_refusal_is_a_plain_failure_not_an_ambiguous_send(self):
        self.fake.fail_start_code = "worktree_not_found"
        with self.assertRaises(TransportError) as raised:
            self.transport.send("codex-main", "do it", "r1")
        self.assertNotIsInstance(raised.exception, AmbiguousSend)
        self.assertEqual(raised.exception.code, "worktree_not_found")

    def test_completion_follows_durable_host_state(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        self.assertIsNone(self.transport.completion("codex-main", "r1", receipt.ref))
        self.fake.set_state(receipt.ref["dispatch_id"], "running")
        self.assertEqual(self.transport.completion("codex-main", "r1", receipt.ref)[0], "running")
        self.fake.set_state(receipt.ref["dispatch_id"], "succeeded")
        state, evidence = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertEqual(state, "succeeded")
        self.assertEqual(evidence["ref"], receipt.ref)
        self.fake.set_state(receipt.ref["dispatch_id"], "failed")
        self.assertEqual(self.transport.completion("codex-main", "r1", receipt.ref)[0], "failed")

    def test_completion_without_a_stored_reference_finds_the_worker_by_key(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        self.fake.set_state(receipt.ref["dispatch_id"], "succeeded")
        self.assertEqual(self.transport.completion("codex-main", "r1", {})[0], "succeeded")
        self.assertIsNone(self.transport.completion("codex-main", "never-sent", {}))

    def test_completion_on_failed_captures_clean_bounded_tail_and_plain_reason(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "failed")
        self.fake.set_tail(dispatch_id, ["", "\x1b[31m   \x1b[0m", *[f"\x1b[32mline {i}\x1b[0m" for i in range(1, 26)]])
        state, evidence = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertEqual(state, "failed")
        self.assertEqual(evidence["reason"], "worker failed on host without reporting")
        self.assertNotIn("cause", evidence)
        lines = evidence["terminal_tail"].splitlines()
        self.assertEqual(len(lines), 20)
        self.assertEqual(lines[0], "line 6")
        self.assertEqual(lines[-1], "line 25")
        self.assertNotIn("\x1b", evidence["terminal_tail"])

    def test_completion_on_failed_classifies_quota_and_pauses_model(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "failed")
        self.fake.set_tail(dispatch_id, ["starting", "\x1b[31mError: quota reached. Resets in 10m.\x1b[0m"])
        state, evidence = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertEqual(state, "failed")
        self.assertEqual(evidence["cause"], "quota")
        self.assertEqual(evidence["reason"], "Error: quota reached. Resets in 10m.")
        self.assertIn("quota reached", evidence["terminal_tail"])
        # The model that ran is paused in the registry.
        blocks = self.registry.get("codex-main").blocks
        self.assertIn("gpt-6-luna", blocks)

    def test_completion_on_failed_classifies_auth_and_pauses_profile(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "failed")
        self.fake.set_tail(dispatch_id, ["Error: not logged in"])
        state, evidence = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertEqual(state, "failed")
        self.assertEqual(evidence["cause"], "auth")
        self.assertEqual(evidence["reason"], "Error: not logged in")
        self.assertEqual(evidence["terminal_tail"], "Error: not logged in")
        blocks = self.registry.get("codex-main").blocks
        self.assertIn("*", blocks)

    def test_completion_on_failed_handles_empty_tail_and_read_error_gracefully(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "failed")
        state, evidence = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertEqual(state, "failed")
        self.assertNotIn("terminal_tail", evidence)
        self.assertEqual(evidence["reason"], "worker failed on host with no terminal output")

        self.fake.fail_read = True
        state, evidence = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertEqual(state, "failed")
        self.assertNotIn("terminal_tail", evidence)
        self.assertEqual(evidence["reason"], "worker failed on host with no terminal output")

    def test_completion_treats_abandoned_and_cancelled_as_failed_with_host_forensics(self):
        for idx, (host_state, stage) in enumerate(
            (("abandoned", "terminal_missing"), ("cancelled", "user_cancelled")), start=1
        ):
            with self.subTest(host_state=host_state):
                req = f"r-{idx}"
                receipt = self.transport.send("codex-main", "do it", req)
                dispatch_id = receipt.ref["dispatch_id"]
                self.fake.set_state(dispatch_id, host_state, stage=stage)
                self.fake.set_tail(dispatch_id, ["starting", "\x1b[31mworker gone\x1b[0m"])
                state, evidence = self.transport.completion("codex-main", req, receipt.ref)
                self.assertEqual(state, "failed")
                self.assertEqual(evidence["via"], "orca_worker_status")
                self.assertEqual(evidence["host_state"], host_state)
                self.assertEqual(evidence["stage"], stage)
                self.assertEqual(evidence["reason"], f"worker {host_state} on host (stage: {stage})")
                self.assertEqual(evidence["terminal_tail"], "starting\nworker gone")

                self.fake.set_state(dispatch_id, host_state)
                self.fake.set_tail(dispatch_id, [])
                state, evidence = self.transport.completion("codex-main", req, receipt.ref)
                self.assertEqual(state, "failed")
                self.assertEqual(evidence["host_state"], host_state)
                self.assertIsNone(evidence["stage"])
                self.assertEqual(evidence["reason"], f"worker {host_state} on host")
                self.assertNotIn("terminal_tail", evidence)

        receipt = self.transport.send("codex-main", "do it", "r-quota")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "abandoned", stage="terminal_missing")
        self.fake.set_tail(dispatch_id, ["Error: quota reached. Resets in 10m."])
        state, evidence = self.transport.completion("codex-main", "r-quota", receipt.ref)
        self.assertEqual(state, "failed")
        self.assertEqual(evidence["cause"], "quota")
        self.assertEqual(evidence["reason"], "Error: quota reached. Resets in 10m.")
        self.assertIn("gpt-6-luna", self.registry.get("codex-main").blocks)

    def test_completion_returns_none_for_ready_and_unrecognised_host_states(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        self.assertIsNone(self.transport.completion("codex-main", "r1", receipt.ref))
        self.fake.set_state(receipt.ref["dispatch_id"], "paused", stage="manual")
        self.assertIsNone(self.transport.completion("codex-main", "r1", receipt.ref))

    def test_completion_reports_running_when_ready_input_accepted_working_and_live(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "ready", stage="input_accepted")
        self.fake.set_activity(dispatch_id, "working", liveness="live")
        result = self.transport.completion("codex-main", "r1", receipt.ref)
        self.assertIsNotNone(result)
        state, evidence = result
        self.assertEqual(state, "running")
        self.assertEqual(evidence["via"], "orca_worker_status")
        self.assertEqual(evidence["ref"], receipt.ref)
        self.assertEqual(evidence["host_state"], "ready")
        self.assertEqual(evidence["stage"], "input_accepted")
        self.assertEqual(evidence["activity"], "working")
        self.assertEqual(evidence["liveness"], "live")

    def test_completion_returns_none_for_ready_input_accepted_without_working_and_live(self):
        cases = [
            ("activity_idle", "idle", "live"),
            ("activity_missing", None, "live"),
            ("liveness_unverifiable", "working", "unverifiable"),
            ("liveness_exited", "working", "exited"),
        ]
        for label, activity, liveness in cases:
            with self.subTest(case=label):
                req = f"r-{label}"
                receipt = self.transport.send("codex-main", "do it", req)
                dispatch_id = receipt.ref["dispatch_id"]
                self.fake.set_state(dispatch_id, "ready", stage="input_accepted")
                self.fake.set_activity(dispatch_id, activity, liveness=liveness)
                self.assertIsNone(self.transport.completion("codex-main", req, receipt.ref))

    def test_completion_returns_none_for_ready_without_stage_even_when_working(self):
        receipt = self.transport.send("codex-main", "do it", "r1")
        dispatch_id = receipt.ref["dispatch_id"]
        self.fake.set_state(dispatch_id, "ready", stage=None)
        self.fake.set_activity(dispatch_id, "working", liveness="live")
        self.assertIsNone(self.transport.completion("codex-main", "r1", receipt.ref))

    def test_ambiguous_send_carries_ref_and_tail_on_non_started_state_and_stays_backward_compatible(self):
        plain = AmbiguousSend("lost reply", "r0")
        self.assertEqual(plain.request_id, "r0")
        self.assertIsNone(plain.ref)
        self.assertEqual(plain.detail, "")

        self.fake.start_state = "outcome_unknown"
        self.fake.initial_dispatch_tail = ["\x1b[33mAuto mode\x1b[0m", "esc to dismiss"]
        with self.assertRaises(AmbiguousSend) as raised:
            self.transport.send("codex-main", "do it", "r1")
        err = raised.exception
        self.assertEqual(err.request_id, "r1")
        self.assertIsInstance(err.ref, dict)
        self.assertEqual(set(err.ref), {"run_id", "task_id", "dispatch_id", "profile", "model"})
        self.assertEqual(err.ref["profile"], "codex-main")
        self.assertEqual(err.ref["model"], "gpt-6-luna")
        self.assertEqual(err.detail, "Auto mode\nesc to dismiss")


class AutoTerminalTest(TempDirTestCase):
    """launch=terminal with a launch_command: the board creates the terminal, waits until it settles, then
    gives it work. A busy or unsettled terminal gets nothing."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock()
        self.profile = AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal",
                                    terminal_title="agy2", launch_command="agy2")
        self.transport, self.fake, self.registry = build(self.tmp, [self.profile], clock=self.clock)

    def test_a_missing_terminal_is_created_in_the_chosen_worktree_then_given_the_work(self):
        self.fake.created_terminal_noise = 5  # the start-up spinner
        self.assertTrue(self.transport.describe("agy2@path:/work/a").live)  # creatable counts as available
        receipt = self.transport.send("agy2@path:/work/a", "do it", "r1")
        created = self.fake.created_terminals()[0]
        self.assertEqual(created[created.index("--worktree") + 1], "path:/work/a")
        self.assertEqual(created[created.index("--title") + 1], "agy2")
        self.assertEqual(created[created.index("--command") + 1], "agy2")
        argv = self.fake.start_calls()[0]
        self.assertEqual(argv[argv.index("--terminal") + 1], "term_new_1")
        self.assertTrue(receipt.ref["reused_terminal"])

    def test_a_terminal_that_never_settles_gets_nothing_and_the_failure_is_clean(self):
        self.fake.created_terminal_noise = 10_000
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy2", "do it", "r1")
        self.assertEqual(raised.exception.code, "target_not_ready")
        self.assertNotIsInstance(raised.exception, AmbiguousSend)
        self.assertEqual(self.fake.start_calls(), [])

    def test_the_next_attempt_reuses_the_terminal_that_was_created(self):
        self.transport.send("agy2", "one", "r1")
        self.transport.send("agy2", "two", "r2")
        self.assertEqual(len(self.fake.created_terminals()), 1)
        self.assertEqual(len(self.fake.start_calls()), 2)

    def test_an_existing_terminal_that_is_still_printing_is_busy(self):
        self.fake.add_terminal("t1", "agy2", "antigravity", noisy_reads=10_000)
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy2", "do it", "r1")
        self.assertEqual(raised.exception.code, "target_busy")
        self.assertEqual(self.fake.start_calls(), [])
        self.assertEqual(self.fake.created_terminals(), [])

    def test_an_existing_idle_terminal_is_used_without_creating_another(self):
        self.fake.add_terminal("t1", "agy2", "antigravity")
        self.transport.send("agy2", "do it", "r1")
        self.assertEqual(self.fake.created_terminals(), [])
        self.assertEqual(self.fake.start_calls()[0][self.fake.start_calls()[0].index("--terminal") + 1], "t1")

    def test_a_terminal_in_another_worktree_is_not_reused(self):
        self.fake.add_terminal("t1", "agy2", "antigravity", worktree_path="/work/a")
        self.transport.send("agy2@path:/work/b", "do it", "r1")
        self.assertEqual(len(self.fake.created_terminals()), 1)
        self.transport.send("agy2@path:/work/a", "again", "r2")
        self.assertEqual(len(self.fake.created_terminals()), 1)  # /work/a still finds t1

    def test_without_a_launch_command_a_missing_terminal_is_not_created(self):
        self.registry.add(AgentProfile(name="agy3", agent_cli="antigravity", launch="terminal",
                                       terminal_title="agy3"))
        self.assertFalse(self.transport.describe("agy3").live)
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy3", "do it", "r1")
        self.assertEqual(raised.exception.code, "not_writable")
        self.assertEqual(self.fake.created_terminals(), [])

    def test_the_launch_command_cannot_smuggle_shell_syntax(self):
        for bad in ("agy2; rm -rf /", "agy2 && x", "$(x)", "agy2 | tee", "`x`", "a\nb", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidInput):
                    self.registry.add(AgentProfile(name="x", agent_cli="antigravity", launch="terminal",
                                                   terminal_title="x", launch_command=bad), replace=True)
        with self.assertRaises(InvalidInput):  # only meaningful for a reused terminal
            self.registry.add(AgentProfile(name="y", agent_cli="codex", model="m", launch_command="codex"))

    def test_new_terminal_waits_for_agent_identity_before_settling(self):
        self.fake.created_terminal_identity_delay = 3
        self.fake.created_terminal_noise = 2
        self.transport.send("agy2", "do it", "r1")
        # 3 identity-wait sleeps + 3 settle sleeps (2 noisy reads establish final cursor + 2 matching reads) = 6s.
        self.assertEqual(self.clock.now, 6.0)
        # First terminal read happens only after terminal list sees agentIdentity == "antigravity".
        first_read = next(i for i, c in enumerate(self.fake.calls) if c[1:3] == ["terminal", "read"])
        list_calls_before_read = [c for c in self.fake.calls[:first_read] if c[1:3] == ["terminal", "list"]]
        # 1 from _find_terminal + 4 from waiting for identity (3 None + 1 antigravity).
        self.assertEqual(len(list_calls_before_read), 5)
        self.assertEqual(self.fake.terminal_sends, [])

    def test_new_terminal_times_out_cleanly_when_agent_identity_never_appears(self):
        self.fake.created_terminal_identity_delay = 10_000
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy2", "do it", "r1")
        self.assertEqual(raised.exception.code, "target_not_ready")
        self.assertEqual(self.clock.now, 60.0)
        self.assertEqual(self.fake.start_calls(), [])
        self.assertEqual(self.fake.terminal_sends, [])

    def test_new_terminal_dismisses_esc_banner_verbatim_without_enter_then_resettles(self):
        self.fake.created_terminal_tail = ["Auto is now the default agent mode", "\x1b[2mPress Esc to dismiss\x1b[0m"]
        self.fake.dismiss_banner_noise = 2
        self.transport.send("agy2", "do it", "r1")
        self.assertEqual(self.fake.terminal_sends, [{"terminal": "term_new_1", "text": "\x1b", "enter": False}])
        send_argv = next(c for c in self.fake.calls if c[1:3] == ["terminal", "send"])
        self.assertNotIn("--enter", send_argv)
        self.assertEqual(send_argv[send_argv.index("--terminal") + 1], "term_new_1")
        self.assertEqual(send_argv[send_argv.index("--text") + 1], "\x1b")
        # Initial settle (2s) + re-settle after Escape (2 noisy reads + 2 matching reads = 3s) = 5s.
        self.assertEqual(self.clock.now, 5.0)
        self.assertEqual(len(self.fake.start_calls()), 1)

    def test_terminal_that_never_resettles_after_escape_fails_cleanly_and_sends_escape_once(self):
        self.fake.add_terminal("t1", "agy2", "antigravity", tail=["esc to dismiss"])
        self.fake.dismiss_banner_noise = 10_000
        with self.assertRaises(TransportError) as raised:
            self.transport.send("agy2", "do it", "r1")
        self.assertEqual(raised.exception.code, "target_busy")
        self.assertEqual(self.fake.terminal_sends, [{"terminal": "t1", "text": "\x1b", "enter": False}])
        self.assertEqual(self.fake.start_calls(), [])

    def test_reused_terminal_dismisses_banner_at_most_once_and_never_touches_other_terminals(self):
        self.fake.add_terminal("t1", "agy2", "antigravity", worktree_path="/work/a",
                               tail=["Auto mode", "esc to dismiss"])
        self.fake.add_terminal("t2", "other", "antigravity", worktree_path="/work/b",
                               tail=["Auto mode", "esc to dismiss"])
        self.fake.keep_banner_after_escape = True
        self.transport.send("agy2@path:/work/a", "do it", "r1")
        self.assertEqual(self.fake.terminal_sends, [{"terminal": "t1", "text": "\x1b", "enter": False}])
        self.assertEqual(len(self.fake.start_calls()), 1)

    def test_terminal_without_banner_never_receives_escape(self):
        self.fake.add_terminal("t1", "agy2", "antigravity", tail=["Ready for prompt"])
        self.transport.send("agy2", "do it", "r1")
        self.assertEqual(self.fake.terminal_sends, [])


if __name__ == "__main__":
    unittest.main()
