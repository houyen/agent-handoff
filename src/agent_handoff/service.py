"""Local web service: the only process that writes the board database on behalf of the browser.

Security model (design review items 12 and 13, see docs/agent-coordination-security.md):
  * Binds to 127.0.0.1 only. The `Host` header must name this exact address, which blocks DNS rebinding.
  * No cookies. The page reads a random token from the URL fragment (never sent to the server) and sends it
    in the `X-Agent-Handoff-Token` header. A cross-site page cannot set that header without a CORS preflight, and no
    CORS headers are ever sent, so cross-site requests cannot act as the user.
  * `Origin`, when present, must be this service's own origin. Writes must be `application/json`.
  * GET handlers only read. Writes go through the Board facade, which owns every rule.
  * Agent sessions use narrow, expiring capability tokens bound to one card; they can never list the board.
  * Logs record method, path and status only: never tokens, bodies or file contents.
"""

from __future__ import annotations

import base64
import csv
import hmac
import io
import json
import re
import time
import secrets
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from . import views
from .adapters import adapter_for_profile, has_capability
from .apply_diff import CheckoutNotClean, DiffDoesNotApply
from .intents import AlreadyReplied, NotStalled, latest_intent_attempt, worktree_info
from .blobs import verify_blob
from .board import ACCEPTANCE_CHECKS, ROLES, Board
from .acceptance_checks import run_check
from .agents import is_pool_ref, quota_command_of
from .lessons import DEFAULT_DAYS
from .model_router import NoModelAvailable, RouterConfig, keep_only, models_not_offered
from .sessions import create_card_from_session, list_sessions
from .process_lock import DispatcherLock
from . import board_signin
from .worktree_git import GitError, preview_untracked, snapshot_exclusions
from .worktree_manager import parse_isolated
from .errors import (
    ArtifactMissing,
    BoardError,
    ChecksumMismatch,
    Forbidden,
    InputChanged,
    InvalidInput,
    NotFound,
    RevisionConflict,
)

PACKAGE_DIR = Path(__file__).parent
WEB_DIR = Path(__file__).with_name("web")
MAX_BODY_BYTES = 1024 * 1024
ARTIFACT_BODY_OVERHEAD_BYTES = 64 * 1024  # the JSON around an agent's file: its name, kind and event id
DISCARD_BODY_MAX_BYTES = 64 * 1024 * 1024  # how much of a refused body is read before answering anyway
PREVIEW_MAX_ROWS = 200
PREVIEW_MAX_BYTES = 2 * 1024 * 1024
TEXT_BINARY_SNIFF_BYTES = 8192
SESSIONS_CACHE_SECONDS = 4.0
PREVIEW_NOT_ALLOWED_MSG = (
    "only CSV and text artifacts (plan, research_note, verdict, doc_update, diff, "
    "or .md/.markdown/.txt/.diff/.patch/.json/.log/.yaml/.yml) have an inline preview"
)
STATIC_TYPES = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}
HTML_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

TargetsProvider = Callable[[], dict]


class Principal:
    """Who is calling. `task_id` is None for the user, who may touch every card."""

    def __init__(self, kind: str, task_id: str | None = None, scope: str = "full", label: str = "",
                 attempt_id: str | None = None):
        self.kind = kind  # 'user' | 'capability'
        self.task_id = task_id
        self.scope = scope
        self.label = label
        self.attempt_id = attempt_id

    @property
    def is_user(self) -> bool:
        return self.kind == "user"

    def require_user(self) -> None:
        if not self.is_user:
            raise Forbidden("this action is only for the person using the board")

    def require_task(self, task_id: str) -> None:
        if not self.is_user and self.task_id != task_id:
            raise Forbidden("this token does not cover that card")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, data: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.data = status, code, message, data


