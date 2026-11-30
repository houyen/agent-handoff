"""One-shot dispatcher: turns queued attempts into at most one delivery each, and recovers after crashes.

Rules it enforces:
  * An attempt is claimed with a compare-and-swap, so two workers never send the same one.
  * Inputs and the target are checked right before sending; a bad input sends nothing.
  * A lost receipt becomes `unknown_sent`. Nothing is ever resent automatically.
  * Recovery only requeues an attempt when the transport PROVES the host never received it.
No step here calls a model: waiting and recovering are plain code.
"""

from __future__ import annotations

import os
import uuid
from typing import Callable, Mapping

from .board import Board
from .errors import TransportError
from .transport import AGENT_KINDS, AmbiguousSend, Presence, Receipt, SessionTransport, Tri

PromptBuilder = Callable[[dict], str]


def default_prompt(view: dict) -> str:
    """Minimal prompt: references only. The real role-brief builder arrives with milestone 5."""
    return f"agent-handoff task {view['task_id']}, step {view['step_id']}, attempt {view['attempt_id']}."


def _receipt_evidence(receipt: Receipt, via: str) -> dict:
    return {
        "via": via,
        "accepted": receipt.accepted.value,
        "submitted": receipt.submitted.value,
        "started": receipt.started.value,
        "detail": receipt.detail,
    }


def _first_mismatch(expect: dict, attributes: dict) -> tuple[str, str, object] | None:
    for key, expected in expect.items():
        if attributes.get(key) != expected:
            return key, expected, attributes.get(key)
    return None


def _iso_to_ms(value: str | None) -> int | None:
    if not value:
        return None
    from datetime import datetime

    return int(datetime.fromisoformat(value).timestamp() * 1000)


def _state_for(receipt: Receipt) -> str:
    if receipt.started is Tri.YES:
        return "running"
    if receipt.accepted is Tri.YES:
        return "accepted"
    return "failed"


class Dispatcher:
    def __init__(
        self,
        board: Board,
        transports: Mapping[str, SessionTransport],
        worker_id: str | None = None,
        prompt_builder: PromptBuilder = default_prompt,
    ):
        self.board = board
        self.transports = transports
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.prompt_builder = prompt_builder

    # ---- normal path ---------------------------------------------------------------------

    def run_once(self) -> dict | None:
        """Claim one queued attempt and try to deliver it. Returns the attempt as it ended, or None if idle."""
        if not self.board.dispatch_enabled():
            return None  # sending is switched off (for example right after a restore)
        self.board.evaluate_waiting()
        claimed = self.board.claim_next(self.worker_id)
        if claimed is None:
            return None
        return self._deliver(claimed)

    def run_until_idle(self, limit: int = 1000) -> int:
        handled = 0
        while handled < limit and self.run_once() is not None:
            handled += 1
        return handled

    def _deliver(self, view: dict) -> dict:
        attempt_id = view["attempt_id"]
        check = self.board.check_attempt_inputs(attempt_id)
        if not check["ok"]:
            return self.board.reject_attempt_inputs(attempt_id, check)

        target = view["target"]
        transport = self.transports.get(target["adapter"])
        if transport is None:
            return self._fail(attempt_id, "no_transport", f"no transport for adapter {target['adapter']!r}")

        info = transport.describe(target["session_ref"])
        if not info.live:
            return self._fail(attempt_id, "not_writable", "target session is not live")
        if info.kind not in AGENT_KINDS:
            return self._fail(attempt_id, "unsupported_target", "target is not a recognized agent")

        mismatch = _first_mismatch(target.get("expect") or {}, info.attributes)
        if mismatch is not None:
            key, expected, actual = mismatch
            return self._fail(
                attempt_id, "target_changed", f"target {key!r} is {actual!r}, the user chose {expected!r}"
            )

        text = self.prompt_builder(view)
        try:
            receipt = transport.send(target["session_ref"], text, view["request_id"])
        except AmbiguousSend:
            return self.board.transition_attempt(
                attempt_id, "unknown_sent", {"delivery": "unknown", "request_id": view["request_id"]}
            )
        except TransportError as error:
            return self._fail(attempt_id, error.code, error.message)

        to_state = _state_for(receipt)
        evidence = _receipt_evidence(receipt, via="send")
        if to_state == "failed":
            evidence["delivered"] = "no"
        return self.board.transition_attempt(attempt_id, to_state, evidence)

    def _fail(self, attempt_id: str, code: str, reason: str) -> dict:
        return self.board.transition_attempt(
            attempt_id, "failed", {"code": code, "reason": reason, "delivered": "no"}
        )

    # ---- observing progress -------------------------------------------------------------

    def observe_progress(self) -> list[dict]:
        """Upgrade `accepted` attempts to `running` once the host shows the agent working since the claim."""
        upgraded: list[dict] = []
        if not self.board.dispatch_enabled():
            return upgraded
        for view in self.board.attempts_in_states(("accepted",)):
            transport = self.transports.get(view["target"]["adapter"])
            if transport is None:
                continue
            info = transport.describe(view["target"]["session_ref"])
            started_ms = info.attributes.get("state_started_ms")
            claimed_ms = _iso_to_ms(view["claimed_at"])
            if info.attributes.get("state") == "working" and started_ms and claimed_ms and started_ms >= claimed_ms:
                upgraded.append(
                    self.board.transition_attempt(view["attempt_id"], "running", {"via": "observed_working"})
                )
        return upgraded

    # ---- recovery ------------------------------------------------------------------------

    def recover(self, lease_seconds: float = 60.0) -> list[dict]:
        """Resolve attempts stuck in `claimed` (a worker died) or `unknown_sent` by asking the host.

        Safe to run any number of times. `lease_seconds` keeps a live worker that is still sending from
        being treated as dead: only claims older than the lease are examined.
        """
        resolved: list[dict] = []
        if not self.board.dispatch_enabled():
            return resolved
        stuck = self.board.attempts_in_states(("claimed",), older_than_seconds=lease_seconds)
        stuck += self.board.attempts_in_states(("unknown_sent",))
        for view in stuck:
            transport = self.transports.get(view["target"]["adapter"])
            if transport is None:
                continue
            result = transport.reconcile(view["target"]["session_ref"], view["request_id"])
            outcome = self._apply_reconcile(view, result)
            if outcome is not None:
                resolved.append(outcome)
        return resolved

    def _apply_reconcile(self, view: dict, result) -> dict | None:
        state = view["state"]
        attempt_id = view["attempt_id"]
        if result.presence is Presence.DELIVERED and result.receipt is not None:
            to_state = _state_for(result.receipt)
            return self.board.transition_attempt(attempt_id, to_state, _receipt_evidence(result.receipt, "reconcile"))
        if result.presence is Presence.ABSENT and result.absence_is_proof:
            evidence = {"delivery": "no", "proof": "host has no record of the request", "via": "reconcile"}
            if state == "claimed":
                return self.board.transition_attempt(attempt_id, "queued", evidence)
            # unknown_sent proven absent: nothing was delivered, but a person decides whether to resend.
            return self.board.transition_attempt(attempt_id, "failed", {**evidence, "code": "never_delivered"})
        if state == "claimed":
            return self.board.transition_attempt(
                attempt_id, "unknown_sent", {"delivery": "unknown", "via": "recovery", "request_id": view["request_id"]}
            )
        return None  # already unknown_sent and still unknown: leave it for a person
