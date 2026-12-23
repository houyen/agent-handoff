"""SessionTransport: the single boundary between the board and any agent host (Orca first).

Contract every implementation must satisfy (checked by tests/transport_contract.py):
  1. `send` never retries on its own. Retrying is the caller's explicit decision.
  2. Sending the same request_id with the same text again replays the first receipt and delivers nothing
     new. The same request_id with different text raises TransportError(code='request_mismatch').
  3. A target that is not a live agent (a shell, a closed terminal) receives nothing and raises
     TransportError. The board never falls back to typing a prompt into a shell.
  4. A receipt only says `started=yes` when the host observed the turn starting. Unknown stays unknown.
  5. If delivery is ambiguous (the host may or may not have received the text), raise AmbiguousSend
     carrying the request_id so the caller can reconcile with a replay instead of resending blindly.
  6. `reconcile` never delivers anything. It answers DELIVERED (with the stored receipt), ABSENT (only
     together with absence_is_proof=True, meaning the host can prove it never received that request),
     or UNKNOWN. A transport that cannot prove absence must answer UNKNOWN, never ABSENT.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from .errors import TransportError


class Tri(str, Enum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class TargetKind(str, Enum):
    CLAUDE_AGENT = "claude_agent"
    CODEX_AGENT = "codex_agent"
    ANTIGRAVITY_AGENT = "antigravity_agent"
    SHELL = "shell"
    UNKNOWN = "unknown"


AGENT_KINDS = (TargetKind.CLAUDE_AGENT, TargetKind.CODEX_AGENT, TargetKind.ANTIGRAVITY_AGENT)


@dataclass(frozen=True)
class TargetInfo:
    session_ref: str
    kind: TargetKind
    live: bool
    # Facts the host reports about the target right now (worktree, host, process incarnation, ...).
    # An intent may carry an `expect` mapping; every key must match here or nothing is sent.
    attributes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Receipt:
    request_id: str
    accepted: Tri  # the host took the input
    submitted: Tri  # the host observed the prompt being submitted
    started: Tri  # the host observed a turn starting
    detail: str = ""
    # Host references needed to follow the work later (for example run, task and dispatch ids).
    # Stored in the attempt's evidence; never the source of truth for the result.
    ref: dict = field(default_factory=dict)


class AmbiguousSend(TransportError):
    code = "ambiguous_send"

    def __init__(self, message: str, request_id: str, ref: dict | None = None, detail: str = ""):
        super().__init__(message)
        self.request_id = request_id
        self.ref = dict(ref) if ref is not None else None
        self.detail = detail


class Presence(str, Enum):
    DELIVERED = "delivered"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ReconcileResult:
    presence: Presence
    receipt: Receipt | None = None
    absence_is_proof: bool = False


# Optional: a transport that can write to an agent it started also has
#   send_peer_message(ref: dict, subject: str, body: str) -> None
# where `ref` is the receipt's ref. It returns only when the host took the message, raises
# TransportError(code=PEER_WORKER_ENDED) when that agent already ended (nothing was sent), AmbiguousSend when the
# answer was lost, and any other TransportError only when the host certainly did not take it: with a code in
# PEER_TRY_LATER the host could not be asked at all, any other code is a refusal. It never retries.
PEER_WORKER_ENDED = "peer_worker_ended"
PEER_TRY_LATER = frozenset({"host_unavailable", "no_sender_terminal", "spawn_failed", "orca_not_found"})


class SessionTransport(Protocol):
    def describe(self, session_ref: str) -> TargetInfo:
        """Describe the target right now. Callers must check this immediately before `send`."""

    def send(self, session_ref: str, text: str, request_id: str) -> Receipt:
        """Deliver one prompt to a live agent. See the module docstring for the contract."""

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        """Ask the host whether it received this request. Read-only: never delivers."""
