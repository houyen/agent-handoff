"""Reconcile leftover session marks against the host, in interruptible batches."""

from datetime import datetime, timedelta
from pathlib import Path

from . import attempt_worktrees, views
from .adapters import adapters_with_capability
from .attempts import TERMINAL_STATES
from .errors import TransportError
from .intents import latest_host_ref, pending_inbox
from .worktree_git import GitError, has_uncommitted_changes, snapshot_tree
from .worktree_manager import _has_left_out_note

OPEN_MARKS = ("kept_open", "writer_open")
BATCH_SIZE = 6
HELD_RECHECK_SECONDS = 600  # a session the host still holds is not asked about on every pass


class SessionCleanup:
    def __init__(self, board, transports, clock, stopping, log=None):
        self.board = board
        self.transports = transports
        self.clock = clock
        self.stopping = stopping
        self.log = log

    def batch(self, *, after=0, apply=False, automatic=False):
        # A copy can outlive its session. People get to see those too; an automatic pass has nothing to do for them.
        rows = self.board.store.conn.execute(
            "SELECT a.seq, a.attempt_id, sm.value AS mark FROM attempts a"
            " LEFT JOIN settings sm ON sm.key = 'session:' || a.attempt_id"
            " WHERE a.seq > ? AND (sm.value IN (?, ?) OR (? AND EXISTS ("
            "SELECT 1 FROM attempt_worktrees w JOIN settings h ON h.key = 'worktree_hold:' || w.attempt_id"
            " WHERE w.attempt_id = a.attempt_id AND w.state != 'removed'))) ORDER BY a.seq LIMIT ?",
            (after, *OPEN_MARKS, not automatic, BATCH_SIZE + 1),
        ).fetchall()
        sessions = []
        for row in rows[:BATCH_SIZE]:
            if self.stopping():
                break
            view = self.board.get_attempt(row["attempt_id"])
            sessions.append(self.reconcile(view, row["mark"], apply, automatic))
        next_after = rows[len(sessions) - 1]["seq"] if sessions and len(rows) > len(sessions) else None
        return {"sessions": sessions, "next_after": next_after}

    def _local_hold(self, view, handle=None):
        attempt = view["attempt_id"]
        if self.board.keep_open_requested(attempt):
            return "user keep-open"
        if any(m.get("type") == "question" for m in pending_inbox(self.board.store.conn, attempt)):
            return "open question"
        if view["state"] not in TERMINAL_STATES:
            return "unfinished attempt"
        conn = self.board.store.conn
        if views.derive_status(conn, view["task_id"], self.board)["status"] != "done":
            return "unfinished card"
        live_adapters = adapters_with_capability("live_sessions")
        if handle and live_adapters:
            placeholders = ", ".join("?" for _ in live_adapters)
            if conn.execute(
                f"SELECT 1 FROM session_bindings WHERE adapter IN ({placeholders}) AND session_ref = ?",
                (*live_adapters, handle),
            ).fetchone():
                return "terminal handed to the user"
        return None

    def _worktree_hold(self, attempt):
        """Why the last worktree pass left this finished card's working copy on disk, or None."""
        copy = attempt_worktrees.get(self.board.store.conn, attempt)
        if copy is None or copy["state"] == "removed":
            return None
        return self.board.worktree_hold(attempt)

    def _working_copy_hold(self, view):
        """Agents leave their work uncommitted, so compare the board's own copy with what it saved.

        A shared checkout is not a reason to hold: its changes do not belong to this session and stay on disk."""
        copy = attempt_worktrees.get(self.board.store.conn, view["attempt_id"])
        if copy is None or copy["state"] == "removed" or not Path(copy["path"]).is_dir():
            return None
        if copy["state"] == "kept":
            return "working copy kept for the user"
        if copy["state"] == "needs_attention" or _has_left_out_note(copy):
            return "working copy needs attention"
        try:
            saved = (snapshot_tree(copy["path"]) == copy["tree_sha"] if copy["state"] == "captured"
                     else not has_uncommitted_changes(copy["path"]))
        except GitError:
            return "working-copy status unknown"
        return None if saved else "unsaved working-copy changes"

    def _back_off(self, attempt, retry, limit, release_tried=False):
        delay = min(limit, max(60, 2 * retry.get("delay", 0)))
        self.board.set_session_retry(attempt, {
            "at": (self.clock() + timedelta(seconds=delay)).isoformat(), "delay": delay,
            "release_tried": release_tried or retry.get("release_tried", False),
        })

    def _record_hold(self, attempt: str, reason: str, automatic: bool) -> None:
        if not automatic or not reason:
            return
        if self.board.session_hold(attempt) == reason:
            return
        self.board.set_session_hold(attempt, reason)
        if self.log is not None:
            self.log(f"session cleanup held {attempt}: {reason}")

    def _hold(self, row: dict, attempt: str, reason: str, automatic: bool, **extra) -> dict:
        self._record_hold(attempt, reason, automatic)
        return dict(row, reason=reason, **extra)

    def reconcile(self, view, mark, apply, automatic):
        attempt = view["attempt_id"]
        row = {"task_id": view["task_id"], "attempt_id": attempt, "mark": mark or "none", "host": "unchecked",
               "presence": "unconfirmed", "action": "leave", "reason": "",
               "worktree_hold": self._worktree_hold(attempt)}
        if mark not in OPEN_MARKS:
            return row  # no open session: listed only for the working copy it left
        reason = self._local_hold(view)
        if reason:
            return self._hold(row, attempt, reason, automatic)
        ref = latest_host_ref(view["events"])
        transport = self.transports.get(view["target"]["adapter"])
        observe = getattr(transport, "cleanup_observation", None)
        if not ref or observe is None:
            return self._hold(row, attempt, "unknown session ownership", automatic)
        retry = self.board.session_retry(attempt)
        if automatic and retry and self.clock() < datetime.fromisoformat(retry["at"]):
            return dict(row, reason="waiting for host retry")
        release_tried = False
        try:
            host = observe(view["request_id"], ref)
            if host is None:
                return self._hold(row, attempt, "another home or namespace", automatic)
            handle = host["handle"]
            terminal_state = host.get("terminal_state")
            row["host"] = f"{host['state'] or 'unknown'}/{terminal_state or 'unknown'}/{host.get('liveness') or 'unknown'}"
            gone = host["gone"]
            present = terminal_state in ("active", "retained", "reclaimable") and host.get("liveness") == "live"
            if gone or present:
                row["presence"] = "gone" if gone else "open"
            reason = self._local_hold(view, handle)
            # A shared terminal outlives its attempts: the board may forget one that is gone, never close one.
            if not gone and any((event.get("evidence", {}).get("ref") or {}).get("reused_terminal")
                                for event in view["events"]):
                reason = reason or "shared agent terminal"
            if not gone and host["keep_open"]:
                reason = reason or "user keep-open"
            if not gone and host["handed_off"]:
                reason = reason or "terminal handed to the user"
            if host["open_question"]:
                reason = reason or "open question"
            # Closing a terminal is final, so a settled agent that still waits at a prompt keeps its own.
            if host["agent_waiting"] and not (gone and host["settled"]):
                reason = reason or "agent waiting for input"
            if not reason and not gone and host["state"] in ("queued", "accepted", "running", "pending"):
                reason = "unfinished host worker"
            if not reason and not gone and (
                not present or not handle or not host["owned"] or host["state"] not in ("succeeded", "failed")
            ):
                reason = "unknown host state"
            if not reason and not gone and host["activity"] not in ("idle", "done"):
                reason = "unfinished host worker" if host["activity"] == "working" else "unknown host state"
            if not reason:
                reason = self._working_copy_hold(view)
            if reason:
                if automatic:
                    self._back_off(attempt, retry, HELD_RECHECK_SECONDS)
                return self._hold(row, attempt, reason, automatic)
            action = "clear mark" if gone else "release"
            if not apply:
                return dict(row, action=action)

            def eligible():
                fresh = self.board.get_attempt(attempt)
                return (not self.stopping() and self.board.session_mark(attempt) == mark
                        and latest_host_ref(fresh["events"]) == ref and not self._local_hold(fresh, handle))

            with self.board.store.host_action("session", attempt, eligible) as started:
                if not started:
                    return self._hold(row, attempt, "session eligibility changed", automatic)
                if self._working_copy_hold(view):
                    return self._hold(row, attempt, "working copy changed", automatic)
                if not gone:
                    release_tried = True
                    receipt = transport.release(ref)
                    if receipt.get("state") not in ("released", "already_released"):
                        raise TransportError("host did not confirm worker release", code="release_unconfirmed")
                # Record closure so the UI and the next pass see the settled session.
                self.board.set_session_mark(attempt, "released")
                return dict(row, action=action)
        except TransportError:
            if automatic:
                self._back_off(attempt, retry, 3600, release_tried)
            return self._hold(row, attempt, "host release failed" if release_tried else "host check failed",
                              automatic, host="failed", presence="unconfirmed")