class AgentHandoffService:
    def __init__(
        self,
        home: Path | str,
        port: int = 0,
        targets_provider: TargetsProvider | None = None,
        dispatcher_factory: Callable[[Board], object] | None = None,
        auto_dispatch: bool = False,
        log: Callable[[str], None] | None = None,
        collect_interval: float = 0.0,
        agent_registry=None,
        sessions_provider=None,
        persistent_token: bool = False,
        quota_reader=None,
        codex_quota_reader=None,
        workspace_opener: Callable[[str], dict] | None = None,
    ):
        self.workspace_opener = workspace_opener  # opens a card's repo as an Orca workspace; None leaves Orca alone
        self._home = Path(home).expanduser()
        self._dispatcher_lock: DispatcherLock | None = None
        self._write_lock = threading.RLock()
        self.board = Board(home, shared_across_threads=True, agent_registry=agent_registry,
                           write_lock=self._write_lock)
        self._agent_registry = agent_registry
        self._quota_reader = quota_reader
        self._codex_quota_reader = codex_quota_reader
        self._sessions_provider = sessions_provider or (lambda: {"available": False, "note": "no host connected", "sessions": []})
        self._sessions_cache_lock = threading.Lock()
        self._sessions_cache: tuple[dict, float] | None = None
        self.lock = threading.RLock()  # request connection
        self.host_lock = threading.Lock()  # session/worktree effects, including their keep flags
        self._dispatch_pass_lock = threading.Lock()  # one dispatcher may fetch quota between claims
        self._session_cleanup_after = 0
        self._collect_pass_lock = threading.Lock()  # acceptance commands can outlive the host phase
        self._repo_lock = threading.Lock()  # repository discovery and session-card binding
        self._drain = threading.Condition()
        self._active_operations = 0
        self._waiting_workspaces: dict[object, str] = {}
        self._close_when_drained = False
        self._board_closed = False
        self._recover_pending = False
        self._delivery_owner = None
        self._delivery_progress = threading.Condition(self.lock)
        self._registry_lock = threading.Lock()
        self._unblock_versions = {}
        self._deferred = threading.local()  # operation admission and work deferred until after a response
        # A long-running board keeps its token in the data folder so a bookmarked URL survives restarts.
        self.user_token = board_signin.load_or_create(self._home) if persistent_token else secrets.token_urlsafe(32)
        self._targets_provider = targets_provider or (lambda: {"available": False, "note": "no host connected", "targets": []})
        self._dispatcher_factory = dispatcher_factory
        self.auto_dispatch = auto_dispatch
        self._log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self._server = ThreadingHTTPServer(("127.0.0.1", port), self._make_handler())
        self._thread: threading.Thread | None = None
        # Seconds between checks for finished delegated work. 0 turns the check off.
        self._collect_interval = collect_interval
        self._stopping = threading.Event()
        self._collector: threading.Thread | None = None

    # ---- lifecycle ------------------------------------------------------------------------

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def launch_url(self) -> str:
        """The token rides in the fragment: browsers never send it to the server or to other sites."""
        return f"{self.origin}/#token={self.user_token}"

    @property
    def quota_launch_url(self) -> str:
        """Direct URL to the standalone quota page carrying the user token in its fragment."""
        return f"{self.origin}/quota#token={self.user_token}"

    def start(self) -> None:
        with self.lock:
            self.board.usage.prune()  # keeps the usage log to its default window (180 days)
        # A service that dispatches is the only process that does: it holds the dispatcher lock until it stops.
        if self._dispatcher_factory is not None and (self.auto_dispatch or self._collect_interval > 0):
            lock = DispatcherLock(self._home)
            lock.acquire()
            try:
                with self.lock:
                    self.board.store.clear_stale_worktree_actions()
                    self._recover_pending = self.board.store.conn.execute(
                        "SELECT 1 FROM attempts WHERE state IN ('claimed', 'unknown_sent') LIMIT 1"
                    ).fetchone() is not None
            except BaseException:
                lock.release()
                raise
            self._dispatcher_lock = lock
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.05), name="agent-handoff-service", daemon=True
        )
        self._thread.start()
        if self._recover_pending:
            self._dispatch_in_background(recovery_only=True)
        if self._collect_interval > 0 and self._dispatcher_factory is not None:
            self._collector = threading.Thread(
                target=self._collect_loop, name="agent-handoff-collect", daemon=True
            )
            self._collector.start()

    def _collect_loop(self) -> None:
        while not self._stopping.wait(self._collect_interval):
            try:
                self.collect_cycle()
            except Exception as error:  # the loop must outlive one bad host answer
                self._log(f"collect failed: {type(error).__name__}")

    @contextmanager
    def _operation(self):
        if getattr(self._deferred, "in_operation", False):
            yield
            return
        with self._drain:
            if self._stopping.is_set():
                raise ApiError(503, "stopping", "the board service is stopping")
            self._active_operations += 1
        self._deferred.in_operation = True
        try:
            yield
        finally:
            self._deferred.in_operation = False
            with self._drain:
                self._active_operations -= 1
                self._close_if_drained()
                self._drain.notify_all()

    @contextmanager
    def _operation_board(self):
        """Give each operation its own connection for its full lifetime."""
        with self._operation():
            board = Board(self._home, agent_registry=self.board.agent_registry, write_lock=self._write_lock)
            try:
                with board.usage.acting(*self.board.usage.origin):
                    yield board
            finally:
                board.close()

    @contextmanager
    def _host_action_board(self):
        with self.host_lock:
            if self._stopping.is_set():
                raise ApiError(503, "stopping", "the board service is stopping")
            with self._operation_board() as board:
                yield board

    def _close_if_drained(self) -> None:
        if self._close_when_drained and not self._active_operations and not self._board_closed:
            self.board.close()
            self._board_closed = True
            if self._dispatcher_lock is not None:
                self._dispatcher_lock.release()
                self._dispatcher_lock = None

    def _new_dispatcher(self, board):
        dispatcher = self._dispatcher_factory(board)
        dispatcher.stall_pause_guard = self._stall_pause_guard
        dispatcher.delivery_changed = self._notify_delivery_progress
        dispatcher.stopping = self._stopping.is_set
        dispatcher.log = self._log
        return dispatcher

    def _notify_delivery_progress(self):
        with self._delivery_progress:
            self._delivery_progress.notify_all()

    def _stall_pause_guard(self, name):
        with self._registry_lock:
            version = self._unblock_versions.get(name, 0)

        def record(action):
            with self._registry_lock:
                if self._unblock_versions.get(name, 0) == version:
                    action()

        return record

    def collect_cycle(self) -> None:
        """Collect finished work and send any newly ready attempts."""
        with self._operation():
            self.collect_now()
            if self._stopping.is_set() or self._dispatcher_factory is None:
                return
            with self.lock:
                recovering = self._recover_pending and self.board.dispatch_enabled()
                pending = self.auto_dispatch and self.board.dispatch_pending()
            if pending:
                self._run_dispatcher()
            elif recovering:
                self._run_dispatcher(recovery_only=True)

    def collect_now(self) -> list[dict]:
        """Record finished delegated work as attempt outcomes."""
        if self._dispatcher_factory is None:
            return []
        with self._collect_pass_lock, self._operation_board() as board:
            with self.host_lock:
                if self._stopping.is_set():
                    return []
                dispatcher = self._new_dispatcher(board)
                moved = [{"attempt_id": v["attempt_id"], "state": v["state"]} for v in dispatcher.collect_completions()]
                dispatcher.session_cleanup_after = self._session_cleanup_after
                dispatcher.manage_sessions()
                self._session_cleanup_after = dispatcher.session_cleanup_after
                for operation in (dispatcher.manage_worktrees,
                                  dispatcher.deliver_peer_messages,
                                  dispatcher.watch_stalls, dispatcher.watch_inbox,
                                  dispatcher.record_quota, dispatcher.record_models, dispatcher.manage_lanes):
                    if self._stopping.is_set():
                        return moved
                    operation()
                jobs = dispatcher.pending_checks()
            # Acceptance commands can take minutes. The collect-pass lock prevents duplicate jobs.
            for job in jobs:
                if self._stopping.is_set():
                    break
                result = run_check(job["argv"], job["cwd"], job["timeout_s"])
                dispatcher.record_check(job["attempt_id"], job["index"], result)
            return moved

    def stop(self) -> None:
        deadline = time.monotonic() + 15
        with self._drain:
            self._stopping.set()
            skipped = list(self._waiting_workspaces.values())
            self._waiting_workspaces.clear()
        for repo_id in skipped:
            self._log(f"workspace open skipped for {repo_id}: service stopping")
        with self._drain:
            self._drain.wait_for(lambda: self._active_operations == 0,
                                 timeout=max(0, deadline - time.monotonic() - .1))
        if self._thread and self._thread.is_alive():
            self._server.shutdown()
        self._server.server_close()
        with self._drain:
            # If the budget ran out, the last operation closes the shared connection.
            # It can still finish safely when stop() is used inside a long-lived process.
            self._close_when_drained = True
            self._close_if_drained()

    # ---- routing --------------------------------------------------------------------------

    def _routes(self):
        return [
            ("GET", r"^/api/board$", self._get_board),
            ("GET", r"^/api/targets$", self._get_targets),
            ("GET", r"^/api/quota$", self._get_quota),
            ("GET", r"^/api/lessons$", self._get_lessons),
            ("GET", r"^/api/tasks/([^/]+)/signals$", self._get_task_signals),
            ("POST", r"^/api/tasks/([^/]+)/lessons$", self._post_lesson),
            ("POST", r"^/api/lessons/([^/]+)/(approve|reject|retire)$", self._post_lesson_decision),
            ("GET", r"^/api/sessions$", self._get_sessions),
            ("GET", r"^/api/sessions/cleanup$", self._get_session_cleanup),
            ("POST", r"^/api/sessions/cleanup$", self._post_session_cleanup),
            ("POST", r"^/api/sessions/card$", self._post_session_card),
            ("POST", r"^/api/tasks$", self._post_task),
            ("GET", r"^/api/tasks/([^/]+)$", self._get_task),
            ("POST", r"^/api/tasks/([^/]+)/steps$", self._post_step),
            ("POST", r"^/api/tasks/([^/]+)/steps/([^/]+)/done$", self._post_step_done),
            ("POST", r"^/api/tasks/([^/]+)/steps/([^/]+)/update$", self._post_step_update),
            ("POST", r"^/api/tasks/([^/]+)/steps/([^/]+)/remove$", self._post_step_remove),
            ("POST", r"^/api/tasks/([^/]+)/steps/([^/]+)/move$", self._post_step_move),
            ("POST", r"^/api/tasks/([^/]+)/steps/([^/]+)/peer$", self._post_step_peer),
            ("POST", r"^/api/tasks/([^/]+)/steps/([^/]+)/peer-allow$", self._post_step_peer_allow),
            ("GET", r"^/api/tasks/([^/]+)/peer-messages$", self._get_peer_messages),
            ("POST", r"^/api/tasks/([^/]+)/rename$", self._post_task_rename),
            ("POST", r"^/api/tasks/([^/]+)/close$", self._post_task_close),
            ("POST", r"^/api/tasks/([^/]+)/reopen$", self._post_task_reopen),
            ("GET", r"^/api/artifacts/([^/]+)/versions/(\d+)/preview$", self._get_preview),
            ("GET", r"^/api/artifacts/([^/]+)/versions/(\d+|latest)/content$", self._get_content),
            ("POST", r"^/api/artifacts/([^/]+)/versions/(\d+)/apply$", self._post_artifact_apply),
            ("POST", r"^/api/artifacts/([^/]+)/versions/(\d+)/accept$", self._post_artifact_accept),
            ("POST", r"^/api/tasks/([^/]+)/comments$", self._post_comment),
            ("POST", r"^/api/tasks/([^/]+)/decisions$", self._post_decision),
            ("POST", r"^/api/tasks/([^/]+)/dispatch$", self._post_dispatch),
            ("POST", r"^/api/intents/([^/]+)/resend$", self._post_resend),
            ("POST", r"^/api/attempts/([^/]+)/resend$", self._post_resend_attempt),
            ("POST", r"^/api/attempts/([^/]+)/accept-result$", self._post_accept_result),
            ("GET", r"^/api/attempts/([^/]+)$", self._get_attempt),
            ("POST", r"^/api/attempts/([^/]+)/checks/([0-9]+)/(rerun|accept|approve)$", self._post_check_action),
            ("POST", r"^/api/attempts/([^/]+)/artifacts$", self._post_attempt_artifact),
            ("POST", r"^/api/attempts/([^/]+)/complete$", self._post_attempt_complete),
            ("POST", r"^/api/agents/([^/]+)/unblock$", self._post_unblock),
            ("POST", r"^/api/attempts/([^/]+)/keep-open$", self._post_keep_open),
            ("POST", r"^/api/attempts/([^/]+)/keep-open/undo$", self._post_keep_open_undo),
            ("POST", r"^/api/attempts/([^/]+)/close-session$", self._post_close_session),
            ("POST", r"^/api/attempts/([^/]+)/worktree/keep$", self._post_worktree_keep),
            ("POST", r"^/api/attempts/([^/]+)/worktree/unkeep$", self._post_worktree_unkeep),
            ("POST", r"^/api/attempts/([^/]+)/worktree/remove$", self._post_worktree_remove),
            ("POST", r"^/api/attempts/([^/]+)/abandon$", self._post_abandon),
            ("POST", r"^/api/attempts/([^/]+)/reply$", self._post_attempt_reply),
            ("POST", r"^/api/attempts/([^/]+)/peer-messages$", self._post_peer_message),
            ("POST", r"^/api/dispatch/run$", self._post_dispatch_run),
        ]

    # ---- read handlers --------------------------------------------------------------------

    def _get_board(self, who, query, _body):
        who.require_user()
        with self.lock:
            return views.board_overview(
                self.board,
                repo_id=_first(query, "repo"),
                needs_user_only=_first(query, "needs") in ("1", "true"),
                query=_first(query, "q"),
            )

    def repo_id_for_path(self, raw_path: str) -> str | None:
        """Return the registered repo_id containing `raw_path`, or None if unknown. Thread-safe and read-only."""
        with self._operation_board() as board:
            return _repo_id_for_path(board, raw_path)

    def _get_targets(self, who, _query, _body):
        who.require_user()
        return self._targets_provider()

    def _get_quota(self, who, query, _body):
        who.require_user()
        fresh = _first(query, "fresh") in ("1", "true")
        return quota_overview(self._agent_registry, self._quota_reader, fresh=fresh, registry_lock=self.lock,
                              codex_reader=self._codex_quota_reader)

    def _board_started_terminals(self) -> set:
        """Terminals the board opened for its own agents (one per model of a profile), which are not hand-driven sessions."""
        if self._agent_registry is None:
            return set()
        from .json_map import JsonMap

        lanes = JsonMap(self._agent_registry.path.parent / "lanes.json")
        return set(lanes._load().values())

    def _cached_sessions(self) -> dict:
        with self._sessions_cache_lock:
            if self._sessions_cache is not None:
                data, fetched_at = self._sessions_cache
                if time.monotonic() - fetched_at < SESSIONS_CACHE_SECONDS:
                    return data
            data = self._sessions_provider()
            self._sessions_cache = (data, time.monotonic())
            return data

    def _get_sessions(self, who, _query, _body):
        who.require_user()
        data = self._cached_sessions()
        with self.lock:
            sessions = list_sessions(self.board, data.get("sessions") or [], hide=self._board_started_terminals())
        return {"available": data.get("available", False), "note": data.get("note", ""), "sessions": sessions}

    def _session_cleanup(self, who, query, *, apply):
        who.require_user()
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no transport is configured")
        raw_after = _first(query, "after") or "0"
        if not raw_after.isascii() or not raw_after.isdecimal() or len(raw_after) > 18:
            raise InvalidInput("after must be a non-negative batch cursor")
        with self._host_action_board() as board:
            return self._new_dispatcher(board).cleanup_sessions(after=int(raw_after), apply=apply)

    def _get_session_cleanup(self, who, query, _body):
        return self._session_cleanup(who, query, apply=False)

    def _post_session_cleanup(self, who, query, _body):
        return self._session_cleanup(who, query, apply=True)

    def _post_session_card(self, who, _query, body):
        who.require_user()
        handle = str(body.get("handle") or "")
        rows = (self._sessions_provider().get("sessions")) or []
        row = next((r for r in rows if r.get("handle") == handle), None)
        if row is None:
            raise NotFound(f"no such session: {handle!r}")
        with self._repo_lock, self._operation_board() as board:
            card = create_card_from_session(board, row, body.get("title"), event_id=body.get("event_id"))
        with self._sessions_cache_lock:
            self._sessions_cache = None
        return card

    def _get_task(self, who, _query, _body, task_id):
        who.require_task(task_id)
        with self.lock:
            return views.card_detail(self.board, task_id)

    def _get_attempt(self, who, _query, _body, attempt_id):
        who.require_user()
        with self.lock:
            return views.attempt_detail(self.board, attempt_id)

    def _artifact_blob(self, who, artifact_id: str, version: int | None, *, attempt_id: str | None = None) -> tuple[dict, Path]:
        with self.lock:
            task_id = self.board.artifact_task(artifact_id)
            if task_id is None:
                raise NotFound(f"artifact {artifact_id} not found")
            who.require_task(task_id)  # checked before any bytes are read
            opened = self.board.open_artifact(artifact_id, version=version, attempt_id=attempt_id)
            return opened, Path(opened["path"])

    def _get_preview(self, who, query, _body, artifact_id, version):
        opened, path = self._artifact_blob(who, artifact_id, int(version))
        with self.lock:
            row = self.board.store.conn.execute(
                "SELECT name, kind FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
        name, kind = row["name"], row["kind"]
        if name.lower().endswith(".csv"):
            limit = min(int(_first(query, "rows") or 50), PREVIEW_MAX_ROWS)
            with path.open("rb") as fh:
                raw = fh.read(PREVIEW_MAX_BYTES)
            rows = list(csv.reader(io.StringIO(raw.decode("utf-8", errors="replace"))))
            header, data = (rows[0], rows[1:]) if rows else ([], [])
            return {
                "columns": header,
                "rows": data[:limit],
                "total_rows": len(data),
                "truncated": len(data) > limit or opened["size_bytes"] > PREVIEW_MAX_BYTES,
            }
        if not views.is_text_previewable(name, kind):
            raise ApiError(415, "not_previewable", PREVIEW_NOT_ALLOWED_MSG)
        with path.open("rb") as fh:
            raw = fh.read(PREVIEW_MAX_BYTES)
        if b"\x00" in raw[:TEXT_BINARY_SNIFF_BYTES]:
            raise ApiError(415, "not_previewable", "binary artifacts cannot be previewed inline")
        size_bytes = opened["size_bytes"]
        shown_bytes = len(raw)
        return {
            "format": "text",
            "text": raw.decode("utf-8", errors="replace"),
            "truncated": size_bytes > shown_bytes,
            "size_bytes": size_bytes,
            "shown_bytes": shown_bytes,
        }

    def _get_content(self, who, query, _body, artifact_id, version):
        attempt_id = _first(query, "attempt")
        if attempt_id is not None:
            attempt_id = attempt_id.strip()
            if not attempt_id:
                raise InvalidInput("attempt must not be empty")
            if version != "latest":
                raise InvalidInput("give either version or attempt, not both")
        opened, path = self._artifact_blob(
            who, artifact_id, None if version == "latest" else int(version), attempt_id=attempt_id
        )
        filename = f'attachment; filename="{artifact_id}-v{opened["version"]}.bin"'
        return _Raw(path.read_bytes(), "application/octet-stream", filename)

    def _post_artifact_apply(self, who, _query, body, artifact_id, version):
        who.require_user()
        check = body.get("check", False)
        if not isinstance(check, bool):
            raise InvalidInput("check must be true or false")
        event_id = None if check else _require_event_id(body)
        with self._host_action_board() as board:
            if check:
                return board.apply_diff_artifact(artifact_id, int(version), check=True)
            return board.apply_diff_artifact(artifact_id, int(version), event_id=event_id)

    def _post_artifact_accept(self, who, _query, body, artifact_id, version):
        who.require_user()
        event_id = _require_event_id(body)
        _actor, surface = self.board.usage.origin  # from the X-Agent-Handoff-Client header: ui, cli or api
        with self.lock:
            return self.board.accept_verdict(
                artifact_id, int(version), note=body.get("note", ""), event_id=event_id, surface=surface,
                superseded_by=body.get("superseded_by"), user_said=body.get("user_said"),
            )

    # ---- write handlers -------------------------------------------------------------------

    def _post_check_action(self, who, _query, body, attempt_id, index, action):
        who.require_user()
        event_id = _require_event_id(body)
        with self.lock:
            return self.board.update_machine_check(
                attempt_id, int(index), action, event_id=event_id,
                note=body.get("note", "") if action in ("accept", "approve") else "",
            )

    def _checkout_for_repo(self, board: Board, repo_id: str) -> str:
        conn = board.store.conn
        if conn.execute("SELECT 1 FROM repos WHERE repo_id = ?", (repo_id,)).fetchone() is None:
            raise InvalidInput(f"unknown repo_id: {repo_id}")
        for row in conn.execute("SELECT path FROM checkouts WHERE repo_id = ? ORDER BY checkout_id", (repo_id,)):
            if Path(row["path"]).is_dir():
                return row["path"]
        raise InvalidInput("no checkout of this repository exists on this machine")

    def _post_task(self, who, _query, body):
        who.require_user()
        event_id = _require_event_id(body)
        title = _require_title(body.get("title"))
        raw_repo_id = body.get("repo_id")
        raw_repo_path = body.get("repo_path")
        if raw_repo_id is not None and not isinstance(raw_repo_id, str):
            raise InvalidInput("repo_id must be text")
        if raw_repo_path is not None and not isinstance(raw_repo_path, str):
            raise InvalidInput("repo_path must be text")
        repo_id = raw_repo_id.strip() if isinstance(raw_repo_id, str) else ""
        repo_path = raw_repo_path.strip() if isinstance(raw_repo_path, str) else ""
        if bool(repo_id) == bool(repo_path):
            raise InvalidInput("provide exactly one of repo_id or repo_path")
        with self._repo_lock, self._operation_board() as board:
            if repo_id:
                target_path: Path | str = self._checkout_for_repo(board, repo_id)
            else:
                candidate = Path(repo_path).expanduser()
                try:
                    is_dir = candidate.is_dir()
                except (OSError, ValueError) as error:
                    raise InvalidInput("repo_path is not a valid directory path") from error
                if not is_dir:
                    raise InvalidInput(f"repo_path must be an existing directory: {repo_path}")
                target_path = candidate
            created = board.create_task(target_path, title, event_id=event_id)
        if self.workspace_opener is not None and body.get("open_workspace", True) is not False:
            repo_id = created["repo_id"]
            self._deferred.workspace = (self.workspace_opener, repo_id, self.board.usage.origin)
            created = {**created, "workspace": {"status": "opening", "repo_id": repo_id}}
        return created

    def _open_workspace_in_background(self, opener, repo_id, origin):
        request = object()
        with self._drain:
            stopping = self._stopping.is_set()
            if not stopping:
                self._waiting_workspaces[request] = repo_id
        if stopping:
            self._log(f"workspace open skipped for {repo_id}: service stopping")
            return

        def open_workspace():
            try:
                with self.host_lock, self._operation():
                    with self._drain:
                        if self._waiting_workspaces.pop(request, None) is None:
                            return
                    with self.board.usage.acting(*origin):
                        result = opener(repo_id)
                        if result.get("status") == "unavailable":
                            self._log(f"workspace open failed for {repo_id}: {result.get('code', 'unavailable')}")
            except ApiError as error:
                if error.code != "stopping":
                    self._log(f"workspace open failed for {repo_id}: {error.code}")
            except Exception as error:
                self._log(f"workspace open failed for {repo_id}: {type(error).__name__}")

        threading.Thread(target=open_workspace, name="agent-handoff-workspace", daemon=True).start()

    def _post_step(self, who, _query, body, task_id):
        who.require_user()
        event_id = _require_event_id(body)
        title = _require_title(body.get("title"))
        role = body.get("role")
        if not isinstance(role, str) or role not in ROLES:
            raise InvalidInput(f"role must be one of {ROLES}")
        acceptance = _parse_step_acceptance(body.get("acceptance"))
        with self.lock:
            resolved = self._resolve_acceptance(task_id, acceptance)
            return self.board.add_step(task_id, title, role, acceptance=resolved, event_id=event_id)

    def _resolve_acceptance(self, task_id, acceptance):
        """Turn approved-command keys into the argv the board will run; HTTP never carries a raw command."""
        resolved = []
        for item in acceptance:
            command_key = item.get("command")
            if command_key is not None:
                argv = self.board.resolve_repo_check(task_id, command_key)
                resolved.append({"text": item["text"], "check": "machine", "run": argv})
            else:
                resolved.append(item)
        return resolved

    def _post_step_update(self, who, _query, body, task_id, step_id):
        who.require_user()
        event_id = _require_event_id(body)
        title = _require_title(body["title"]) if body.get("title") is not None else None
        role = body.get("role")
        if role is not None and (not isinstance(role, str) or role not in ROLES):
            raise InvalidInput(f"role must be one of {ROLES}")
        with self.lock:
            acceptance = None
            if body.get("acceptance") is not None:
                acceptance = self._resolve_acceptance(task_id, _parse_step_acceptance(body["acceptance"]))
            self.board.update_step(task_id, step_id, title=title, role=role, acceptance=acceptance, event_id=event_id)
            return {"step_id": step_id, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_step_remove(self, who, _query, body, task_id, step_id):
        who.require_user()
        event_id = _require_event_id(body)
        reason = body.get("reason", "")
        if reason is not None and not isinstance(reason, str):
            raise InvalidInput("reason must be text")
        with self.lock:
            result = self.board.remove_step(task_id, step_id, reason=(reason or "")[:200], event_id=event_id)
            return {**result, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_step_move(self, who, _query, body, task_id, step_id):
        who.require_user()
        event_id = _require_event_id(body)
        direction = body.get("direction")
        if not isinstance(direction, str):
            raise InvalidInput("direction must be up or down")
        with self.lock:
            result = self.board.move_step(task_id, step_id, direction, event_id=event_id)
            return {**result, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_step_peer(self, who, _query, body, task_id, step_id):
        """Pair the step with another one, or with `with: null` undo it."""
        who.require_user()
        event_id = _require_event_id(body)
        other = body.get("with")
        if "with" not in body or not (other is None or isinstance(other, str)):
            raise InvalidInput("with must be a step id, or null to undo the pair")
        with self.lock:
            if other is None:
                result = self.board.unpair_step(task_id, step_id, event_id=event_id)
            else:
                result = self.board.pair_steps(task_id, step_id, other, event_id=event_id)
            return {**result, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_step_peer_allow(self, who, _query, body, task_id, step_id):
        who.require_user()
        event_id = _require_event_id(body)
        with self.lock:
            return self.board.allow_more_peer_messages(task_id, step_id, body.get("extra"), event_id=event_id)

    def _get_peer_messages(self, who, _query, _body, task_id):
        who.require_user()
        with self.lock:
            self.board.get_task(task_id)
            return {"messages": self.board.peer_messages(task_id)}

    def _post_task_rename(self, who, _query, body, task_id):
        who.require_user()
        event_id = _require_event_id(body)
        title = _require_title(body.get("title"))
        with self.lock:
            self.board.rename_task(task_id, title, event_id=event_id)
            return {"task_id": task_id, "title": title, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_task_close(self, who, _query, body, task_id):
        who.require_user()
        with self.lock:
            result = self.board.close_task(task_id, body.get("note"), event_id=body.get("event_id"))
            return {**result, "signals": self.board.card_signals(task_id)}

    def _get_lessons(self, who, query, _body):
        who.require_user()
        with self.lock:
            return {"lessons": self.board.list_lessons(_first(query, "repo"))}

    def _get_task_signals(self, who, _query, _body, task_id):
        who.require_user()
        with self.lock:
            return {"task_id": task_id, "signals": self.board.card_signals(task_id)}

    def _post_lesson(self, who, _query, body, task_id):
        who.require_user()
        event_id = _require_event_id(body)
        with self.lock:
            return self.board.draft_lesson(
                task_id, body.get("summary"), body.get("signal"), role=body.get("role"),
                days=body.get("days", DEFAULT_DAYS), event_id=event_id)

    def _post_lesson_decision(self, who, _query, body, lesson_id, action):
        who.require_user()
        event_id = _require_event_id(body)
        _actor, surface = self.board.usage.origin
        with self.lock:
            return self.board.decide_lesson(
                lesson_id, action, surface=surface, user_said=body.get("user_said"), event_id=event_id)

    def _post_task_reopen(self, who, _query, body, task_id):
        who.require_user()
        with self.lock:
            result = self.board.reopen_task(task_id, event_id=body.get("event_id"))
        if self.auto_dispatch:
            self._dispatch_after_response()
        return result

    def _post_step_done(self, who, _query, body, task_id, step_id):
        who.require_user()
        event_id = _require_event_id(body)
        raw_note = body.get("note", "")
        if raw_note is None:
            raw_note = ""
        if not isinstance(raw_note, str):
            raise InvalidInput("note must be text")
        note = raw_note.strip()
        if len(note) > 500:
            raise InvalidInput("note must be at most 500 characters")
        with self.lock:
            result = self.board.complete_user_step(
                task_id, step_id, created_by="user", note=note, event_id=event_id
            )
            return {**result, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_comment(self, who, _query, body, task_id):
        who.require_task(task_id)
        if not who.is_user and who.scope not in ("comment", "write"):
            raise Forbidden("this token is read-only")
        author = "user" if who.is_user else (who.label or "agent")
        kind = "user" if who.is_user else "agent"
        with self.lock:
            return self.board.add_comment(task_id, str(body.get("body", "")), author, kind, event_id=body.get("event_id"))

    def _post_decision(self, who, _query, body, task_id):
        who.require_user()
        raw_step_id = body.get("step_id")
        if raw_step_id is not None and (not isinstance(raw_step_id, str) or not raw_step_id.strip()):
            raise InvalidInput("step_id must be a non-empty string")
        step_id = raw_step_id.strip() if isinstance(raw_step_id, str) else None
        with self.lock:
            decision = self.board.record_decision(
                task_id, str(body.get("text", "")), created_by="user", event_id=body.get("event_id"),
                expected_revision=body.get("expected_revision"), viewed_artifacts=body.get("viewed_artifacts"),
                step_id=step_id,
            )
            return {**decision, "task_revision": self.board.get_task(task_id)["revision"]}

    def _post_dispatch(self, who, _query, body, task_id):
        who.require_user()
        event_id = body.get("event_id")
        if not event_id:
            raise InvalidInput("event_id is required: it is what makes a double click harmless")
        target = body.get("target") or {}
        if not isinstance(target, dict):
            raise InvalidInput("target must be an object")
        step_id = str(body.get("step_id", ""))
        inputs = _parse_dispatch_inputs(body.get("inputs"))
        exclusions = body.get("exclude", [])
        if not isinstance(exclusions, list):
            raise InvalidInput("exclude must be a list of repository-relative paths")
        waiting = time.monotonic()
        with self.lock:
            acquired = time.monotonic()
            step_role = self.board.step_role(task_id, step_id)
            if step_role == "user":
                raise InvalidInput("a user step cannot be dispatched to an agent")
            if has_capability(target.get("adapter"), "profiles"):
                target = self._profile_target(task_id, target)
            else:
                target.pop("exclude", None)
            isolation = parse_isolated(target["session_ref"]) if has_capability(target.get("adapter"), "profiles") else None
            working_tree = isolation is not None and isolation.base == "working_tree"
            if exclusions:
                if not working_tree:
                    raise InvalidInput("exclude requires working_tree isolation")
                target["exclude"] = snapshot_exclusions(isolation.repo_path, exclusions)
            resolved = time.monotonic()
            if inputs is None:
                inputs = self.board.default_dispatch_inputs(task_id, step_role=step_role)
            if not self.board.event_recorded(event_id):  # a repeated click gets its first answer, whatever changed
                if isolation is not None and isolation.base == "head_with_diffs":
                    self._require_diff_input(inputs)
                if target.get("tier"):
                    self._require_offered_model(target, step_role)
            result = self.board.decide_and_dispatch(
                task_id, step_id, str(body.get("text", "")), target, event_id=event_id,
                inputs=inputs, created_by="user", expected_revision=body.get("expected_revision"),
                viewed_artifacts=body.get("viewed_artifacts"),
            )
            latest = latest_intent_attempt(self.board.store.conn, result["intent_key"])
            worktree = None
            if latest is not None:
                attempt_id, state = latest["attempt_id"], latest["state"]
                if state in ("cancelled", "failed"):
                    raise ApiError(
                        409, "resend_required",
                        f"The latest attempt {attempt_id} is {state}. To start a new attempt, run "
                        f"agent-handoff board resend --attempt {attempt_id}.",
                        {"attempt_id": attempt_id, "state": state, "intent_key": result["intent_key"]},
                    )
                result["attempt_ids"] = [attempt_id]
                worktree = worktree_info(self.board.store.conn, attempt_id, state) if working_tree else None
            timings = {"request_lock": acquired - waiting, "target_resolution": resolved - acquired,
                       "save_request": time.monotonic() - resolved}
            attempt_ids = result["attempt_ids"]
            for stage, elapsed in timings.items():
                self.board._usage("dispatch_timing", task_id, step_id=step_id,
                                  attempt_id=attempt_ids[0] if attempt_ids else None, outcome=stage,
                                  duration_ms=int(elapsed * 1000))
        if working_tree:
            if worktree is not None:
                untracked = worktree.get("untracked")
                result["untracked"] = ({"source": "unavailable"} if untracked is None
                                       else {**untracked, "source": "snapshot"})
            else:
                # Delivery creates the worktree after this response. The attempt shows the actual inventory.
                try:
                    preview = preview_untracked(isolation.repo_path, target.get("exclude", []))
                    result["untracked"] = {**preview, "source": "preview"}
                except GitError:
                    result["untracked"] = {"source": "unavailable"}
        if self.auto_dispatch:
            self._dispatch_after_response()
        return result

    def _require_diff_input(self, inputs: list[dict]) -> None:
        """Refuse a copy built from diffs when no input is one. An input given by name may still turn out to be a diff."""
        if any("artifact_id" not in ref or self.board.artifact_kind(ref["artifact_id"]) == "diff" for ref in inputs):
            return
        raise ApiError(400, "no_diff_inputs",
                       "head_with_diffs needs at least one diff input: add --input <diff artifact>, "
                       "or choose head or working_tree isolation")

    def _require_offered_model(self, target: dict, step_role: str | None) -> None:
        """Refuse a tier when every account it could run on is known to offer none of its models.

        Only catalogs already read are used. An account whose catalog is not known yet is left to the send itself."""
        if self._agent_registry is None or not hasattr(self._quota_reader, "known_catalog"):
            return
        name = target["expect"]["agent"]
        if is_pool_ref(name):
            profiles = [p for p in self._agent_registry.pool_members(name[len("pool:"):]) if p.enabled]
        else:
            profiles = [self._agent_registry.get(name)]
        tier = None if target["tier"] == "auto" else target["tier"]
        missing: list[str] = []
        for profile in profiles:
            command = quota_command_of(profile)
            catalog = self._quota_reader.known_catalog(command) if command else None
            config = RouterConfig(profile.model_tiers, profile.role_tiers)
            if only := target.get("model"):
                if not catalog:
                    return  # the account may offer it: the send itself finds out
                try:
                    config = keep_only(config, only, catalog)
                except NoModelAvailable:
                    missing.append(only)
                    continue
            tried = models_not_offered(config, step_role, tier, catalog)
            if not tried:
                return
            missing.extend(tried)
        if missing:
            raise ApiError(400, "no_model_available",
                           f"{name} offers none of the models listed for this tier "
                           f"({', '.join(dict.fromkeys(missing))}); choose another agent or tier, "
                           "or check model_tiers for this profile")

    def _profile_target(self, task_id: str, target: dict) -> dict:
        """Turn "this agent profile, this worktree mode" from the card into the target string the transport reads.

        The user picks the mode and the board picks the folder: the browser never names a path, and `expect` is set
        here, not taken from the request."""
        profile = str(target.get("session_ref") or "")
        if not profile or "@" in profile:
            raise InvalidInput("session_ref must be an agent profile name")
        mode = target.get("isolation")
        if mode not in ISOLATION_SELECTORS:
            raise InvalidInput(f"isolation must be one of {sorted(ISOLATION_SELECTORS)}")
        checkout = self.board.repo_checkout_path(task_id)
        if checkout is None:
            raise InvalidInput("no checkout of this repository exists on this machine")
        adapter = target["adapter"]
        tier = target.get("tier")
        if is_pool_ref(profile):
            members = self._agent_registry.pool_members(profile[len("pool:"):]) if self._agent_registry else []
            if not members:
                raise InvalidInput(f"no agent profile belongs to {profile!r}")
            adapter = adapter_for_profile(members[0])
            lists_tiers = any(m.model_tiers for m in members)
        else:
            loaded = self._agent_registry.get(profile) if self._agent_registry is not None else None
            if loaded is not None:
                adapter = adapter_for_profile(loaded)
            lists_tiers = loaded is not None and bool(loaded.model_tiers)
        chosen = {
            "adapter": adapter,
            "session_ref": f"{profile}@{ISOLATION_SELECTORS[mode]}{checkout}",
            "expect": {"agent": profile},
        }
        if tier is None and lists_tiers:
            tier = "auto"  # a profile that lists models by tier is always routed, unless the card says otherwise
        if tier is not None:
            if tier not in MODEL_TIERS:
                raise InvalidInput(f"tier must be one of {sorted(MODEL_TIERS)}")
            if not lists_tiers:
                raise InvalidInput("this agent lists no models by tier")
            chosen["tier"] = tier
        if target.get("model") is not None:
            if not lists_tiers:
                raise InvalidInput("this agent runs one fixed model; choose an agent that lists models by tier")
            chosen["model"] = target["model"]
        return chosen

    def _require_attempt_writer(self, who, attempt_id: str) -> str:
        """The card of the attempt, if this caller may write for it: the user, or the write token made for that attempt."""
        with self.lock:
            task_id = self.board.attempt_context(attempt_id)["task_id"]
        who.require_task(task_id)
        if not who.is_user and (who.scope != "write" or who.attempt_id != attempt_id):
            raise Forbidden("this token may not write for that attempt")
        return task_id

    def _post_attempt_artifact(self, who, _query, body, attempt_id):
        """An agent adds a file to its card. The content travels as base64 in JSON, and the name is reduced to a
        plain file name, so a token never chooses where anything is written."""
        task_id = self._require_attempt_writer(who, attempt_id)
        name = Path(str(body.get("name") or "")).name
        if not name or name in (".", ".."):
            raise InvalidInput("name must be a file name")
        try:
            content = base64.b64decode(str(body.get("content_b64") or ""), validate=True)
        except (ValueError, TypeError) as error:
            raise InvalidInput("content_b64 must be base64") from error
        if not content:
            raise InvalidInput("content must not be empty")
        if len(content) > REMOTE_ARTIFACT_MAX_BYTES:
            raise InvalidInput(f"content is larger than the {REMOTE_ARTIFACT_MAX_BYTES} byte limit for this route")
        with self.lock:
            scratch = self.board.store.tmp_dir / f"remote-{secrets.token_hex(8)}-{name}"
            scratch.write_bytes(content)
            try:
                return self.board.add_artifact(task_id, scratch, str(body.get("kind") or ""), name=name,
                                               created_by=who.label or "user", event_id=body.get("event_id"),
                                               attempt_id=attempt_id)
            finally:
                scratch.unlink(missing_ok=True)

    def _post_attempt_complete(self, who, _query, body, attempt_id):
        self._require_attempt_writer(who, attempt_id)
        outcome = body.get("outcome")
        if outcome not in ("succeeded", "failed"):
            raise InvalidInput("outcome must be succeeded or failed")
        evidence = {"via": "http", "by": who.label or "user"}
        if body.get("note"):
            evidence["note"] = str(body["note"])[:500]
        # A quick agent can finish before its own receipt arrives. Wait for its
        # state to change, independently of the rest of the host pass.
        def delivery_recorded():
            view = self.board.get_attempt(attempt_id)
            return (view["state"] != "claimed" or self._delivery_owner is None
                    or view["claimed_by"] != self._delivery_owner)

        with self._delivery_progress:
            self._delivery_progress.wait_for(delivery_recorded)
            # Reconciliation can run in parallel. Record the report before it can update the claim we read.
            with self._write_lock:
                if outcome == "succeeded" and self.board.get_attempt(attempt_id)["state"] == "claimed":
                    self.board.transition_attempt(
                        attempt_id, "running", {"via": "completion_report"}, expected_state="claimed"
                    )
                return self.board.complete_attempt(attempt_id, outcome, evidence)

    def _post_unblock(self, who, _query, body, name):
        who.require_user()
        if self._agent_registry is None:
            raise ApiError(409, "no_registry", "no agent registry is configured")
        model = body.get("model") if isinstance(body, dict) else None
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise InvalidInput("model must be a non-empty string")
        with self._registry_lock:
            self._agent_registry.clear_blocked(name, model=model)
            self._unblock_versions[name] = self._unblock_versions.get(name, 0) + 1
        return {"agent": name, "unblocked": True}

    def _post_resend(self, who, _query, body, intent_key):
        who.require_user()
        with self.lock:
            result = self.board.resend(
                intent_key, created_by="user", confirm_unknown=bool(body.get("confirm_unknown")),
                event_id=body.get("event_id"),
            )
        if self.auto_dispatch:
            self._dispatch_after_response()
        return result

    def _post_resend_attempt(self, who, _query, body, attempt_id):
        who.require_user()
        with self.lock:
            result = self.board.resend_attempt(attempt_id, event_id=body.get("event_id"))
        if self.auto_dispatch:
            self._dispatch_after_response()
        return result

    def _post_accept_result(self, who, _query, body, attempt_id):
        who.require_user()
        event_id = _require_event_id(body)
        with self._host_action_board() as board:
            result = board.accept_result(
                attempt_id, note=body.get("note", ""), event_id=event_id,
                keep_worktree=body.get("keep_worktree", False),
            )
            if self._dispatcher_factory is not None:
                dispatcher = self._new_dispatcher(board)
                result["worktree"] = dispatcher.settle_accepted_result(result["attempt_id"])
        if self.auto_dispatch:
            self._dispatch_after_response()
        return result

    def _post_keep_open(self, who, _query, _body, attempt_id):
        who.require_user()
        with self.host_lock, self.lock:
            return self.board.request_keep_open(attempt_id)

    def _post_keep_open_undo(self, who, _query, _body, attempt_id):
        who.require_user()
        with self.host_lock, self.lock:
            return self.board.cancel_keep_open(attempt_id)

    def _post_close_session(self, who, _query, _body, attempt_id):
        who.require_user()
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no transport is configured")
        with self._host_action_board() as board:
            return self._dispatcher_factory(board).close_session(attempt_id)

    def _worktree_manager(self, board: Board):
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no worktree manager is configured")
        manager = self._dispatcher_factory(board).worktrees
        if manager is None:
            raise ApiError(409, "no_worktrees", "this service does not manage worktrees")
        return manager

    def _post_worktree_keep(self, who, _query, _body, attempt_id):
        who.require_user()
        with self.host_lock, self._operation_board() as board:
            row = self._worktree_manager(board).keep(attempt_id)
            return {"state": row["state"], "name": row["name"]}

    def _post_worktree_unkeep(self, who, _query, _body, attempt_id):
        who.require_user()
        with self.host_lock, self._operation_board() as board:
            row = self._worktree_manager(board).unkeep(attempt_id)
            return {"state": row["state"], "name": row["name"]}

    def _post_abandon(self, who, _query, _body, attempt_id):
        who.require_user()
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no transport is configured")
        with self.lock:
            view = self.board.get_attempt(attempt_id)
            if view["state"] == "queued":
                done = self.board.withdraw_attempt(attempt_id)
                return {"attempt_id": done["attempt_id"], "state": done["state"]}
            if view["state"] == "claimed" or not view["stalled"]:
                raise NotStalled("only a queued or stalled attempt can be abandoned")
        with self._host_action_board() as board:
            done = self._dispatcher_factory(board).abandon_stalled(attempt_id)
            return {"attempt_id": done["attempt_id"], "state": done["state"]}

    def _post_attempt_reply(self, who, _query, body, attempt_id):
        who.require_user()
        event_id = _require_event_id(body)
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no transport is configured")
        with self._host_action_board() as board:
            return self._dispatcher_factory(board).reply_to_attempt(
                attempt_id, body.get("message_id"), body.get("body"), event_id=event_id
            )

    def _post_peer_message(self, who, _query, body, attempt_id):
        """An agent writes to the agent on the other step of its pair. Only that attempt's own token may: a message
        shown as coming from a step must have been written by the agent working on it."""
        self._require_attempt_writer(who, attempt_id)
        if who.is_user:
            raise Forbidden("only the agent working on a step can message its peer; reply to the agent instead")
        event_id = _require_event_id(body)
        with self.lock:
            result = self.board.add_peer_message(attempt_id, body.get("body"), event_id=event_id)
        if self._dispatcher_factory is not None:
            self._deferred.peer_messages = True
        return result

    def _post_worktree_remove(self, who, _query, body, attempt_id):
        who.require_user()
        discard_ignored = body.get("discard_ignored", False)
        if not isinstance(discard_ignored, bool):
            raise InvalidInput("discard_ignored must be true or false")
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no worktree manager is configured")
        with self._host_action_board() as board:
            row = self._worktree_manager(board).remove(
                attempt_id, force=True, discard_ignored=discard_ignored,
            )  # the user's own Remove button
            return {"state": row["state"], "name": row["name"]}

    def _post_dispatch_run(self, who, _query, _body):
        who.require_user()
        return {"handled": self._run_dispatcher()}

    def _run_dispatcher(self, *, recovery_only=False) -> list[dict]:
        if self._dispatcher_factory is None:
            raise ApiError(409, "no_dispatcher", "no transport is configured for sending")
        with self._dispatch_pass_lock:
            if self._stopping.is_set():
                return []
            with self._operation_board() as board:
                # Factory setup belongs to the serialized host path as well.
                with self.host_lock:
                    if self._stopping.is_set():
                        return []
                    dispatcher = self._new_dispatcher(board)
                    if self._recover_pending and board.dispatch_enabled():
                        dispatcher.recover(lease_seconds=0)
                        with self.lock:
                            self._recover_pending = False
                if recovery_only:
                    return []
                reader = self._codex_quota_reader
                handled = []
                while not self._stopping.is_set():
                    needs_read = reader is not None and dispatcher.quota_read_needed()
                    reading = dispatcher.read_quota(reader) if needs_read else None
                    with self.host_lock:
                        if self._stopping.is_set():
                            break
                        with self._delivery_progress:
                            self._delivery_owner = dispatcher.worker_id
                        try:
                            view = dispatcher.run_once(reading) if needs_read else dispatcher.run_once()
                        finally:
                            with self._delivery_progress:
                                self._delivery_owner = None
                                self._delivery_progress.notify_all()
                    if view is None:
                        break
                    handled.append({"attempt_id": view["attempt_id"], "state": view["state"]})
                return handled

    def _dispatch_in_background(self, *, recovery_only=False) -> None:
        if self._dispatcher_factory is not None and not self._stopping.is_set():
            def dispatch():
                try:
                    if recovery_only:
                        self._run_dispatcher(recovery_only=True)
                    else:
                        self._run_dispatcher()
                except ApiError as error:
                    if error.code != "stopping":
                        self._log(f"dispatch failed: {error.code}")
                except Exception as error:
                    self._log(f"dispatch failed: {type(error).__name__}")

            threading.Thread(target=dispatch, name="agent-handoff-dispatch", daemon=True).start()

    def _deliver_peer_messages(self) -> None:
        """Send a new message at once. The collect pass sends whatever this leaves waiting."""
        try:
            with self._host_action_board() as board:
                self._new_dispatcher(board).deliver_peer_messages()
        except ApiError as error:
            if error.code != "stopping":
                self._log(f"peer delivery failed: {error.code}")
        except Exception as error:  # noqa: BLE001 - the message is stored; the next pass tries again
            self._log(f"peer delivery failed: {type(error).__name__}")

    def _dispatch_after_response(self) -> None:
        """Start deferred dispatch after the queueing request has recorded and sent its response."""
        self._deferred.pending = True

    def _start_deferred_actions(self) -> None:
        workspace = getattr(self._deferred, "workspace", None)
        if workspace is not None:
            self._deferred.workspace = None
            self._open_workspace_in_background(*workspace)
        if getattr(self._deferred, "peer_messages", False):
            self._deferred.peer_messages = False
            threading.Thread(target=self._deliver_peer_messages, name="agent-handoff-peer", daemon=True).start()
        if getattr(self._deferred, "pending", False):
            self._deferred.pending = False
            self._dispatch_in_background()

    # ---- request handling -----------------------------------------------------------------

    def _authenticate(self, token: str | None) -> Principal:
        if not token:
            raise ApiError(401, "unauthorized", "missing token")
        if hmac.compare_digest(token, self.user_token):
            return Principal("user")
        with self.lock:
            capability = self.board.verify_capability(token)
        if capability is None:
            raise ApiError(401, "unauthorized", "unknown or expired token")
        return Principal("capability", capability["task_id"], capability["scope"], capability["label"],
                         capability["attempt_id"])

    def _make_handler(self):
        service = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "agent-handoff"
            sys_version = ""

            def log_message(self, format, *args):  # noqa: A002 - signature fixed by the base class
                service._log(f"{self.command} {urlparse(self.path).path} -> {args[1] if len(args) > 1 else '-'}")

            # -- helpers
            def _send(self, status: int, payload: bytes, content_type: str, extra: dict | None = None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)

            def _json(self, status: int, body: dict, extra: dict | None = None):
                self._send(status, json.dumps(body).encode("utf-8"), "application/json", extra)

            def _fail(self, status: int, code: str, message: str, data: dict | None = None):
                self._record_error(status, code)
                error = {"code": code, "message": message}
                if data:
                    error["data"] = data
                self._json(status, {"ok": False, "error": error})

            def _check_host_and_origin(self) -> None:
                host = self.headers.get("Host", "")
                if host not in (f"127.0.0.1:{service.port}", f"localhost:{service.port}"):
                    raise ApiError(421, "bad_host", "unexpected Host header")
                origin = self.headers.get("Origin")
                if origin is not None and origin not in (f"http://127.0.0.1:{service.port}", f"http://localhost:{service.port}"):
                    raise ApiError(403, "bad_origin", "cross-site requests are refused")

            def _discard_body(self, length: int) -> None:
                """Read and drop a refused body, so the caller gets the reason instead of a broken connection."""
                left = min(length, DISCARD_BODY_MAX_BYTES)
                while left > 0:
                    chunk = self.rfile.read(min(left, 64 * 1024))
                    if not chunk:
                        return
                    left -= len(chunk)

            def _read_json(self, limit: int = MAX_BODY_BYTES) -> dict:
                if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                    raise ApiError(415, "unsupported_media_type", "send application/json")
                length = int(self.headers.get("Content-Length") or 0)
                if length > limit:
                    self._discard_body(length)
                    raise ApiError(413, "too_large", f"request body is larger than the {limit} byte limit")
                try:
                    data = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError as error:
                    raise ApiError(400, "bad_json", "body is not valid JSON") from error
                if not isinstance(data, dict):
                    raise ApiError(400, "bad_json", "body must be a JSON object")
                return data

            # -- dispatch
            def _handle(self, method: str):
                try:
                    with service._operation():
                        self._handle_accepted(method)
                except ApiError as error:
                    self._json(error.status, {"ok": False, "error": {"code": error.code, "message": error.message}})

            def _handle_accepted(self, method: str):
                self._principal = None
                try:
                    self._check_host_and_origin()
                    parsed = urlparse(self.path)
                    if method == "GET" and parsed.path in ("/", "/index.html", "/quota", "/quota/", "/app.js", "/style.css"):
                        return self._static(parsed.path)
                    if not parsed.path.startswith("/api/"):
                        raise ApiError(404, "not_found", "no such path")
                    for route_method, pattern, handler in service._routes():
                        match = re.match(pattern, parsed.path)
                        if match and route_method == method:
                            who = service._authenticate(self.headers.get("X-Agent-Handoff-Token"))
                            self._principal = who
                            limit = artifact_body_limit() if handler == service._post_attempt_artifact else MAX_BODY_BYTES
                            body = self._read_json(limit) if method == "POST" else {}
                            if service._stopping.is_set():
                                raise ApiError(503, "stopping", "the board service is stopping")
                            actor, surface = _usage_origin(who, self.headers.get("X-Agent-Handoff-Client"))
                            started = time.monotonic()
                            service._deferred.pending = False
                            service._deferred.workspace = None
                            service._deferred.peer_messages = False
                            with service.board.usage.acting(actor, surface):
                                result = handler(who, parse_qs(parsed.query), body, *match.groups())
                                if method == "POST" and (
                                    handler != service._post_session_cleanup
                                    or any(row["action"] != "leave" for row in result["sessions"])
                                ):
                                    self._record_action(handler, parsed.path, result, started)
                            if isinstance(result, _Raw):
                                return self._send(200, result.data, result.content_type, {"Content-Disposition": result.disposition})
                            try:
                                return self._json(200, {"ok": True, "result": result})
                            finally:
                                service._start_deferred_actions()
                    raise ApiError(404, "not_found", "no such endpoint")
                except ApiError as error:
                    self._fail(error.status, error.code, error.message, error.data)
                except Forbidden as error:
                    self._fail(403, error.code, error.message)
                except NotFound as error:
                    self._fail(404, error.code, error.message)
                except (RevisionConflict, InputChanged) as error:
                    detail = dict(error.data)
                    if isinstance(error, RevisionConflict):
                        with service.lock:
                            task_id = re.search(r"/api/tasks/([^/]+)/", self.path)
                            if task_id:
                                detail["task"] = views.card_detail(service.board, task_id.group(1))["task"]
                    self._fail(409, error.code, error.message, detail)
                except (ArtifactMissing, ChecksumMismatch, AlreadyReplied, CheckoutNotClean, DiffDoesNotApply) as error:
                    self._fail(409, error.code, error.message)
                except BoardError as error:
                    self._fail(400, error.code, error.message)
                except Exception:  # noqa: BLE001 - never leak internals to the client
                    service._log(f"{method} {urlparse(self.path).path} -> internal error")
                    self._fail(500, "internal_error", "internal error")

            def _record_action(self, handler, path, result, started):
                try:
                    waiting = time.monotonic()
                    with service.lock:
                        acquired = time.monotonic()
                        name = handler.__name__.removeprefix("_post_")
                        detail = {"handler_ms": int((waiting - started) * 1000),
                                  "log_lock_ms": int((acquired - waiting) * 1000)}
                        context = _usage_context(service.board, path, result)
                        if name == "dispatch" and result["attempt_ids"]:
                            context["attempt_id"] = result["attempt_ids"][0]
                        service.board.usage.record("action", **context, outcome=name, detail=detail,
                                                   duration_ms=int((time.monotonic() - started) * 1000))
                except Exception:  # noqa: BLE001 - telemetry must not alter a committed response
                    pass

            def _record_error(self, status: int, code: str) -> None:
                who = getattr(self, "_principal", None)
                if self.command != "POST" or who is None or status == 401:
                    return
                try:
                    actor, surface = _usage_origin(who, self.headers.get("X-Agent-Handoff-Client"))
                    with service.lock:
                        context = _usage_context(service.board, urlparse(self.path).path)
                        service.board.usage.record("api_error", **context, actor=actor, surface=surface,
                                                   outcome=code, detail={"status": status, **_raised_at()})
                except Exception:  # noqa: BLE001 - telemetry must not mask the original error
                    pass

            def _static(self, path: str):
                name = "index.html" if path in ("/", "/index.html", "/quota", "/quota/") else path.lstrip("/")
                file = WEB_DIR / name
                if not file.is_file():
                    raise ApiError(404, "not_found", "page is not installed")
                extra = {"Content-Security-Policy": HTML_CSP} if name == "index.html" else {}
                self._send(200, file.read_bytes(), STATIC_TYPES[name], extra)

            def do_GET(self):  # noqa: N802
                self._handle("GET")

            def do_POST(self):  # noqa: N802
                self._handle("POST")

            def do_OPTIONS(self):  # noqa: N802 - no CORS: preflights are refused
                self._fail(405, "method_not_allowed", "no cross-origin access")

            do_PUT = do_DELETE = do_PATCH = do_OPTIONS  # noqa: N815

        return Handler


def _usage_origin(who, client: str | None) -> tuple[str, str]:
    """Who acted and through what: a page click, a coordinator command, or an agent report."""
    surface = client if client in ("ui", "cli") else "api"
    if who is not None and not who.is_user:
        return "agent", surface
    return ("coordinator" if surface == "cli" else "user"), surface


def _path_id(path: str, kind: str) -> str | None:
    found = re.match(rf"^/api/{kind}/([^/]+)", path)
    return found.group(1) if found else None


def _usage_context(board, path: str, result=None) -> dict:
    result = result if isinstance(result, dict) else {}
    conn = board.store.conn
    task_id = result.get("task_id") or _path_id(path, "tasks")
    attempt_id = _path_id(path, "attempts")
    artifact_id = _path_id(path, "artifacts")
    if task_id is None and attempt_id:
        row = conn.execute(
            "SELECT i.task_id FROM attempts a JOIN dispatch_intents i ON a.intent_key = i.intent_key"
            " WHERE a.attempt_id = ?", (attempt_id,),
        ).fetchone()
        task_id = row["task_id"] if row else None
    if task_id is None and artifact_id:
        row = conn.execute("SELECT task_id FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        task_id = row["task_id"] if row else None
    row = conn.execute("SELECT repo_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone() if task_id else None
    return {"task_id": task_id if row else None, "repo_id": row["repo_id"] if row else None,
            "attempt_id": attempt_id if row else None}


class _Raw:
    def __init__(self, data: bytes, content_type: str, disposition: str):
        self.data, self.content_type, self.disposition = data, content_type, disposition


def _first(query: dict, key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _require_event_id(body: dict) -> str:
    event_id = body.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise InvalidInput("event_id is required: it is what makes a double click harmless")
    return event_id


def _require_title(raw: object) -> str:
    if not isinstance(raw, str):
        raise InvalidInput("title must be text")
    title = raw.strip()
    if not title or len(title) > 200:
        raise InvalidInput("title must be 1 to 200 characters")
    return title


def _parse_step_acceptance(raw: object) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("acceptance must be a list")
    if len(raw) > 10:
        raise InvalidInput("at most 10 acceptance items are allowed")
    items = []
    for item in raw:
        if not isinstance(item, dict):
            raise InvalidInput("each acceptance item must be an object")
        if item.get("run") is not None or item.get("timeout_s") is not None:
            raise InvalidInput("acceptance items cannot set 'run' from the HTTP API")
        text = item.get("text")
        check = item.get("check")
        if not isinstance(text, str) or not text.strip():
            raise InvalidInput("each acceptance item needs a non-empty 'text'")
        if not isinstance(check, str) or check not in ACCEPTANCE_CHECKS:
            raise InvalidInput(f"acceptance 'check' must be one of {ACCEPTANCE_CHECKS}")
        entry = {"text": text.strip(), "check": check}
        command = item.get("command")
        if command is not None:
            if check != "machine":
                raise InvalidInput("only a machine criterion can name an approved check command")
            if not isinstance(command, str) or not command.strip():
                raise InvalidInput("'command' must be a non-empty check key")
            entry["command"] = command.strip()
        items.append(entry)
    return items


def _parse_dispatch_inputs(raw: object) -> list[dict] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise InvalidInput("inputs must be a list of artifact references")
    cleaned: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            raise InvalidInput("each input must be an object")
        if "artifact_id" in item:
            artifact_id = item.get("artifact_id")
            version = item.get("version")
            if not isinstance(artifact_id, str) or not artifact_id.strip():
                raise InvalidInput("input artifact_id must be a non-empty string")
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                raise InvalidInput("input version must be a positive integer")
            cleaned.append({"artifact_id": artifact_id, "version": version})
        elif "artifact_name" in item:
            name = item.get("artifact_name")
            if not isinstance(name, str) or not name.strip():
                raise InvalidInput("input artifact_name must be a non-empty string")
            cleaned.append({"artifact_name": name})
        else:
            raise InvalidInput("each input needs 'artifact_id'+'version' or 'artifact_name'")
    return cleaned


# What the card's worktree choice means to the orchestration transport (see worktree_manager.parse_isolated).
REMOTE_ARTIFACT_MAX_BYTES = 32 * 1024 * 1024  # an agent's file over HTTP; the CLI path allows more


def artifact_body_limit() -> int:
    """The request size that carries a file of the largest allowed size as base64."""
    return (REMOTE_ARTIFACT_MAX_BYTES + 2) // 3 * 4 + ARTIFACT_BODY_OVERHEAD_BYTES


def _raised_at() -> dict:
    """Where the exception being handled was raised, as module, function and line of this package.

    The usage log must not hold message text, which can quote names or paths. The place identifies the check instead."""
    place: dict = {}
    trace = sys.exc_info()[2]
    while trace is not None:
        code = trace.tb_frame.f_code
        if Path(code.co_filename).parent == PACKAGE_DIR:
            place = {"module": Path(code.co_filename).stem[:32], "function": code.co_name[:32], "line": trace.tb_lineno}
        trace = trace.tb_next
    return place


MODEL_TIERS = {"auto", "strong", "balanced", "fast"}
ISOLATION_SELECTORS = {
    "none": "path:",
    "head": "isolated:",
    "working_tree": "isolated-wt:",
    "head_with_diffs": "isolated-diff:",
}


def profile_targets(registry, quota=None, *, orca_available: bool = True) -> list[dict]:
    """Every agent profile as a send target. Profiles that cannot be used right now stay in the list with the
    reason, so the user sees why an agent is missing instead of wondering."""
    from .errors import TransportError

    targets = []
    for profile in registry.list():
        paused = registry.active_blocks(profile.name)
        model = profile.model
        try:
            _, model = registry.usable_model(profile.name)
            usable, note = True, ""
            if paused and model:
                note = f"paused: {', '.join(m for m in paused if m != '*')}; this send will use {model}"
        except TransportError as error:
            usable = False
            note = f"expired on {profile.expires_on}" if error.code == "agent_expired" else (
                "disabled" if error.code == "agent_disabled" else str(error))
        detail = " · ".join(part for part in (profile.agent_cli, model, profile.account) if part)
        targets.append({
            "adapter": adapter_for_profile(profile), "session_ref": profile.name, "kind": "profile", "name": profile.name,
            "tiers": bool(profile.model_tiers), "models": _listed_models([profile]), "quota": _quota_summary(profile, quota),
            "label": f"{profile.name} · {detail}", "agent": profile.agent_cli, "worktree_label": "new session",
            "model": model, "usable": usable, "paused": bool(paused), "note": note, "expect": {"agent": profile.name},
            "suggested_for": [] if profile.pool else list(profile.suggest_for),  # its pool is suggested instead
        })
    for pool in sorted({p.pool for p in registry.list() if p.pool}):
        targets.append(_pool_target(registry, pool, quota))
    for target in targets:
        if target["adapter"] == "subprocess":
            target["label"] += " · headless"
        elif not orca_available and has_capability(target["adapter"], "workspace"):
            target.update(usable=False, note="Orca is not running")
    return targets


def _listed_models(profiles) -> list[str]:
    """Every model these profiles list by tier, once each, in the order they are listed."""
    return list(dict.fromkeys(m for p in profiles for ranks in p.model_tiers.values() for rank in ranks for m in rank))


def _pool_target(registry, pool: str, reader) -> dict:
    """One target standing for every account of a pool; the account is chosen when the work is sent."""
    from .errors import TransportError

    all_members = registry.pool_members(pool)
    members = [m for m in all_members if m.model_tiers]
    usable = []
    for member in members:
        try:
            registry.gate(member.name)
            usable.append(member)
        except TransportError:
            continue
    quota = [{**g, "name": f"{member.name} · {g['name']}"} for member in members for g in _quota_summary(member, reader)]
    ref = f"pool:{pool}"
    adapter = adapter_for_profile(all_members[0]) if all_members else "orca-orchestration"
    return {
        "adapter": adapter, "session_ref": ref, "kind": "profile", "name": ref, "tiers": True,
        "models": _listed_models(members),
        "quota": quota, "label": f"{pool} · best account for the task ({', '.join(m.name for m in members)})",
        "members": [m.name for m in members],
        "agent": members[0].agent_cli if members else "", "worktree_label": "new session", "model": None,
        "usable": bool(usable), "paused": False,
        "note": "" if usable else "no account of this pool can be used right now", "expect": {"agent": ref},
        "suggested_for": sorted({role for m in members for role in m.suggest_for}),
    }


def orca_sessions_provider() -> Callable[[], dict]:
    """The terminals Orca has open, for the sessions list. Orca not being reachable is an answer, not an error."""
    from .errors import TransportError
    from .orca_cli import OrcaCli

    def provide() -> dict:
        try:
            rows = OrcaCli().call("terminal", "list").get("terminals") or []
        except TransportError as error:
            return {"available": False, "note": f"Orca is not reachable ({error.code})", "sessions": []}
        return {"available": True, "note": "", "sessions": rows}

    return provide


def quota_overview(registry, reader, *, fresh: bool = False, now=None, registry_lock=None, codex_reader=None) -> dict:
    """Detailed remaining quota per configured account and model group, for the Quota drawer and /quota page."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from datetime import datetime, timezone

    from .agent_quota import group_headroom, window_left
    from .agents import BLOCK_ALL, quota_command_of
    from .errors import TransportError

    clock = getattr(reader, "_clock", None)
    moment = now or (clock() if callable(clock) else datetime.now(timezone.utc))
    if registry is None or reader is None:
        return {
            "available": False,
            "note": "No quota reader is configured.",
            "checked_at": moment.isoformat(),
            "accounts": [],
        }

    guard = registry_lock if registry_lock is not None else nullcontext()
    with guard:
        tracked = [(profile, cmd) for profile in registry.list() if (cmd := quota_command_of(profile))]

    commands = sorted({command for _, command in tracked})
    with ThreadPoolExecutor(max_workers=4) as pool:
        codex_result = pool.submit(codex_reader.read, fresh=fresh) if codex_reader is not None else None
        snapshots = dict(zip(commands, pool.map(lambda cmd: reader.read(cmd, fresh=fresh), commands)))
        codex_snapshot = codex_result.result() if codex_result is not None else None

    accounts = []
    with guard:
        grouped: dict[str, list] = {}
        for profile, command in tracked:
            grouped.setdefault(command, []).append(profile)

        for command, profiles in grouped.items():
            primary = next((p for p in profiles if p.name == command), profiles[0])
            ordered_profiles = [primary, *(p for p in profiles if p.name != primary.name)]
            paused = []
            notes = []
            usable_any = False
            for profile in ordered_profiles:
                active = registry.active_blocks(profile.name, now=moment)
                profile_paused = [
                    {
                        "profile": profile.name,
                        "target": key,
                        "label": "whole account" if key == BLOCK_ALL else key,
                        "cause": str(block.get("cause") or ""),
                        "at": block.get("at"),
                        "until": block.get("until"),
                    }
                    for key, block in sorted(active.items())
                ]
                paused.extend(profile_paused)
                try:
                    _, model = registry.usable_model(profile.name, today=moment.date(), now=moment)
                    usable_any = True
                    if profile_paused and model:
                        paused_names = ", ".join(p["label"] for p in profile_paused if p["target"] != BLOCK_ALL)
                        if paused_names:
                            note = f"paused: {paused_names}; fallback {model}"
                            notes.append(f"{profile.name}: {note}" if len(ordered_profiles) > 1 else note)
                except TransportError as error:
                    note = f"expired on {profile.expires_on}" if error.code == "agent_expired" else (
                        "disabled" if error.code == "agent_disabled" else str(error))
                    notes.append(f"{profile.name}: {note}" if len(ordered_profiles) > 1 else note)

            snapshot = snapshots.get(command)
            groups = []
            if snapshot is not None:
                for group in snapshot.groups:
                    five_started = bool(group.five_hour and group.five_hour.resets_at and moment < group.five_hour.resets_at)
                    week_started = bool(group.weekly and group.weekly.resets_at and moment < group.weekly.resets_at)
                    groups.append({
                        "name": group.name,
                        "models": list(group.models),
                        "headroom": round(group_headroom(group, moment) * 100),
                        "five_hour": {
                            "remaining": round(window_left(group.five_hour, moment) * 100),
                            "resets_at": group.five_hour.resets_at.isoformat() if five_started else None,
                            "started": five_started,
                        },
                        "weekly": {
                            "remaining": round(window_left(group.weekly, moment) * 100),
                            "resets_at": group.weekly.resets_at.isoformat() if week_started else None,
                            "started": week_started,
                        },
                    })

            pools = list(dict.fromkeys(p.pool for p in ordered_profiles if p.pool))
            account_label = next((p.account for p in ordered_profiles if p.account), "")
            accounts.append({
                "name": primary.name,
                "profiles": [p.name for p in ordered_profiles],
                "account": account_label,
                "pool": pools[0] if pools else None,
                "pools": pools,
                "command": command,
                "enabled": any(p.enabled for p in ordered_profiles),
                "usable": usable_any,
                "status_note": "; ".join(dict.fromkeys(notes)),
                "paused": paused,
                "reserve_five_hour": round(primary.reserve_five_hour * 100),
                "reserve_weekly": round(primary.reserve_weekly * 100),
                "read_at": snapshot.read_at.isoformat() if snapshot and snapshot.read_at else None,
                "error": reader.last_error(command) if snapshot is None else None,
                "groups": groups,
            })

    if codex_reader is not None:
        accounts.append(_codex_quota_account(codex_snapshot, codex_reader.last_error("codex")))

    return {
        "available": True,
        "note": "",
        "checked_at": moment.isoformat(),
        "accounts": accounts,
    }


def _codex_quota_account(snapshot, error) -> dict:
    def bucket(window):
        if window is None:
            return None
        return {
            "remaining": round(window.remaining * 100),
            "resets_at": window.resets_at.isoformat() if window.resets_at else None,
            "started": window.resets_at is not None,
        }

    return {
        "name": "Codex",
        "account": "Board host CLI",
        "command": "codex",
        "enabled": True,
        "observation_only": True,
        "read_at": snapshot.read_at.isoformat() if snapshot else None,
        "error": error if snapshot is None else None,
        "groups": [{
            "name": group.name,
            "five_hour": bucket(group.five_hour),
            "weekly": bucket(group.weekly),
        } for group in snapshot.groups] if snapshot else [],
    }


def _quota_summary(profile, reader) -> list[dict]:
    """What is left per model group of the profile's account, in whole percent, or [] when it cannot be read."""
    from .agent_quota import window_left
    from .agents import quota_command_of

    command = quota_command_of(profile) if reader is not None and profile.model_tiers else None
    snapshot = reader.peek(command) if command else None  # never make the page wait for `agy`
    if snapshot is None:
        return []
    now = reader.current_time()
    return [{
        "name": g.name,
        "weekly": round(window_left(g.weekly, now) * 100), "weekly_resets": g.weekly.resets_at.isoformat() if g.weekly and g.weekly.resets_at else None,
        "five_hour": round(window_left(g.five_hour, now) * 100), "five_hour_resets": g.five_hour.resets_at.isoformat() if g.five_hour and g.five_hour.resets_at else None,
    } for g in snapshot.groups]


def _repo_id_for_path(board: Board, raw_path: str) -> str | None:
    """Return the registered repo_id that `raw_path` belongs to, or None if unknown. Read-only."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    from . import repos

    candidate = Path(raw_path).expanduser()
    found = repos.find_checkout_containing(board.store, candidate)
    if found is not None:
        return found[0]
    if candidate.is_dir():
        common = repos._git(candidate, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common:
            marker = Path(common) / repos.MARKER_NAME
            if marker.is_file():
                marker_id = marker.read_text(encoding="utf-8").strip()
                if marker_id and board.store.conn.execute(
                    "SELECT 1 FROM repos WHERE repo_id = ?", (marker_id,)
                ).fetchone() is not None:
                    return marker_id
    return None


def orca_targets_provider(
    registry=None,
    quota=None,
    *,
    board: Board | None = None,
    repo_for_path: Callable[[str], str | None] | None = None,
    cli=None,
) -> TargetsProvider:
    """List live Claude and Codex terminals, and the configured agent profiles, as send targets.

    Each carries the `expect` facts the dispatcher will check. When `repo_for_path` (or `board`) is given,
    terminals inside a known repository checkout carry that `repo_id` (never the filesystem path)."""
    from .orca_cli import OrcaCli
    from .errors import TransportError

    resolver = repo_for_path or ((lambda p: _repo_id_for_path(board, p)) if board is not None else None)

    def provide() -> dict:
        orca_available = True
        try:
            rows = (cli or OrcaCli()).call("terminal", "list").get("terminals") or []
        except TransportError:
            orca_available = False
            rows = []
        targets = []
        for row in rows:
            identity = row.get("agentIdentity")
            if identity not in ("claude", "codex") or not row.get("writable"):
                continue
            raw_path = str(row.get("worktreePath") or "")
            worktree = Path(raw_path).name if raw_path else ""
            item = {
                "adapter": "orca-terminal",
                "session_ref": row["handle"],
                "label": f"{identity} · {worktree} · {str(row.get('title') or '')[:40]}",
                "agent": identity,
                "worktree_label": worktree,
                "expect": {
                    "agent": identity,
                    "worktree_id": str(row.get("worktreeId") or ""),
                    "host": str(row.get("executionHostId") or ""),
                    "incarnation": str(row.get("incarnationId") or ""),
                },
            }
            repo_id = resolver(raw_path) if (resolver is not None and raw_path) else None
            if repo_id:
                item["repo_id"] = repo_id
            targets.append(item)
        if registry is not None:
            targets += profile_targets(registry, quota=quota, orca_available=orca_available)
        return {"available": orca_available or bool(targets), "note": "", "targets": targets}

    return provide
