"""SessionTransport for Orca terminals: continue an interactive agent session that is already open.

What Orca reports (observed on Orca 1.4.261, see docs/agent-coordination-part-01-sessions.md):
  * `terminal list` rows carry the handle, worktree, host, process incarnation, `writable`, and
    `agentIdentity` (claude, codex, ... or none for a plain shell).
  * `terminal send --wait-submit` returns stages: `input_accepted`, then `turn_started` when the host saw
    the agent begin a turn. A plain shell only ever gets `input_accepted` and provider `unsupported`.
Orca issues its own request ids, so the board cannot pick one. To make a lost reply recoverable the prompt
carries a visible marker `[agent-handoff-request: <id>]`; `reconcile` looks for it in the terminal output.
Finding the marker proves the text reached the terminal. NOT finding it proves nothing (output scrolls), so
reconcile answers UNKNOWN, never ABSENT.
"""

from __future__ import annotations

import hashlib
import re

from .errors import TransportError
from .orca_cli import OrcaCli
from .transport import (
    AmbiguousSend,
    Presence,
    Receipt,
    ReconcileResult,
    TargetInfo,
    TargetKind,
    Tri,
)

AGENT_KINDS_BY_IDENTITY = {"claude": TargetKind.CLAUDE_AGENT, "codex": TargetKind.CODEX_AGENT}
TAIL_LINES = 300
MARKER_FORMAT = "[agent-handoff-request: {request_id}]"

_DEFINITE_FAILURE_CODES = {"terminal_not_writable": "not_writable"}
_AMBIGUOUS_CODES = frozenset({"timeout", "bad_output"})


def marker_for(request_id: str) -> str:
    return MARKER_FORMAT.format(request_id=request_id)


def _squash(text: str) -> str:
    """Remove all whitespace so a marker wrapped across terminal lines is still found."""
    return re.sub(r"\s+", "", text)


class OrcaTerminalTransport:
    def __init__(self, cli: OrcaCli, wait_submit_seconds: int = 20):
        self._cli = cli
        self._wait_submit = wait_submit_seconds
        # Same-process replay guard (request id -> (session, text hash, receipt)). Orca cannot replay a
        # board-chosen id, and the dispatcher never re-sends an attempt, so this only protects direct callers.
        self._sent: dict[str, tuple[str, str, Receipt]] = {}

    # ---- describe -------------------------------------------------------------------------

    def describe(self, session_ref: str) -> TargetInfo:
        row = self._find_terminal(session_ref)
        if row is None:
            return TargetInfo(session_ref, TargetKind.UNKNOWN, live=False)
        live = bool(row.get("connected")) and bool(row.get("writable")) and not row.get("orphaned")
        identity = row.get("agentIdentity")
        if identity is None:
            kind = TargetKind.SHELL
        else:
            kind = AGENT_KINDS_BY_IDENTITY.get(str(identity), TargetKind.UNKNOWN)
        attributes = {
            "agent": str(identity) if identity else "shell",
            "worktree_id": str(row.get("worktreeId") or ""),
            "host": str(row.get("executionHostId") or ""),
            "incarnation": str(row.get("incarnationId") or ""),
            "branch": str(row.get("branch") or ""),
        }
        state = self._agent_state(row)
        if state is not None:
            attributes["state"] = state[0]
            attributes["state_started_ms"] = state[1]
        return TargetInfo(session_ref, kind, live, attributes)

    def _find_terminal(self, session_ref: str) -> dict | None:
        result = self._cli.call("terminal", "list")
        return next((t for t in result.get("terminals") or [] if t.get("handle") == session_ref), None)

    def _agent_state(self, row: dict) -> tuple[str, int] | None:
        """(state, state_started_ms) of the agent in this terminal, from `worktree ps`. None if not found."""
        pane = f"{row.get('tabId')}:{row.get('leafId')}"
        try:
            result = self._cli.call("worktree", "ps")
        except TransportError:
            return None
        for worktree in result.get("worktrees") or []:
            for agent in worktree.get("agents") or []:
                if agent.get("paneKey") == pane:
                    return str(agent.get("state")), int(agent.get("stateStartedAt") or 0)
        return None

    # ---- send -----------------------------------------------------------------------------

    def send(self, session_ref: str, text: str, request_id: str) -> Receipt:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        previous = self._sent.get(request_id)
        if previous is not None:
            if previous[0] != session_ref or previous[1] != digest:
                raise TransportError(
                    f"request {request_id} was already used with different input", code="request_mismatch"
                )
            return previous[2]  # replay: nothing is typed again

        info = self.describe(session_ref)
        if not info.live:
            raise TransportError(f"terminal {session_ref} is not writable", code="not_writable")
        if info.kind not in (TargetKind.CLAUDE_AGENT, TargetKind.CODEX_AGENT):
            raise TransportError("terminal is not a recognized agent", code="unsupported_target")
        if info.attributes.get("state") == "working":
            raise TransportError("the agent is in the middle of a turn", code="target_busy")

        payload = f"{text} {marker_for(request_id)}"
        try:
            result = self._cli.call(
                "terminal", "send", "--terminal", session_ref, "--enter",
                "--wait-submit", str(self._wait_submit), "--text", payload,
                timeout_s=self._wait_submit + 30.0,
            )
        except TransportError as error:
            suggests_retry = "--retry-request" in error.message and error.code not in _DEFINITE_FAILURE_CODES
            if error.code in _AMBIGUOUS_CODES or suggests_retry:
                raise AmbiguousSend(
                    "terminal send reply was lost; reconcile before resending", request_id=request_id
                ) from error
            raise TransportError(error.message, code=_DEFINITE_FAILURE_CODES.get(error.code, error.code)) from error

        receipt = _receipt_from_send(result, request_id)
        self._sent[request_id] = (session_ref, digest, receipt)
        return receipt

    # ---- reconcile ------------------------------------------------------------------------

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        try:
            result = self._cli.call("terminal", "read", "--terminal", session_ref, "--limit", str(TAIL_LINES))
        except TransportError:
            return ReconcileResult(Presence.UNKNOWN)
        tail = (result.get("terminal") or {}).get("tail") or []
        if _squash(marker_for(request_id)) in _squash("\n".join(str(line) for line in tail)):
            receipt = Receipt(
                request_id=request_id,
                accepted=Tri.YES,
                submitted=Tri.UNKNOWN,
                started=Tri.UNKNOWN,
                detail="marker seen in terminal output; submission not proven",
            )
            return ReconcileResult(Presence.DELIVERED, receipt=receipt)
        return ReconcileResult(Presence.UNKNOWN)  # scrollback is bounded: absence here proves nothing


def _receipt_from_send(result: dict, request_id: str) -> Receipt:
    send = result.get("send") or {}
    prompt = send.get("prompt") or {}
    stages = set(prompt.get("stages") or [])
    if not send.get("accepted"):
        raise TransportError("terminal did not accept the input", code="not_accepted")
    turn_started = "turn_started" in stages
    return Receipt(
        request_id=request_id,
        accepted=Tri.YES,
        submitted=Tri.YES if turn_started else Tri.UNKNOWN,
        started=Tri.YES if turn_started else Tri.UNKNOWN,
        detail=f"provider={prompt.get('provider')} observation={prompt.get('observation')} stages={sorted(stages)}",
    )
