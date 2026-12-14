"""Orca orchestration adapter: start supervised workers, wait for their reports, manage their lifetime.

This is the second transport. `terminal send` continues an interactive session that already exists;
this one starts a new supervised worker and receives a structured `worker_done` instead of scraping a
terminal. The board stays the source of truth: Orca ids are stored as references, never as the record.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from .errors import TransportError
from .orca_cli import OrcaCli
from .transport import AmbiguousSend, Tri

MAX_RUN_PAGES = 5
MALFORMED_TYPE = "malformed"
COMPLETION_TYPES = frozenset({"worker_done"})
ATTENTION_TYPES = frozenset({"escalation", "question"})


@dataclass(frozen=True)
class WorkerRequest:
    run_id: str
    spec: str
    agent: str
    request_key: str  # the board's attempt key; embedded in the task title so a lost reply can be reconciled
    # A new launch needs an explicit model: the board never falls back to the host default model. Effort is
    # optional because some agents carry it inside the model id. A reused terminal takes neither (Orca refuses).
    model: str | None = None
    effort: str | None = None
    terminal: str | None = None  # handle of a prepared terminal to reuse instead of launching a new agent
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
    state: str | None = None  # the host's dispatch state at start, for example ready or outcome_unknown


@dataclass(frozen=True)
class FoundWorker:
    run_id: str
    task_id: str
    dispatch_id: str
    terminal: str | None
    model: str | None = None  # read back from the Task title, where the board wrote it when it started the worker
    profile: str | None = None  # the agent profile that ran it, read back the same way


@dataclass(frozen=True)
class WorkerStatus:
    dispatch_id: str
    state: str  # for example running, succeeded, failed
    stage: str | None
    liveness: str | None
    terminal_state: str | None  # active, reclaimable, retained, release_pending, release_unknown, released
    waiting_on_human: str | None
    activity: str | None = None  # what the host sees the agent doing right now, for example idle or working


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
    to: str = ""
    thread_id: str | None = None
    sequence: int = 0
    created_at: str | None = None

    @property
    def is_completion(self) -> bool:
        return self.type in COMPLETION_TYPES

    @property
    def needs_attention(self) -> bool:
        return self.type in ATTENTION_TYPES

    @property
    def is_malformed(self) -> bool:
        return self.type == MALFORMED_TYPE


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def task_title(request_key: str, spec: str, title: str) -> str:
    """The board key and a digest of the spec ride in the title, so the host record alone can answer
    "was this request received, and with this exact text"."""
    return f"[board:{request_key}#{text_digest(spec)}] {title}"


def run_objective(request_key: str) -> str:
    return f"[board:{request_key}]"


_TITLE_MODEL = re.compile(r" · model=(\S+)$")
_TITLE_PROFILE = re.compile(r"\] board task via ([a-z0-9][a-z0-9_-]*)")


def title_profile(title: str) -> str | None:
    """The agent profile the board named in a Task title ("board task via <profile>"), or None."""
    found = _TITLE_PROFILE.search(title)
    return found.group(1) if found else None


def title_model(title: str) -> str | None:
    """The model the board named in a Task title (" · model=<id>" at the end), or None."""
    found = _TITLE_MODEL.search(title)
    return found.group(1) if found else None


def parse_task_title(title: str) -> tuple[str, str] | None:
    """Return (request_key, digest) from a board task title, or None when it is not one of ours."""
    if not title.startswith("[board:") or "]" not in title:
        return None
    key, sep, digest = title[len("[board:"):title.index("]")].rpartition("#")
    return (key, digest) if sep and key else None


def _task_title(request: WorkerRequest) -> str:
    return task_title(request.request_key, request.spec, request.task_title)


class OrcaOrchestration:
    def __init__(self, cli: OrcaCli, run_index=None):
        """`run_index` maps each Run objective to its id. Without it, finding a Run means scanning the newest few
        hundred; with it, a Run is found however many were created since."""
        self._cli = cli
        self._run_index = run_index

    def create_run(self, objective: str) -> str:
        result = self._cli.call("orchestration", "run-create", "--objective", objective)
        run_id = _require(result, "runId")
        if self._run_index is not None:
            self._run_index.put(objective, run_id)  # the host has no way to delete Runs and lists only the newest
        return run_id

    def start_worker(self, request: WorkerRequest) -> WorkerStarted:
        """Start one worker. A lost or timed-out reply is reported as AmbiguousSend, never retried here."""
        if request.terminal:
            if request.model or request.effort:
                raise TransportError("a reused terminal cannot take model or effort", code="invalid_request")
        elif not request.model:
            raise TransportError("model must be chosen explicitly", code="model_required")
        for field in ("run_id", "spec", "request_key"):
            if not getattr(request, field).strip():
                raise TransportError(f"{field} must not be blank", code="invalid_request")
        args = ["orchestration", "worker-start", "--run", request.run_id, "--worktree", request.worktree]
        if request.terminal:
            args += ["--terminal", request.terminal]
        else:
            if not request.agent.strip():
                raise TransportError("agent must not be blank", code="invalid_request")
            args += ["--agent", request.agent, "--model", request.model]
            if request.effort:
                args += ["--effort", request.effort]
        args += ["--task-title", _task_title(request), "--spec", request.spec]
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
            state=result.get("state"),
        )

    def find_worker(self, request_key: str, spec: str | None = None) -> "FoundWorker | None":
        """Look for the worker started for this board key, using only host records. Read-only.

        Returns None when nothing is found. That is NOT proof that nothing was sent: the host can lose a
        receipt, so callers must treat None as "unknown", never as "absent".
        A different spec under the same key raises request_mismatch; pass spec=None to skip that check.
        """
        objective = run_objective(request_key)
        run_id = tasks = None
        indexed = self._run_index.get(objective) if self._run_index is not None else None
        if indexed:
            try:
                tasks = self._cli.call("orchestration", "task-list", "--run", indexed).get("tasks") or []
                run_id = indexed
            except TransportError:
                self._run_index.forget(objective)  # the host no longer has that Run: let the scan decide
        if run_id is None:
            run_id = self._find_run(objective)
            if run_id is None:
                return None
            if self._run_index is not None:
                self._run_index.put(objective, run_id)
            tasks = self._cli.call("orchestration", "task-list", "--run", run_id).get("tasks") or []
        for task in tasks:
            parsed = parse_task_title(str(task.get("title", "")))
            if parsed is None or parsed[0] != request_key:
                continue
            if spec is not None and parsed[1] != text_digest(spec):
                raise TransportError(
                    "this request key was already used with different text", code="request_mismatch"
                )
            task_id = _require(task, "id")
            dispatch = self._cli.call("orchestration", "dispatch-show", "--task", task_id).get("dispatch") or {}
            return FoundWorker(run_id=run_id, task_id=task_id, dispatch_id=_require(dispatch, "id"),
                               terminal=dispatch.get("assignee_handle"), model=title_model(str(task.get("title", ""))),
                               profile=title_profile(str(task.get("title", ""))))
        return None

    def owns_run(self, request_key: str, run_id: str) -> bool:
        run = self._cli.call("orchestration", "run-show", "--id", run_id)
        if _require(run, "runId") != run_id:
            raise TransportError("worker run does not match the recorded reference", code="bad_output")
        return _require(run, "objective") == run_objective(request_key)

    def worker_details(self, dispatch_id: str) -> dict:
        return self._cli.call("orchestration", "worker-show", "--dispatch", dispatch_id, "--full")

    def _find_run(self, objective: str) -> str | None:
        cursor = None
        for _ in range(MAX_RUN_PAGES):
            args = ["orchestration", "run-list", "--limit", "100"]
            if cursor:
                args += ["--cursor", cursor]
            page = self._cli.call(*args)
            for run in page.get("runs") or []:
                if run.get("objective") == objective:
                    return _require(run, "id")
            cursor = page.get("nextCursor")
            if not cursor:
                return None
        return None

    def poll_events(self, run_id: str, timeout_ms: int = 30000) -> list[OrchestrationEvent]:
        """Wait for mail of this Run. Returns [] on timeout. Reading marks the mail handled by this reader."""
        result = self._cli.call(
            "orchestration", "check", "--run", run_id, "--wait", "--timeout-ms", str(timeout_ms),
            timeout_s=timeout_ms / 1000 + 15,
        )
        return [_parse_event(message) for message in result.get("messages") or []]

    def inbox(self, run_id: str, limit: int = 50) -> list[OrchestrationEvent]:
        """List mail of this Run without consuming it. Read-only (`orchestration inbox`, never `check`)."""
        if not run_id.strip():
            raise TransportError("run_id must not be blank", code="invalid_request")
        result = self._cli.call("orchestration", "inbox", "--run", run_id, "--full", "--limit", str(limit))
        return [_parse_event(message) for message in result.get("messages") or []]

    def reply(self, message_id: str, body: str, run_id: str | None = None) -> dict:
        """Answer a worker question using `orchestration reply`."""
        if not message_id.strip() or not body.strip():
            raise TransportError("message_id and body must not be blank", code="invalid_request")
        args = ["orchestration", "reply", "--id", message_id, "--body", body]
        if run_id:
            args += ["--run", run_id]
        return self._cli.call(*args)

    def send_message(
        self,
        to: str,
        subject: str,
        body: str,
        run_id: str | None = None,
        thread_id: str | None = None,
    ) -> dict:
        """Send coordinator guidance using `orchestration send` (for example to resume after an escalation)."""
        if not to.strip() or not subject.strip() or not body.strip():
            raise TransportError("to, subject and body must not be blank", code="invalid_request")
        args = ["orchestration", "send", "--to", to, "--subject", subject, "--body", body]
        if run_id:
            args += ["--run", run_id]
        if thread_id:
            args += ["--thread-id", thread_id]
        return self._cli.call(*args)

    def worker_status(self, dispatch_id: str) -> WorkerStatus:
        result = self._cli.call("orchestration", "worker-show", "--dispatch", dispatch_id)
        return WorkerStatus(
            dispatch_id=_require(result, "dispatchId"),
            state=_require(result, "state"),
            stage=result.get("stage"),
            liveness=result.get("liveness"),
            terminal_state=result.get("terminalState"),
            waiting_on_human=result.get("waitingOnHuman"),
            activity=result.get("activity"),
        )

    def worker_tail(self, dispatch_id: str, limit: int = 20) -> list:
        """The last output rows of the worker's terminal. A bounded read that consumes nothing on the host."""
        result = self._cli.call("orchestration", "worker-read", "--dispatch", dispatch_id,
                                "--source", "terminal", "--limit", str(limit))
        rows = (result.get("terminal") or {}).get("tail")
        return rows if isinstance(rows, list) else []

    def keep_open(self, dispatch_id: str) -> dict:
        """Cancel a pending automatic release (used while the result is not stored yet)."""
        return self._cli.call("orchestration", "worker-keep-open", "--dispatch", dispatch_id)

    def stop(self, dispatch_id: str) -> dict:
        """Fence an unsettled Dispatch and close its agent terminal (`worker-release` refuses unsettled ones)."""
        return self._cli.call("orchestration", "worker-stop", "--dispatch", dispatch_id, timeout_s=60.0)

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
    raw_payload = message.get("payload")
    payload: dict = {}
    if isinstance(raw_payload, dict):
        payload = raw_payload
    elif isinstance(raw_payload, str) and raw_payload.strip():
        try:
            decoded = json.loads(raw_payload)
            if isinstance(decoded, dict):
                payload = decoded
        except json.JSONDecodeError:
            payload = {}
    message_id = str(message.get("id") or "")
    message_type = str(message.get("type") or "")
    if not message_id or not message_type:
        message_type = MALFORMED_TYPE
    sender = message.get("from")
    if sender is None:
        sender = message.get("from_handle")
    recipient = message.get("to")
    if recipient is None:
        recipient = message.get("to_handle")
    handled = bool(message["handled"]) if "handled" in message else bool(message.get("read", False))
    raw_seq = message.get("sequence", 0)
    sequence = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
    thread_id = message.get("thread_id") or message.get("threadId") or None
    created_at = message.get("created_at") or message.get("createdAt") or None
    return OrchestrationEvent(
        message_id=message_id,
        type=message_type,
        sender=str(sender or ""),
        subject=str(message.get("subject") or ""),
        body=str(message.get("body") or ""),
        task_id=payload.get("taskId") or payload.get("task_id"),
        dispatch_id=payload.get("dispatchId") or payload.get("dispatch_id"),
        handled=handled,
        to=str(recipient or ""),
        thread_id=str(thread_id) if thread_id else None,
        sequence=sequence,
        created_at=str(created_at) if created_at else None,
    )
