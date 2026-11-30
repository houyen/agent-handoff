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
        AgentProfile(name="codex-main", orca_agent="codex", model="gpt-6-luna", effort="low"),
        AgentProfile(name="claude-main", orca_agent="claude", model="m1"),
        AgentProfile(name="zsh-main", orca_agent="zsh", model="m1"),
        AgentProfile(name="agy2", orca_agent="antigravity", launch="terminal", terminal_title="agy2"),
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
        self.transport.send("codex-main@path:/work/repo", "do it", "r1")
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
        self.registry.add(AgentProfile(name="old", orca_agent="codex", model="m", expires_on=date(2020, 1, 1)))
        self.registry.add(AgentProfile(name="off", orca_agent="codex", model="m", enabled=False))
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


class AutoTerminalTest(TempDirTestCase):
    """launch=terminal with a launch_command: the board creates the terminal, waits until it settles, then
    gives it work. A busy or unsettled terminal gets nothing."""

    def setUp(self) -> None:
        super().setUp()
        self.profile = AgentProfile(name="agy2", orca_agent="antigravity", launch="terminal",
                                    terminal_title="agy2", launch_command="agy2")
        self.transport, self.fake, self.registry = build(self.tmp, [self.profile])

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
        self.registry.add(AgentProfile(name="agy3", orca_agent="antigravity", launch="terminal",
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
                    self.registry.add(AgentProfile(name="x", orca_agent="antigravity", launch="terminal",
                                                   terminal_title="x", launch_command=bad), replace=True)
        with self.assertRaises(InvalidInput):  # only meaningful for a reused terminal
            self.registry.add(AgentProfile(name="y", orca_agent="codex", model="m", launch_command="codex"))


if __name__ == "__main__":
    unittest.main()
