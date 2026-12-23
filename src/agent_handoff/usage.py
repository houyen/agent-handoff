"""Local usage log: what happened on the board, for measuring and improving it.

Only codes, ids and numbers are stored. Every value is checked against a narrow pattern, so prompt text, file paths
and tokens cannot land here even by mistake: a value that does not fit is dropped, not stored. Writing is best
effort: a failure is logged and never reaches the caller, so the log can never break a board action.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .store import Store, utc_now

EVENTS = frozenset({
    "task_created", "task_renamed", "step_added", "step_updated", "step_removed", "step_moved", "step_done",
    "model_route", "model_route_account", "model_quota_limit",
    "dispatch_submitted", "dispatch_timing", "attempt_state", "action", "api_error", "workspace_opened",
    "artifact_collision", "stall_flagged", "stall_cleared", "peer_message_stored",
    "peer_message_delivery",
})
ACTORS = frozenset({"user", "coordinator", "agent", "system"})
SURFACES = frozenset({"ui", "cli", "api", "system"})

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")  # T-12, AT-91, T-12.S3, a repo uuid
_ROLE = re.compile(r"^[a-z_]{1,24}$")
_CODE = re.compile(r"^[a-z0-9_.:-]{1,32}$")  # lowercase only: a mixed-case token never matches
_KEY = re.compile(r"^[a-z_]{1,32}$")
_MAX_DETAIL_KEYS = 12
_log = logging.getLogger("agent_handoff.usage")


def _id_or_none(value: object) -> str | None:
    if not isinstance(value, str) or not _ID.match(value):
        return None
    # A long run with both upper and lower case looks like a token; ids are short or all lowercase (a uuid).
    if len(value) >= 32 and any(c.isupper() for c in value) and any(c.islower() for c in value):
        return None
    return value


def _clean_detail(detail: object) -> dict:
    clean: dict = {}
    if not isinstance(detail, dict):
        return clean
    for key, value in detail.items():
        if len(clean) >= _MAX_DETAIL_KEYS or not isinstance(key, str) or not _KEY.match(key):
            continue
        if isinstance(value, bool) or (isinstance(value, (int, float)) and not isinstance(value, bool)):
            clean[key] = value
        elif isinstance(value, str) and _CODE.match(value):
            clean[key] = value
    return clean


class UsageLog:
    def __init__(self, store: Store):
        self._store = store
        self._context = threading.local()
        self.default = ("system", "system")  # used outside any `acting` block; a CLI process sets its own

    @property
    def origin(self) -> tuple[str, str]:
        return getattr(self._context, "value", None) or self.default

    @contextmanager
    def acting(self, actor: str, surface: str):
        """Say who is acting and through what, for every event recorded in this thread inside the block."""
        previous = getattr(self._context, "value", None)
        self._context.value = (actor, surface)
        try:
            yield
        finally:
            self._context.value = previous

    def record(
        self,
        event: str,
        *,
        actor: str | None = None,
        surface: str | None = None,
        repo_id: str | None = None,
        task_id: str | None = None,
        step_role: str | None = None,
        attempt_id: str | None = None,
        duration_ms: int | None = None,
        outcome: str | None = None,
        detail: dict | None = None,
    ) -> bool:
        """Store one event. False when the event is not allowed or storage failed; never raises.

        Without an explicit actor or surface the ones set by `acting` apply, else `default`."""
        default_actor, default_surface = self.origin
        actor = actor or default_actor
        surface = surface or default_surface
        if event not in EVENTS or actor not in ACTORS or surface not in SURFACES:
            return False
        try:
            self._store.execute_write(
                "INSERT INTO usage_events (ts, event, actor, surface, repo_id, task_id, step_role, attempt_id,"
                " duration_ms, outcome, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    utc_now(), event, actor, surface,
                    _id_or_none(repo_id), _id_or_none(task_id),
                    step_role if isinstance(step_role, str) and _ROLE.match(step_role) else None,
                    _id_or_none(attempt_id),
                    duration_ms if isinstance(duration_ms, int) and not isinstance(duration_ms, bool) else None,
                    outcome if isinstance(outcome, str) and _CODE.match(outcome) else None,
                    json.dumps(_clean_detail(detail), sort_keys=True),
                ),
            )
            return True
        except Exception as error:  # noqa: BLE001 - the log must never break a board action
            _log.warning("usage event %s not stored: %s", event, error)
            return False

    def prune(self, days: int = 180) -> int:
        """Delete events older than `days`. Returns how many rows went."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        cursor = self._store.conn.execute("DELETE FROM usage_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount
