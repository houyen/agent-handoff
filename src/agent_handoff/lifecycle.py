"""Session lifecycle policy: what the board may do with a finished session. Pure logic, no I/O.

Rules (approved 29/11/2026, see docs/agent-coordination-orca-orchestration.md):
  1. The board never closes a session it did not open, and never closes one the user is using.
  2. A session that has not settled is never touched.
  3. Terminals hold evidence, so nothing is released before the result is stored as an artifact.
  4. Board-supervised read-only roles are released automatically once the artifact is stored.
  5. Board-supervised roles that write stay open for the user to continue the conversation.
     The dispatcher closes them once their step (or card) is accepted as done, unless the user asked to keep them.
  6. Unsupervised or user-opened sessions only get a manual "close" offer, never an automatic close.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

READ_ONLY_ROLES = frozenset({"researcher", "verifier", "planner"})
SETTLED_STATES = frozenset({"done", "failed", "cancelled"})


class Opener(str, Enum):
    BOARD_SUPERVISED = "board_supervised"  # started with orchestration worker-start
    BOARD_UNSUPERVISED = "board_unsupervised"  # started with agent launch: Orca never releases it
    USER = "user"


class Action(str, Enum):
    NONE = "none"  # leave it alone and show nothing
    WAIT = "wait"  # not ready to decide yet
    KEEP_OPEN = "keep_open"  # cancel any pending automatic release
    AUTO_RELEASE = "auto_release"  # release now (or let the pending release run)
    OFFER_CLOSE = "offer_close"  # show a manual close button; the user decides


@dataclass(frozen=True)
class SessionFacts:
    opener: Opener
    state: str  # agent state as the host reports it: working, done, failed, ...
    role: str
    artifact_submitted: bool
    worker_done_received: bool = False
    keep_open_requested: bool = False
    user_attached_recently: bool = False


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


def decide(facts: SessionFacts) -> Decision:
    if facts.state not in SETTLED_STATES:
        return Decision(Action.WAIT, "session has not settled")

    if facts.opener is Opener.BOARD_SUPERVISED:
        return _decide_supervised(facts)
    return _decide_unsupervised(facts)


def _decide_supervised(facts: SessionFacts) -> Decision:
    if not facts.worker_done_received:
        # The host may release on its own timer only after worker_done, so no action is needed.
        return Decision(Action.WAIT, "no worker_done report yet; reconcile before acting")
    if facts.user_attached_recently:
        return Decision(Action.KEEP_OPEN, "the user is using this session")
    if not facts.artifact_submitted:
        return Decision(Action.KEEP_OPEN, "result is not stored as an artifact yet; keep the evidence")
    if facts.keep_open_requested:
        return Decision(Action.KEEP_OPEN, "the user asked to keep this session open")
    if facts.role in READ_ONLY_ROLES:
        return Decision(Action.AUTO_RELEASE, "read-only role and result stored")
    return Decision(Action.KEEP_OPEN, "writing role: the user may continue the conversation")


def _decide_unsupervised(facts: SessionFacts) -> Decision:
    if facts.user_attached_recently:
        return Decision(Action.NONE, "the user is using this session")
    if facts.artifact_submitted:
        return Decision(Action.OFFER_CLOSE, "result stored; the user may close it manually")
    return Decision(Action.NONE, "result is not stored yet")
