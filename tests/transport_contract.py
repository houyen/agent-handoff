"""Conformance tests every SessionTransport implementation must pass (the fake now, Orca later).

Subclass `SessionTransportContract` together with unittest.TestCase and implement `make_harness`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from agent_handoff.errors import TransportError
from agent_handoff.transport import Presence, SessionTransport, Tri


@dataclass
class Harness:
    transport: SessionTransport
    agent_ref: str
    other_agent_ref: str
    shell_ref: str
    closed_ref: str
    delivery_count: Callable[[str], int]
    absence_provable: bool = True  # whether this transport can prove a request never arrived


class SessionTransportContract:
    def make_harness(self) -> Harness:
        raise NotImplementedError

    def test_a_prompt_reaches_only_the_chosen_agent(self):
        h = self.make_harness()
        h.transport.send(h.agent_ref, "step 1", request_id="r1")
        self.assertEqual(h.delivery_count(h.agent_ref), 1)
        self.assertEqual(h.delivery_count(h.other_agent_ref), 0)

    def test_replaying_the_same_request_delivers_nothing_new(self):
        h = self.make_harness()
        first = h.transport.send(h.agent_ref, "step 1", request_id="r1")
        replay = h.transport.send(h.agent_ref, "step 1", request_id="r1")
        self.assertEqual(first, replay)
        self.assertEqual(h.delivery_count(h.agent_ref), 1)

    def test_same_request_id_with_different_text_is_refused(self):
        h = self.make_harness()
        h.transport.send(h.agent_ref, "step 1", request_id="r1")
        with self.assertRaises(TransportError) as raised:
            h.transport.send(h.agent_ref, "something else", request_id="r1")
        self.assertEqual(raised.exception.code, "request_mismatch")
        self.assertEqual(h.delivery_count(h.agent_ref), 1)

    def test_a_shell_never_receives_a_prompt(self):
        h = self.make_harness()
        with self.assertRaises(TransportError) as raised:
            h.transport.send(h.shell_ref, "step 1", request_id="r1")
        self.assertEqual(raised.exception.code, "unsupported_target")
        self.assertEqual(h.delivery_count(h.shell_ref), 0)

    def test_a_closed_target_never_receives_a_prompt(self):
        h = self.make_harness()
        with self.assertRaises(TransportError) as raised:
            h.transport.send(h.closed_ref, "step 1", request_id="r1")
        self.assertEqual(raised.exception.code, "not_writable")
        self.assertEqual(h.delivery_count(h.closed_ref), 0)

    def test_receipt_levels_use_the_three_value_scale(self):
        h = self.make_harness()
        receipt = h.transport.send(h.agent_ref, "step 1", request_id="r1")
        for level in (receipt.accepted, receipt.submitted, receipt.started):
            self.assertIn(level, (Tri.YES, Tri.NO, Tri.UNKNOWN))
        self.assertEqual(receipt.request_id, "r1")

    def test_describe_reports_what_the_target_is_right_now(self):
        h = self.make_harness()
        self.assertTrue(h.transport.describe(h.agent_ref).live)
        self.assertFalse(h.transport.describe(h.closed_ref).live)

    def test_reconcile_after_a_send_reports_the_same_receipt_and_delivers_nothing(self):
        h = self.make_harness()
        receipt = h.transport.send(h.agent_ref, "step 1", request_id="r1")
        result = h.transport.reconcile(h.agent_ref, "r1")
        self.assertEqual(result.presence, Presence.DELIVERED)
        self.assertEqual(result.receipt, receipt)
        self.assertEqual(h.delivery_count(h.agent_ref), 1)

    def test_reconcile_of_an_unknown_request_never_claims_delivery_and_never_delivers(self):
        h = self.make_harness()
        result = h.transport.reconcile(h.agent_ref, "never-sent")
        self.assertNotEqual(result.presence, Presence.DELIVERED)
        self.assertEqual(h.delivery_count(h.agent_ref), 0)

    def test_absence_is_only_claimed_together_with_proof(self):
        h = self.make_harness()
        result = h.transport.reconcile(h.agent_ref, "never-sent")
        if result.presence == Presence.ABSENT:
            self.assertTrue(result.absence_is_proof)
        if not h.absence_provable:
            self.assertEqual(result.presence, Presence.UNKNOWN)
