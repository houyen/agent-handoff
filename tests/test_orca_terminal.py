import unittest

from orca_fake import FakeOrca
from support import SRC  # noqa: F401
from transport_contract import Harness, SessionTransportContract

from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_terminal import OrcaTerminalTransport, marker_for
from agent_handoff.transport import AmbiguousSend, Presence, TargetKind, Tri


def build() -> tuple[OrcaTerminalTransport, FakeOrca]:
    fake = FakeOrca()
    fake.add("term-claude", "claude")
    fake.add("term-codex", "codex")
    fake.add("term-shell", None)
    fake.add("term-closed", "claude", writable=False)
    return OrcaTerminalTransport(OrcaCli(binary="/fake/orca", runner=fake), wait_submit_seconds=1), fake


class OrcaTerminalContractTest(SessionTransportContract, unittest.TestCase):
    """The same conformance suite the in-memory fake passes. Reconcile is UNKNOWN-only here, by design."""

    def make_harness(self) -> Harness:
        transport, fake = build()
        return Harness(
            transport=transport,
            agent_ref="term-claude",
            other_agent_ref="term-codex",
            shell_ref="term-shell",
            closed_ref="term-closed",
            delivery_count=fake.delivery_count,
            absence_provable=False,
        )

    def test_reconcile_after_a_send_reports_the_same_receipt_and_delivers_nothing(self):
        # Orca-specific: the receipt found by reconcile only proves the text reached the terminal.
        h = self.make_harness()
        h.transport.send(h.agent_ref, "step 1", request_id="r1")
        result = h.transport.reconcile(h.agent_ref, "r1")
        self.assertEqual(result.presence, Presence.DELIVERED)
        self.assertEqual(result.receipt.accepted, Tri.YES)
        self.assertEqual(result.receipt.started, Tri.UNKNOWN)
        self.assertEqual(h.delivery_count(h.agent_ref), 1)


class OrcaTerminalBehaviorTest(unittest.TestCase):
    def test_describe_reads_identity_worktree_host_and_incarnation_from_the_terminal_list(self):
        transport, _ = build()
        info = transport.describe("term-claude")
        self.assertEqual(info.kind, TargetKind.CLAUDE_AGENT)
        self.assertTrue(info.live)
        self.assertEqual(info.attributes["agent"], "claude")
        self.assertEqual(info.attributes["worktree_id"], "wt-1")
        self.assertEqual(info.attributes["host"], "local")
        self.assertEqual(info.attributes["incarnation"], "inc-term-claude")
        self.assertEqual(info.attributes["state"], "done")

    def test_a_plain_shell_is_a_shell_and_an_unknown_handle_is_not_live(self):
        transport, _ = build()
        self.assertEqual(transport.describe("term-shell").kind, TargetKind.SHELL)
        self.assertFalse(transport.describe("no-such-handle").live)
        self.assertFalse(transport.describe("term-closed").live)

    def test_a_started_turn_is_reported_as_started_and_the_marker_rides_with_the_prompt(self):
        transport, fake = build()
        receipt = transport.send("term-claude", "do the step", request_id="req-AT-1")
        self.assertEqual((receipt.accepted, receipt.started), (Tri.YES, Tri.YES))
        self.assertEqual(fake.deliveries["term-claude"], [f"do the step {marker_for('req-AT-1')}"])

    def test_input_accepted_without_a_turn_start_stays_unknown_not_running(self):
        transport, fake = build()
        fake.never_started.add("term-claude")
        receipt = transport.send("term-claude", "do the step", request_id="req-AT-1")
        self.assertEqual((receipt.accepted, receipt.started), (Tri.YES, Tri.UNKNOWN))

    def test_an_agent_in_the_middle_of_a_turn_is_never_interrupted(self):
        transport, fake = build()
        fake.terminals["term-claude"]["state"] = "working"
        with self.assertRaises(TransportError) as raised:
            transport.send("term-claude", "do the step", request_id="r1")
        self.assertEqual(raised.exception.code, "target_busy")
        self.assertEqual(fake.delivery_count("term-claude"), 0)

    def test_a_terminal_that_went_back_to_a_shell_gets_nothing(self):
        transport, fake = build()
        fake.become_shell("term-claude")
        with self.assertRaises(TransportError) as raised:
            transport.send("term-claude", "do the step", request_id="r1")
        self.assertEqual(raised.exception.code, "unsupported_target")
        self.assertEqual(fake.delivery_count("term-claude"), 0)

    def test_a_lost_reply_is_ambiguous_and_reconcile_finds_the_marker_without_sending_again(self):
        transport, fake = build()
        fake.lose_reply_for.add("term-claude")
        with self.assertRaises(AmbiguousSend) as raised:
            transport.send("term-claude", "do the step", request_id="req-AT-9")
        self.assertEqual(raised.exception.request_id, "req-AT-9")
        result = transport.reconcile("term-claude", "req-AT-9")
        self.assertEqual(result.presence, Presence.DELIVERED)
        self.assertEqual(fake.delivery_count("term-claude"), 1)

    def test_reconcile_finds_a_marker_that_the_terminal_wrapped_across_lines(self):
        transport, fake = build()
        marker = marker_for("req-AT-3")
        fake.terminals["term-claude"]["tail"] = ["prompt text [agent-handoff-req", "uest: req-AT-3]"]
        self.assertEqual(marker, "[agent-handoff-request: req-AT-3]")
        self.assertEqual(transport.reconcile("term-claude", "req-AT-3").presence, Presence.DELIVERED)

    def test_a_missing_marker_proves_nothing_so_reconcile_says_unknown_not_absent(self):
        transport, _ = build()
        result = transport.reconcile("term-claude", "req-never")
        self.assertEqual(result.presence, Presence.UNKNOWN)
        self.assertFalse(result.absence_is_proof)

    def test_reconcile_of_a_closed_terminal_is_unknown(self):
        transport, fake = build()
        fake.close("term-claude")
        self.assertEqual(transport.reconcile("term-claude", "r1").presence, Presence.UNKNOWN)

    def test_a_non_agent_identity_is_not_a_target(self):
        transport, fake = build()
        fake.add("term-gemini", "gemini")
        self.assertEqual(transport.describe("term-gemini").kind, TargetKind.UNKNOWN)
        with self.assertRaises(TransportError):
            transport.send("term-gemini", "x", request_id="r1")
        self.assertEqual(fake.delivery_count("term-gemini"), 0)


if __name__ == "__main__":
    unittest.main()
