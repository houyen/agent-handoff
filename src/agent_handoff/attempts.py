"""Attempt state machine and what each state means for the user.

queued -> claimed -> accepted -> running -> succeeded | failed | cancelled
                  \\-> unknown_sent (delivery cannot be proven either way; never retried automatically)

Failure and cancellation never satisfy a "when the previous step finished" condition.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import BoardError

ACTIVE_STATES = frozenset({"queued", "claimed", "accepted", "running", "unknown_sent"})
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
ALL_STATES = ACTIVE_STATES | TERMINAL_STATES

TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"claimed", "cancelled"}),
    # claimed -> queued is only allowed with proof the host never received the prompt.
    "claimed": frozenset({"accepted", "running", "failed", "unknown_sent", "queued", "cancelled"}),
    "accepted": frozenset({"running", "succeeded", "failed", "cancelled"}),
    "running": frozenset({"succeeded", "failed", "cancelled"}),
    # A completion report proves delivery, so an unknown send may resolve straight to an outcome.
    "unknown_sent": frozenset({"accepted", "running", "succeeded", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


class InvalidTransition(BoardError):
    code = "invalid_transition"


def check_transition(current: str, target: str) -> None:
    if target not in TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(f"attempt cannot move from {current!r} to {target!r}")


@dataclass(frozen=True)
class StateView:
    label: str
    primary_action: str | None  # what the UI offers first; never a blind resend for unknown_sent
    can_resend: bool


DISPLAY: dict[str, StateView] = {
    "queued": StateView("Queued", None, False),
    "claimed": StateView("Sending", None, False),
    "accepted": StateView("Sent, waiting for the turn to start", None, False),
    "running": StateView("Running", None, False),
    "unknown_sent": StateView("Not sure it was sent", "reconcile", False),
    "succeeded": StateView("Done", None, False),
    "failed": StateView("Failed", "view_reason", True),
    "cancelled": StateView("Cancelled", "view_reason", True),
}
