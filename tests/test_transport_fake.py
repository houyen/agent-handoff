import unittest

from support import SRC  # noqa: F401  (puts src on sys.path)
from transport_contract import Harness, SessionTransportContract

from agent_handoff.transport import AmbiguousSend, TargetKind, Tri
from agent_handoff.transport_fake import FakeTransport


def build_fake() -> FakeTransport:
    fake = FakeTransport()
    fake.add_target("claude-1", TargetKind.CLAUDE_AGENT)
    fake.add_target("codex-1", TargetKind.CODEX_AGENT)
    fake.add_target("shell-1", TargetKind.SHELL)
    fake.add_target("closed-1", TargetKind.CLAUDE_AGENT, live=False)
    return fake


class FakeTransportContractTest(SessionTransportContract, unittest.TestCase):
    def make_harness(self) -> Harness:
        fake = build_fake()
        return Harness(
            transport=fake,
            agent_ref="claude-1",
            other_agent_ref="codex-1",
            shell_ref="shell-1",
            closed_ref="closed-1",
            delivery_count=fake.delivery_count,
        )


class FakeTransportBehaviorTest(unittest.TestCase):
    def test_lost_receipt_raises_ambiguous_send_and_replay_recovers_it_without_redelivery(self):
        fake = build_fake()
        fake.ambiguous_refs.add("claude-1")
        with self.assertRaises(AmbiguousSend) as raised:
            fake.send("claude-1", "step 1", request_id="r1")
        self.assertEqual(raised.exception.request_id, "r1")
        self.assertEqual(fake.delivery_count("claude-1"), 1)
        fake.ambiguous_refs.clear()
        receipt = fake.send("claude-1", "step 1", request_id="r1")
        self.assertEqual(receipt.accepted, Tri.YES)
        self.assertEqual(fake.delivery_count("claude-1"), 1)

    def test_an_unobserved_turn_start_stays_unknown(self):
        fake = build_fake()
        fake.unobserved_refs.add("claude-1")
        receipt = fake.send("claude-1", "step 1", request_id="r1")
        self.assertEqual(receipt.accepted, Tri.YES)
        self.assertEqual(receipt.started, Tri.UNKNOWN)

    def test_unknown_targets_are_treated_as_not_live(self):
        fake = build_fake()
        self.assertFalse(fake.describe("never-seen").live)
