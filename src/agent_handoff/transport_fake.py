"""In-memory SessionTransport for tests and for building the board before the Orca adapter exists."""

from __future__ import annotations

from .errors import TransportError
from .transport import AGENT_KINDS, AmbiguousSend, Presence, ReconcileResult, Receipt, TargetInfo, TargetKind, Tri


class FakeTransport:
    def __init__(self, targets: dict[str, TargetInfo] | None = None):
        self.targets: dict[str, TargetInfo] = dict(targets or {})
        self.delivered: dict[str, list[str]] = {}
        self._receipts: dict[str, tuple[str, str, Receipt]] = {}  # request_id -> (ref, text, receipt)
        self.ambiguous_refs: set[str] = set()  # deliver, then raise AmbiguousSend
        self.unobserved_refs: set[str] = set()  # deliver but never observe the turn start
        self.absence_provable = True  # when False, reconcile answers UNKNOWN for requests it has no record of

    def add_target(self, session_ref: str, kind: TargetKind, live: bool = True) -> None:
        self.targets[session_ref] = TargetInfo(session_ref=session_ref, kind=kind, live=live)

    def describe(self, session_ref: str) -> TargetInfo:
        return self.targets.get(session_ref, TargetInfo(session_ref, TargetKind.UNKNOWN, live=False))

    def delivery_count(self, session_ref: str) -> int:
        return len(self.delivered.get(session_ref, []))

    def send(self, session_ref: str, text: str, request_id: str) -> Receipt:
        previous = self._receipts.get(request_id)
        if previous is not None:
            prev_ref, prev_text, prev_receipt = previous
            if prev_ref != session_ref or prev_text != text:
                raise TransportError(
                    f"request {request_id} was already used with different input", code="request_mismatch"
                )
            return prev_receipt  # replay: nothing is delivered again

        target = self.describe(session_ref)
        if not target.live:
            raise TransportError(f"target {session_ref} is not live", code="not_writable")
        if target.kind not in AGENT_KINDS:
            raise TransportError(f"target {session_ref} is not a recognized agent", code="unsupported_target")

        self.delivered.setdefault(session_ref, []).append(text)
        observed = Tri.UNKNOWN if session_ref in self.unobserved_refs else Tri.YES
        receipt = Receipt(
            request_id=request_id, accepted=Tri.YES, submitted=observed, started=observed, detail="fake"
        )
        self._receipts[request_id] = (session_ref, text, receipt)
        if session_ref in self.ambiguous_refs:
            raise AmbiguousSend("receipt lost after delivery", request_id=request_id)
        return receipt

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        previous = self._receipts.get(request_id)
        if previous is not None and previous[0] == session_ref:
            return ReconcileResult(Presence.DELIVERED, receipt=previous[2])
        if self.absence_provable:
            return ReconcileResult(Presence.ABSENT, absence_is_proof=True)
        return ReconcileResult(Presence.UNKNOWN)
