"""Orca orchestration adapter: start supervised workers, wait for their reports, manage their lifetime.

This is the second transport. `terminal send` continues an interactive session that already exists;
this one starts a new supervised worker and receives a structured `worker_done` instead of scraping a
terminal. The board stays the source of truth: Orca ids are stored as references, never as the record.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import TransportError
from .orca_cli import OrcaCli
from .transport import AmbiguousSend, Tri

MALFORMED_TYPE = "malformed"
COMPLETION_TYPES = frozenset({"worker_done"})
ATTENTION_TYPES = frozenset({"escalation", "question"})


@dataclass(frozen=True)
class WorkerRequest:
    run_id: str
    spec: str
    agent: str
    model: str  # always explicit: the board never falls back to the host default model
    effort: str
    request_key: str  # the board's attempt key; embedded in the task title so a lost reply can be reconciled
    worktree: str = "current"
    keep_open: bool = False
    task_title: str = "board task"


@dataclass(frozen=True)
class WorkerStarted:
    run_id: str
    task_id: str
    dispatch_id: str
    terminal: str | None
    agent: str
    model: str | None
    effort: str | None
    accepted: Tri
    started: Tri  # a successful worker-start only proves acceptance; the turn start is not observed yet


@dataclass(frozen=True)
class WorkerStatus:
    dispatch_id: str
    state: str  # for example running, succeeded, failed
    stage: str | None
    liveness: str | None
    terminal_state: str | None  # active, reclaimable, retained, release_pending, release_unknown, released
    waiting_on_human: str | None


@dataclass(frozen=True)
class OrchestrationEvent:
    message_id: str
    type: str
    sender: str
    subject: str
    body: str  # the report text: callers decide whether to store it; this adapter never logs it
    task_id: str | None
    dispatch_id: str | None
    handled: bool

    @property
    def is_completion(self) -> bool:
        return self.type in COMPLETION_TYPES

    @property
    def needs_attention(self) -> bool:
        return self.type in ATTENTION_TYPES

    @property
    def is_malformed(self) -> bool:
        return self.type == MALFORMED_TYPE


def _task_title(request: WorkerRequest) -> str:
    return f"[board:{request.request_key}] {request.task_title}"


class OrcaOrchestration:
    def __init__(self, cli: OrcaCli):
        self._cli = cli

    def create_run(self, objective: str) -> str:
        result = self._cli.call("orchestration", "run-create", "--objective", objective)
        return _require(result, "runId")

    def start_worker(self, request: WorkerRequest) -> WorkerStarted:
        """Start one worker. A lost or timed-out reply is reported as AmbiguousSend, never retried here."""
        if not request.model or not request.effort:
            raise TransportError("model and effort must be chosen explicitly", code="model_required")
        for field in ("run_id", "spec", "agent", "request_key"):
            if not getattr(request, field).strip():
                raise TransportError(f"{field} must not be blank", code="invalid_request")
        args = [
            "orchestration",
            "worker-start",
            "--run",
            request.run_id,
            "--worktree",
            request.worktree,
            "--agent",
            request.agent,
            "--model",
            request.model,
            "--effort",
            request.effort,
            "--task-title",
            _task_title(request),
            "--spec",
            request.spec,
        ]
        if request.keep_open:
            args.append("--keep-open")
        try:
            result = self._cli.call(*args, timeout_s=90.0)
        except TransportError as error:
            if error.code in ("timeout", "bad_output"):
                raise AmbiguousSend(
                    "worker-start reply was lost; reconcile before retrying", request_id=request.request_key
                ) from error
            raise
        return WorkerStarted(
            run_id=_require(result, "runId"),
            task_id=_require(result, "taskId"),
            dispatch_id=_require(result, "dispatchId"),
            terminal=result.get("terminal"),
            agent=result.get("agent", request.agent),
            model=result.get("model"),
            effort=result.get("effort"),
            accepted=Tri.YES,
            started=Tri.UNKNOWN,
        )

    def poll_events(self, run_id: str, timeout_ms: int = 30000) -> list[OrchestrationEvent]:
        """Wait for mail of this Run. Returns [] on timeout. Reading marks the mail handled by this reader."""
        result = self._cli.call(
            "orchestration", "check", "--run", run_id, "--wait", "--timeout-ms", str(timeout_ms),
            timeout_s=timeout_ms / 1000 + 15,
        )
        return [_parse_event(message) for message in result.get("messages") or []]

    def worker_status(self, dispatch_id: str) -> WorkerStatus:
        result = self._cli.call("orchestration", "worker-show", "--dispatch", dispatch_id)
        return WorkerStatus(
            dispatch_id=_require(result, "dispatchId"),
            state=_require(result, "state"),
            stage=result.get("stage"),
            liveness=result.get("liveness"),
            terminal_state=result.get("terminalState"),
            waiting_on_human=result.get("waitingOnHuman"),
        )

    def keep_open(self, dispatch_id: str) -> dict:
        """Cancel a pending automatic release (used while the result is not stored yet)."""
        return self._cli.call("orchestration", "worker-keep-open", "--dispatch", dispatch_id)

    def release(self, dispatch_id: str) -> dict:
        """Release a settled worker's terminal now. Idempotent on the host side."""
        return self._cli.call("orchestration", "worker-release", "--dispatch", dispatch_id)


def _require(mapping: dict, key: str) -> str:
    value = mapping.get(key)
    if not value:
        raise TransportError(f"orca reply is missing {key!r}", code="bad_output")
    return str(value)


def _parse_event(message: object) -> OrchestrationEvent:
    """Never raise here: reading mail consumes it, so a bad message is surfaced as type 'malformed'."""
    if not isinstance(message, dict):
        return OrchestrationEvent("", MALFORMED_TYPE, "", "", "", None, None, handled=False)
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    message_id = str(message.get("id") or "")
    message_type = str(message.get("type") or "")
    if not message_id or not message_type:
        message_type = MALFORMED_TYPE
    return OrchestrationEvent(
        message_id=message_id,
        type=message_type,
        sender=str(message.get("from", "")),
        subject=str(message.get("subject", "")),
        body=str(message.get("body", "")),
        task_id=payload.get("taskId"),
        dispatch_id=payload.get("dispatchId"),
        handled=bool(message.get("handled", False)),
    )
