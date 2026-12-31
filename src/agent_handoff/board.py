"""Board facade: the only entry point for reads and writes. A future local service wraps this class."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import apply_diff, attempt_worktrees, intents, lessons, peers, repos, views
from .agents import AgentRegistry
from .model_router import estimate_spend
from .roles import RoleBriefs
from .attempts import ACTIVE_STATES, InvalidTransition
from .blobs import list_blob_hashes, store_blob, verify_blob
from .errors import (
    ArtifactMissing,
    BoardError,
    ChecksumMismatch,
    EventConflict,
    Forbidden,
    InputChanged,
    InvalidInput,
    NotFound,
    RevisionConflict,
)
from .store import Store, host_action_pending, utc_now
from .quota_hold import QuotaReading
from .usage import UsageLog

ROLES = ("planner", "researcher", "implementer", "verifier", "recorder", "user")
ARTIFACT_KINDS = ("plan", "research_note", "data_file", "diff", "verdict", "doc_update")
DEFAULT_DISPATCH_INPUT_KINDS = ("plan", "research_note", "data_file")
ACCEPTANCE_CHECKS = ("machine", "human")
CHECK_NOTE_PREFIX = "check:"
CHECK_DEFAULT_SECONDS = 600  # a full suite on a busy machine took 357 s (22/12)
CHECK_MAX_SECONDS = 1800
# A failed attempt whose group reads at or below this share right after it ended probably stopped on quota.
QUOTA_STOP_LEFT = 0.05
_log = logging.getLogger("agent_handoff.board")


class UserDecisionRequired(Forbidden):
    """Only the user judges a verdict that is not a full pass; a coordinator accept needs stated grounds."""

    code = "user_decision_required"


VERDICT_ACCEPT_SURFACES = ("ui", "cli", "api")


class UnknownCheck(BoardError):
    """The named repo check command does not exist or is not active for this repository."""

    code = "unknown_check"


def _validate_run_command(run: object) -> list[str]:
    if not isinstance(run, list) or not 1 <= len(run) <= 20 or not all(isinstance(a, str) and a for a in run):
        raise InvalidInput("'run' must be a list of 1 to 20 non-empty text arguments, not a shell string")
    return list(run)


def _validate_acceptance(acceptance: list[dict] | None) -> list[dict]:
    items = acceptance or []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            raise InvalidInput("each acceptance item needs a non-empty 'text'")
        if item.get("check") not in ACCEPTANCE_CHECKS:
            raise InvalidInput(f"acceptance 'check' must be one of {ACCEPTANCE_CHECKS}")
        run = item.get("run")
        if run is not None:
            # A criterion the board can check: the argument list it runs, with no shell.
            if item["check"] != "machine":
                raise InvalidInput("only a machine criterion can have a command to run")
            _validate_run_command(run)
        timeout = item.get("timeout_s")
        if timeout is not None and (run is None or not isinstance(timeout, int) or not 1 <= timeout <= CHECK_MAX_SECONDS):
            raise InvalidInput(f"'timeout_s' must be a whole number from 1 to {CHECK_MAX_SECONDS}, and needs a 'run'")
    return items


def _validate_anchors(anchors: list[dict]) -> list[dict]:
    clean = []
    for anchor in anchors:
        if not isinstance(anchor, dict) or not anchor or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in anchor.items()
        ):
            raise InvalidInput("each anchor must be a non-empty mapping of text to text, for example {'page': '47'}")
        clean.append(dict(sorted(anchor.items())))
    return clean


def _parse_verdict_ref(ref: object) -> tuple[str, int]:
    """Read `A-n:v`, the form `--superseded-by` takes."""
    if isinstance(ref, str):
        artifact_id, sep, version = ref.strip().partition(":")
        if sep and artifact_id.startswith("A-") and artifact_id[2:].isdigit() and version.isdigit() and int(version) >= 1:
            return artifact_id, int(version)
    raise InvalidInput("superseded_by must name a verdict version as A-n:v, for example A-12:1")


class Board:
    def __init__(self, home: Path | str, shared_across_threads: bool = False, roles_dir: Path | str | None = None,
                 agent_registry: AgentRegistry | None = None, write_lock=None):
        self.store = Store(home, shared_across_threads=shared_across_threads, write_lock=write_lock)
        self.agent_registry = agent_registry if agent_registry is not None else AgentRegistry(self.store.home / "agents.json")
        self.briefs = RoleBriefs(roles_dir)
        self.usage = UsageLog(self.store)

    def close(self) -> None:
        self.store.close()

    # ---- repos ----------------------------------------------------------------------------

    def register_repo(self, path: Path | str) -> dict:
        ref = repos.resolve_repo(self.store, path)
        return {"repo_id": ref.repo_id, "kind": ref.kind, "display_name": ref.display_name}

    # ---- tasks ----------------------------------------------------------------------------

    def create_task(self, repo_path: Path | str, title: str, event_id: str | None = None) -> dict:
        if not title.strip():
            raise InvalidInput("title must not be empty")
        ref = repos.resolve_repo(self.store, repo_path)  # own transaction: must run before ours

        def operation() -> dict:
            conn = self.store.conn
            now = utc_now()
            cursor = conn.execute(
                "INSERT INTO tasks (task_id, repo_id, title, created_at, updated_at) VALUES ('', ?, ?, ?, ?)",
                (ref.repo_id, title.strip(), now, now),
            )
            task_id = f"T-{cursor.lastrowid}"
            conn.execute("UPDATE tasks SET task_id = ? WHERE seq = ?", (task_id, cursor.lastrowid))
            self._usage("task_created", task_id)
            return {"task_id": task_id, "repo_id": ref.repo_id, "title": title.strip(), "status": "ready"}

        return self.store.run_idempotent(event_id, "task.create", operation)

    def add_step(
        self,
        task_id: str,
        title: str,
        role: str,
        acceptance: list[dict] | None = None,
        max_loops: int = 2,
        event_id: str | None = None,
    ) -> dict:
        if role not in ROLES:
            raise InvalidInput(f"role must be one of {ROLES}")
        if max_loops < 0:
            raise InvalidInput("max_loops must be >= 0")
        items = _validate_acceptance(acceptance)

        def operation() -> dict:
            conn = self.store.conn
            self._require_task(task_id)
            intents.require_open_task(conn, task_id)
            position = conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM steps WHERE task_id = ?", (task_id,)
            ).fetchone()[0]
            # Ids are never reused after a removal renumbers positions, so take the highest suffix in use.
            suffixes = [
                int(row["step_id"].rsplit(".S", 1)[1])
                for row in conn.execute("SELECT step_id FROM steps WHERE task_id = ?", (task_id,))
                if row["step_id"].rsplit(".S", 1)[1].isdigit()
            ]
            step_id = f"{task_id}.S{max(suffixes, default=0) + 1}"
            conn.execute(
                "INSERT INTO steps (step_id, task_id, position, title, role, acceptance_json, max_loops, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (step_id, task_id, position, title.strip(), role, json.dumps(items), max_loops, utc_now()),
            )
            self._touch_task(task_id)
            self._usage("step_added", task_id, step_id=step_id, detail={"criteria": len(items)})
            return {"step_id": step_id, "position": position, "role": role}

        return self.store.run_idempotent(event_id, "step.add", operation)

    def rename_task(self, task_id: str, title: str, event_id: str | None = None) -> dict:
        if not isinstance(title, str) or not title.strip():
            raise InvalidInput("title must not be empty")

        def operation() -> dict:
            self._require_task(task_id)
            self.store.conn.execute("UPDATE tasks SET title = ? WHERE task_id = ?", (title.strip(), task_id))
            self._touch_task(task_id)
            self._usage("task_renamed", task_id)
            return {"task_id": task_id, "title": title.strip()}

        return self.store.run_idempotent(event_id, "task.rename", operation)

    def close_task(self, task_id: str, note: str, event_id: str | None = None) -> dict:
        if not isinstance(note, str) or not note.strip():
            raise InvalidInput("closing a card requires a note")

        def operation() -> dict:
            self._require_task(task_id)
            conn = self.store.conn
            closure = intents.task_closure(conn, task_id)
            if closure is not None:
                return {"task_id": task_id, "closure": closure}
            attempts = conn.execute(
                "SELECT a.attempt_id, a.state FROM attempts a JOIN dispatch_intents i ON a.intent_key = i.intent_key"
                " WHERE i.task_id = ?", (task_id,),
            ).fetchall()
            if any(message.get("type") == "question" for attempt in attempts
                   for message in intents.pending_inbox(conn, attempt["attempt_id"])):
                raise InvalidInput("the card has an open question: answer it first")
            if any(attempt["state"] in ACTIVE_STATES for attempt in attempts):
                raise InvalidInput("the card has an attempt in progress: finish or cancel it first")
            now = utc_now()
            voided = [step["step_id"] for step in conn.execute(
                "SELECT step_id FROM steps WHERE task_id = ? AND voided_at IS NULL"
                " AND NOT EXISTS (SELECT 1 FROM dispatch_intents i JOIN attempts a ON a.intent_key = i.intent_key"
                " JOIN attempt_events e ON e.attempt_id = a.attempt_id WHERE i.step_id = steps.step_id"
                " AND e.to_state IN ('accepted', 'running', 'unknown_sent'))"
                " AND NOT EXISTS (SELECT 1 FROM settings WHERE key = 'step_done:' || steps.step_id)"
                " ORDER BY position", (task_id,),
            )]
            conn.executemany(
                "UPDATE steps SET voided_at = ?, void_reason = ? WHERE step_id = ?",
                [(now, note.strip(), step_id) for step_id in voided],
            )
            closure = {"at": now, "note": note.strip(), "voided_steps": voided}
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (f"task_closed:{task_id}", json.dumps(closure), now),
            )
            self._touch_task(task_id)
            return {"task_id": task_id, "closure": closure}

        return self.store.run_idempotent(event_id, "task.close", operation)

    def reopen_task(self, task_id: str, event_id: str | None = None) -> dict:
        def operation() -> dict:
            self._require_task(task_id)
            conn = self.store.conn
            closure = intents.task_closure(conn, task_id)
            if closure is not None:
                conn.executemany(
                    "UPDATE steps SET voided_at = NULL, void_reason = NULL WHERE task_id = ? AND step_id = ?",
                    [(task_id, step_id) for step_id in closure["voided_steps"]],
                )
                conn.execute("DELETE FROM settings WHERE key = ?", (f"task_closed:{task_id}",))
                intents.release_waiting_for_task(conn, task_id)
                self._touch_task(task_id)
            return {"task_id": task_id, "closure": None}

        return self.store.run_idempotent(event_id, "task.reopen", operation)

    def _usage(self, event: str, task_id: str, *, step_id: str | None = None, attempt_id: str | None = None,
               outcome: str | None = None, detail: dict | None = None, duration_ms: int | None = None) -> None:
        """Record one usage event for a task (its repo and the step's role are looked up). Never raises."""
        try:
            conn = self.store.conn
            repo = conn.execute("SELECT repo_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            role = conn.execute("SELECT role FROM steps WHERE step_id = ?", (step_id,)).fetchone() if step_id else None
            self.usage.record(event, repo_id=repo["repo_id"] if repo else None, task_id=task_id,
                              step_role=role["role"] if role else None, attempt_id=attempt_id,
                              outcome=outcome, detail=detail, duration_ms=duration_ms)
        except Exception:  # noqa: BLE001 - usage logging must never break a board action
            pass

    def _require_step(self, task_id: str, step_id: str):
        row = self.store.conn.execute(
            "SELECT * FROM steps WHERE step_id = ? AND task_id = ?", (step_id, task_id)
        ).fetchone()
        if row is None:
            raise NotFound(f"step {step_id} not found in task {task_id}")
        return row

    def _step_has_history(self, step_id: str) -> bool:
        """True once the step was sent, or (for a user step) marked done. Such a step is never erased or reshaped."""
        conn = self.store.conn
        sent = conn.execute("SELECT 1 FROM dispatch_intents WHERE step_id = ? LIMIT 1", (step_id,)).fetchone()
        done = conn.execute("SELECT 1 FROM settings WHERE key = ?", (f"step_done:{step_id}",)).fetchone()
        return bool(sent or done)

    def _step_has_active_attempt(self, step_id: str) -> bool:
        marks = ",".join("?" for _ in ACTIVE_STATES)
        row = self.store.conn.execute(
            "SELECT 1 FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            f" WHERE i.step_id = ? AND a.state IN ({marks}) LIMIT 1",
            (step_id, *sorted(ACTIVE_STATES)),
        ).fetchone()
        return row is not None

    def step_capabilities(self, task_id: str) -> dict[str, dict]:
        """What each step allows right now: full edit, how it would be removed (delete or void), and moves."""
        rows = list(self.store.conn.execute("SELECT * FROM steps WHERE task_id = ? ORDER BY position", (task_id,)))
        used = {row["step_id"]: self._step_has_history(row["step_id"]) for row in rows}
        live = [row["step_id"] for row in rows if not row["voided_at"]]
        caps: dict[str, dict] = {}
        for row in rows:
            step_id = row["step_id"]
            if row["voided_at"]:
                caps[step_id] = {"full": False, "remove": None, "up": False, "down": False}
                continue
            if self._step_has_active_attempt(step_id):
                remove = None
            else:
                remove = "void" if used[step_id] else "delete"
            index = live.index(step_id)
            up = index > 0 and not used[step_id] and not used[live[index - 1]]
            down = index < len(live) - 1 and not used[step_id] and not used[live[index + 1]]
            caps[step_id] = {"full": not used[step_id], "remove": remove, "up": up, "down": down}
        return caps

    def update_step(
        self,
        task_id: str,
        step_id: str,
        title: str | None = None,
        role: str | None = None,
        acceptance: list[dict] | None = None,
        event_id: str | None = None,
    ) -> dict:
        """Change a step. A step that was sent (or marked done) only takes a new title."""
        if title is None and role is None and acceptance is None:
            raise InvalidInput("give a title, role or acceptance to change")
        if title is not None and not (isinstance(title, str) and title.strip()):
            raise InvalidInput("title must not be empty")
        if role is not None and role not in ROLES:
            raise InvalidInput(f"role must be one of {ROLES}")
        items = _validate_acceptance(acceptance) if acceptance is not None else None

        def operation() -> dict:
            conn = self.store.conn
            self._require_task(task_id)
            step = self._require_step(task_id, step_id)
            if step["voided_at"]:
                raise InvalidInput(f"step {step_id} is voided")
            if (role is not None or items is not None) and self._step_has_history(step_id):
                raise InvalidInput(f"step {step_id} was already used: only its title can change")
            if role in peers.EXCLUDED_ROLES and step["peer_group"] is not None:
                raise InvalidInput(f"step {step_id} works as a peer: unpair it before giving it role {role!r}")
            conn.execute(
                "UPDATE steps SET title = ?, role = ?, acceptance_json = ? WHERE step_id = ?",
                (
                    title.strip() if title is not None else step["title"],
                    role if role is not None else step["role"],
                    json.dumps(items) if items is not None else step["acceptance_json"],
                    step_id,
                ),
            )
            self._touch_task(task_id)
            self._usage("step_updated", task_id, step_id=step_id,
                        detail={"title": title is not None, "role": role is not None, "acceptance": items is not None})
            return {"step_id": step_id}

        return self.store.run_idempotent(event_id, "step.update", operation)

    def remove_step(self, task_id: str, step_id: str, reason: str = "", event_id: str | None = None) -> dict:
        """Erase a step that was never used (later positions close the gap); void one that has history."""

        def operation() -> dict:
            conn = self.store.conn
            self._require_task(task_id)
            step = self._require_step(task_id, step_id)
            if step["voided_at"]:
                return {"step_id": step_id, "mode": "voided"}
            if self._step_has_active_attempt(step_id):
                raise InvalidInput(f"step {step_id} has an attempt in progress: cancel it first")
            if self._step_has_history(step_id):
                conn.execute(
                    "UPDATE steps SET voided_at = ?, void_reason = ? WHERE step_id = ?",
                    (utc_now(), (reason or "").strip() or "removed", step_id),
                )
                conn.execute(
                    "UPDATE dispatch_intents SET status = 'cancelled', status_reason = 'step voided', updated_at = ?"
                    " WHERE step_id = ? AND status IN ('waiting', 'ready')",
                    (utc_now(), step_id),
                )
                mode = "voided"
            else:
                if step["peer_group"] is not None:  # a deleted step leaves nobody paired with nothing
                    conn.execute("UPDATE steps SET peer_group = NULL WHERE task_id = ? AND peer_group = ?",
                                 (task_id, step["peer_group"]))
                conn.execute("DELETE FROM steps WHERE step_id = ?", (step_id,))
                # Two phases: positions are UNIQUE, so shift through negative numbers.
                conn.execute(
                    "UPDATE steps SET position = -(position - 1) WHERE task_id = ? AND position > ?",
                    (task_id, step["position"]),
                )
                conn.execute("UPDATE steps SET position = -position WHERE task_id = ? AND position < 0", (task_id,))
                mode = "deleted"
            self._touch_task(task_id)
            self._usage("step_removed", task_id, step_id=step_id if mode == "voided" else None, outcome=mode)
            return {"step_id": step_id, "mode": mode}

        return self.store.run_idempotent(event_id, "step.remove", operation)

    def move_step(self, task_id: str, step_id: str, direction: str, event_id: str | None = None) -> dict:
        """Swap an unused step with its live neighbour. Neither may have been sent."""
        if direction not in ("up", "down"):
            raise InvalidInput("direction must be up or down")

        def operation() -> dict:
            conn = self.store.conn
            self._require_task(task_id)
            step = self._require_step(task_id, step_id)
            if step["voided_at"]:
                raise InvalidInput(f"step {step_id} is voided")
            compare, order = ("<", "DESC") if direction == "up" else (">", "ASC")
            neighbour = conn.execute(
                f"SELECT * FROM steps WHERE task_id = ? AND voided_at IS NULL AND position {compare} ?"
                f" ORDER BY position {order} LIMIT 1",
                (task_id, step["position"]),
            ).fetchone()
            if neighbour is None:
                raise InvalidInput(f"step {step_id} is already the {'first' if direction == 'up' else 'last'} step")
            for row in (step, neighbour):
                if self._step_has_history(row["step_id"]):
                    raise InvalidInput(f"step {row['step_id']} was already used and cannot change place")
            conn.execute("UPDATE steps SET position = 0 WHERE step_id = ?", (step_id,))
            conn.execute("UPDATE steps SET position = ? WHERE step_id = ?", (step["position"], neighbour["step_id"]))
            conn.execute("UPDATE steps SET position = ? WHERE step_id = ?", (neighbour["position"], step_id))
            self._touch_task(task_id)
            self._usage("step_moved", task_id, step_id=step_id, outcome=direction)
            return {"step_id": step_id, "position": neighbour["position"]}

        return self.store.run_idempotent(event_id, "step.move", operation)

    # ---- peer steps ----------------------------------------------------------------------

    def pair_steps(self, task_id: str, step_id: str, other_id: str, event_id: str | None = None) -> dict:
        """Let two unsent steps of one card message each other while they work."""

        def operation() -> dict:
            self._require_task(task_id)
            intents.require_open_task(self.store.conn, task_id)
            result = peers.pair(self.store.conn, task_id, step_id, other_id)
            self._touch_task(task_id)
            return result

        return self.store.run_idempotent(event_id, "peer.pair", operation)

    def unpair_step(self, task_id: str, step_id: str, event_id: str | None = None) -> dict:
        def operation() -> dict:
            self._require_task(task_id)
            result = peers.unpair(self.store.conn, task_id, step_id)
            self._touch_task(task_id)
            return result

        return self.store.run_idempotent(event_id, "peer.unpair", operation)

    def add_peer_message(self, attempt_id: str, body: str, event_id: str | None = None) -> dict:
        """Store a message for the peer of this attempt's step. Nothing is sent here."""
        text = peers.clean_body(body)

        def operation() -> dict:
            result = peers.store_message(self.store.conn, attempt_id, text)
            # Sizes only: the usage log never holds message text.
            self._usage("peer_message_stored", result["task_id"], step_id=result["from_step_id"],
                        attempt_id=attempt_id, detail={"chars": len(text), "remaining": result["remaining"]})
            return result

        try:
            return self.store.run_idempotent(event_id, "peer.message", operation)
        except peers.PeerLimitReached:
            with self.store.transaction() as conn:  # the refusal rolled back everything above
                peers.note_limit_hit(conn, attempt_id)
            raise

    def peer_wait(self, attempt_id: str, step_id: str, mark: dict | None = None) -> dict | None:
        return peers.wait_state(self.store.conn, attempt_id, step_id, mark)

    def allow_more_peer_messages(self, task_id: str, step_id: str, extra: int, event_id: str | None = None) -> dict:
        """The user's answer to a step that used all its messages."""

        def operation() -> dict:
            self._require_task(task_id)
            return peers.allow_more(self.store.conn, task_id, step_id, extra)

        return self.store.run_idempotent(event_id, "peer.allow_more", operation)

    def peer_messages_to_deliver(self) -> list[dict]:
        return peers.to_deliver(self.store.conn)

    def mark_peer_message(self, message_id: int, expected: str, state: str, *, to_attempt_id: str | None = None,
                          reason: str | None = None) -> bool:
        with self.store.transaction() as conn:
            return peers.set_state(conn, message_id, expected, state, to_attempt_id=to_attempt_id, reason=reason)

    def settle_interrupted_peer_messages(self) -> int:
        with self.store.transaction() as conn:
            return peers.settle_interrupted(conn)

    def latest_step_attempt(self, step_id: str) -> dict | None:
        row = intents.latest_step_attempt(self.store.conn, step_id)
        return self.get_attempt(row["attempt_id"]) if row is not None else None

    def peer_messages(self, task_id: str) -> list[dict]:
        self._require_task(task_id)
        return peers.list_messages(self.store.conn, task_id)

    def bind_session(self, task_id: str, adapter: str, session_ref: str) -> dict:
        """Link a task to a session. Repeating the same binding returns the same row."""
        if not adapter.strip() or not session_ref.strip():
            raise InvalidInput("adapter and session_ref must not be empty")
        with self.store.transaction() as conn:
            task = self._require_task(task_id)
            conn.execute(
                "INSERT OR IGNORE INTO session_bindings (task_id, adapter, session_ref, repo_id, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, adapter, session_ref, task["repo_id"], utc_now()),
            )
            row = conn.execute(
                "SELECT binding_id FROM session_bindings WHERE task_id = ? AND adapter = ? AND session_ref = ?",
                (task_id, adapter, session_ref),
            ).fetchone()
        return {"binding_id": row["binding_id"], "task_id": task_id, "adapter": adapter, "session_ref": session_ref}

    def get_task(self, task_id: str) -> dict:
        conn = self.store.conn
        task = self._require_task(task_id)
        steps = [
            {
                "step_id": r["step_id"],
                "position": r["position"],
                "title": r["title"],
                "role": r["role"],
                "acceptance": json.loads(r["acceptance_json"]),
                "max_loops": r["max_loops"],
                "voided_at": r["voided_at"],
                "void_reason": r["void_reason"],
                "peer_step_id": peers.peer_of(conn, r["step_id"]) if r["peer_group"] is not None else None,
            }
            for r in conn.execute("SELECT * FROM steps WHERE task_id = ? ORDER BY position", (task_id,))
        ]
        artifacts = [
            {
                "artifact_id": r["artifact_id"],
                "name": r["name"],
                "kind": r["kind"],
                "latest_version": r["latest_version"],
            }
            for r in conn.execute(
                "SELECT a.artifact_id, a.name, a.kind, MAX(v.version) AS latest_version FROM artifacts a"
                " JOIN artifact_versions v ON v.artifact_id = a.artifact_id WHERE a.task_id = ?"
                " GROUP BY a.artifact_id ORDER BY a.seq",
                (task_id,),
            )
        ]
        sessions = [
            {"adapter": r["adapter"], "session_ref": r["session_ref"]}
            for r in conn.execute(
                "SELECT adapter, session_ref FROM session_bindings WHERE task_id = ? ORDER BY binding_id", (task_id,)
            )
        ]
        return {
            "task_id": task["task_id"],
            "repo_id": task["repo_id"],
            "title": task["title"],
            "status": task["status"],
            "revision": task["revision"],
            "steps": steps,
            "artifacts": artifacts,
            "sessions": sessions,
        }

    # ---- artifacts ------------------------------------------------------------------------

    def _artifact_versions_has_attempt_id(self, conn) -> bool:
        return any(
            row["name"] == "attempt_id"
            for row in conn.execute("PRAGMA table_info(artifact_versions)")
        )

    def add_artifact(
        self,
        task_id: str,
        source_path: Path | str,
        kind: str,
        name: str | None = None,
        created_by: str = "unknown",
        event_id: str | None = None,
        anchors: list[dict] | None = None,
        *,
        captured_base: str | None = None,
        attempt_id: str | None = None,
    ) -> dict:
        """Store a file as an immutable artifact version.

        Order matters: the blob is fully written before any database row refers to it, so a card never
        reports a result while the file is still being copied.
        """
        if kind not in ARTIFACT_KINDS:
            raise InvalidInput(f"kind must be one of {ARTIFACT_KINDS}")
        self._require_task(task_id)
        if attempt_id is not None:
            attempt_row = self.store.conn.execute(
                "SELECT i.task_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
                " WHERE a.attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if attempt_row is None:
                raise NotFound(f"attempt {attempt_id} not found")
            if attempt_row["task_id"] != task_id:
                raise InvalidInput(f"attempt {attempt_id} does not belong to task {task_id}")
        source = Path(source_path).expanduser().resolve()
        artifact_name = (name or source.name).strip()
        if not artifact_name:
            raise InvalidInput("artifact name must not be empty")
        blob = store_blob(self.store, source)
        origin = repos.find_checkout_containing(self.store, source)
        anchors_json = json.dumps(_validate_anchors(anchors)) if anchors else None

        def operation() -> dict:
            conn = self.store.conn
            now = utc_now()
            stored_name = artifact_name
            if kind == "verdict" and attempt_id is not None:
                stored_name = self._verdict_name(conn, task_id, artifact_name, attempt_id)
            row = conn.execute(
                "SELECT artifact_id FROM artifacts WHERE task_id = ? AND name = ?", (task_id, stored_name)
            ).fetchone()
            if row is None:
                cursor = conn.execute(
                    "INSERT INTO artifacts (artifact_id, task_id, name, kind, created_at) VALUES ('', ?, ?, ?, ?)",
                    (task_id, stored_name, kind, now),
                )
                artifact_id = f"A-{cursor.lastrowid}"
                conn.execute("UPDATE artifacts SET artifact_id = ? WHERE seq = ?", (artifact_id, cursor.lastrowid))
            else:
                artifact_id = row["artifact_id"]

            has_attempt_col = self._artifact_versions_has_attempt_id(conn)
            if has_attempt_col:
                latest = conn.execute(
                    "SELECT version, sha256, attempt_id FROM artifact_versions WHERE artifact_id = ?"
                    " ORDER BY version DESC LIMIT 1",
                    (artifact_id,),
                ).fetchone()
                latest_attempt_id = latest["attempt_id"] if latest is not None else None
            else:
                latest = conn.execute(
                    "SELECT version, sha256 FROM artifact_versions WHERE artifact_id = ?"
                    " ORDER BY version DESC LIMIT 1",
                    (artifact_id,),
                ).fetchone()
                latest_attempt_id = None
            if latest is not None and latest["sha256"] == blob.sha256 and latest_attempt_id == attempt_id:
                version = latest["version"]  # same content from the same attempt again: no new version
            else:
                version = (latest["version"] + 1) if latest is not None else 1
                columns = (
                    "artifact_id, version, sha256, size_bytes, source_repo_id,"
                    " source_relpath, created_by, created_at, anchors_json"
                )
                values: tuple = (
                    artifact_id,
                    version,
                    blob.sha256,
                    blob.size_bytes,
                    origin[0] if origin else None,
                    origin[1] if origin else None,
                    created_by,
                    now,
                    anchors_json,
                )
                if has_attempt_col:
                    columns += ", attempt_id"
                    values += (attempt_id,)
                placeholders = ", ".join("?" for _ in values)
                conn.execute(f"INSERT INTO artifact_versions ({columns}) VALUES ({placeholders})", values)
                self._touch_task(task_id)
                self._maybe_warn_artifact_collision(
                    conn,
                    task_id=task_id,
                    artifact_id=artifact_id,
                    artifact_name=stored_name,
                    version=version,
                    attempt_id=attempt_id,
                    previous_attempt_id=latest_attempt_id,
                    now=now,
                )
            if captured_base is not None:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO NOTHING",
                    (f"diff_capture:{artifact_id}:{version}", captured_base, now),
                )
            intents.release_waiting_for_task(conn, task_id)  # a waiting step may now have its input
            return {
                "artifact_id": artifact_id,
                "version": version,
                "sha256": blob.sha256,
                "size_bytes": blob.size_bytes,
                "attempt_id": attempt_id,
                **({"name": stored_name} if stored_name != artifact_name else {}),
            }

        return self.store.run_idempotent(event_id, "artifact.add", operation)

    @staticmethod
    def _verdict_name(conn, task_id: str, name: str, attempt_id: str) -> str:
        """The name a verdict is kept under. A card judges only the newest version of each verdict, so a verdict saved
        as a new version of another step's verdict would hide that one, and under another kind of file it would not
        count at all. In both cases it gets the step in its name."""
        latest = conn.execute(
            "SELECT a.kind, i.step_id FROM artifacts a JOIN artifact_versions v ON v.artifact_id = a.artifact_id"
            " LEFT JOIN attempts t ON t.attempt_id = v.attempt_id"
            " LEFT JOIN dispatch_intents i ON i.intent_key = t.intent_key"
            " WHERE a.task_id = ? AND a.name = ? ORDER BY v.version DESC LIMIT 1",
            (task_id, name),
        ).fetchone()
        if latest is None:
            return name
        step_id = conn.execute(
            "SELECT i.step_id FROM attempts t JOIN dispatch_intents i ON i.intent_key = t.intent_key"
            " WHERE t.attempt_id = ?", (attempt_id,)).fetchone()["step_id"]
        if latest["kind"] == "verdict" and latest["step_id"] in (None, step_id):
            return name
        path = Path(name)
        return f"{path.stem}-{step_id.rsplit('.', 1)[-1]}{path.suffix}"

    def _maybe_warn_artifact_collision(
        self,
        conn,
        *,
        task_id: str,
        artifact_id: str,
        artifact_name: str,
        version: int,
        attempt_id: str | None,
        previous_attempt_id: str | None,
        now: str,
    ) -> None:
        if attempt_id is None or previous_attempt_id is None or previous_attempt_id == attempt_id:
            return
        other = conn.execute(
            "SELECT a.state, i.task_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            " WHERE a.attempt_id = ?",
            (previous_attempt_id,),
        ).fetchone()
        if other is None or other["task_id"] != task_id or other["state"] == "cancelled":
            return
        pair = sorted((previous_attempt_id, attempt_id))
        collision_key = f"artifact_collision:{artifact_id}:{pair[0]}:{pair[1]}"
        inserted = conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO NOTHING",
            (
                collision_key,
                json.dumps(
                    {
                        "artifact_id": artifact_id,
                        "name": artifact_name,
                        "attempts": pair,
                        "version": version,
                    },
                    sort_keys=True,
                ),
                now,
            ),
        ).rowcount
        if inserted != 1:
            return
        warning_body = (
            f"Warning: {attempt_id} uploaded {artifact_name} ({artifact_id} v{version}),"
            f" overwriting the latest version from {previous_attempt_id}."
        )
        conn.execute(
            "INSERT INTO comments (task_id, author, author_kind, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, "system", "system", warning_body, now),
        )
        _log.warning(
            "artifact collision in %s on %s (%s v%s): %s overwrote %s",
            task_id,
            artifact_name,
            artifact_id,
            version,
            attempt_id,
            previous_attempt_id,
        )
        self._usage(
            "artifact_collision",
            task_id,
            attempt_id=attempt_id,
            outcome="collision",
            detail={"version": version},
        )

    def open_artifact(self, artifact_id: str, version: int | None = None, *, attempt_id: str | None = None) -> dict:
        """Return the verified blob path. Raises ArtifactMissing or ChecksumMismatch instead of guessing."""
        if version is not None and attempt_id is not None:
            raise InvalidInput("give either version or attempt_id, not both")
        conn = self.store.conn
        if attempt_id is not None:
            if conn.execute("SELECT 1 FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone() is None:
                raise NotFound(f"artifact {artifact_id} not found")
            row = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? AND attempt_id = ?"
                " ORDER BY version DESC LIMIT 1",
                (artifact_id, attempt_id),
            ).fetchone()
            if row is None:
                if conn.execute("SELECT 1 FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone() is None:
                    raise NotFound(f"attempt {attempt_id} not found")
                raise NotFound(f"attempt {attempt_id} did not submit a version of artifact {artifact_id}")
        elif version is None:
            row = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? ORDER BY version DESC LIMIT 1",
                (artifact_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? AND version = ?", (artifact_id, version)
            ).fetchone()
        if row is None:
            raise NotFound(f"artifact {artifact_id} version {version or 'latest'} not found")
        path = verify_blob(self.store, row["sha256"])
        return {
            "artifact_id": artifact_id,
            "version": row["version"],
            "attempt_id": row["attempt_id"] if "attempt_id" in row.keys() else None,
            "path": str(path),
            "sha256": row["sha256"],
            "size_bytes": row["size_bytes"],
        }

    def export_artifact(self, artifact_id: str, version: int, dest_dir: Path | str) -> dict:
        """Copy a verified artifact version into `dest_dir` under its own name (never the hash).

        A session works on this named copy, so identical contents under different cards or names cannot be
        mixed up, and the session never has to browse the shared blob store.
        """
        opened = self.open_artifact(artifact_id, version=version)
        name = Path(self.store.conn.execute(
            "SELECT name FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()["name"]).name
        if not name or name in (".", ".."):
            raise InvalidInput("artifact has no usable file name")
        directory = Path(dest_dir).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        out = directory / name
        if out.exists():
            raise InvalidInput(f"{out.name} already exists in the destination")
        out.write_bytes(Path(opened["path"]).read_bytes())
        out.chmod(0o444)
        return {"path": str(out), "name": name, "artifact_id": artifact_id, "version": opened["version"],
                "sha256": opened["sha256"]}

    def artifact_name(self, artifact_id: str) -> str | None:
        row = self.store.conn.execute("SELECT name FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        return row["name"] if row else None

    def verdict_accepted(self, artifact_id: str, version: int) -> dict | None:
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"verdict_accepted:{artifact_id}:{version}",)
        ).fetchone()
        return json.loads(row["value"]) if row else None

    def accept_verdict(
        self, artifact_id: str, version: int, note: str = "", event_id: str | None = None, *,
        surface: str = "ui", superseded_by: str | None = None, user_said: str | None = None,
    ) -> dict:
        """Record that a verdict version is accepted, with who accepted it, through which surface, and why.

        Anything but the page (`cli`, or `api` for a client that does not say what it is) counts as the coordinator.
        It may accept a verdict that is not a full pass only when a
        later passing or accepted verdict on the same card supersedes it, or when it relays the user's words.
        """
        if not isinstance(note, str):
            raise InvalidInput("note must be text")
        note = note.strip()
        if surface not in VERDICT_ACCEPT_SURFACES:
            raise InvalidInput(f"surface must be one of {', '.join(VERDICT_ACCEPT_SURFACES)}")
        if user_said is not None and not isinstance(user_said, str):
            raise InvalidInput("user_said must be text")
        if not (user_said or "").strip():
            user_said = None
        superseding = _parse_verdict_ref(superseded_by) if superseded_by is not None else None
        if superseding is not None and user_said is not None:
            raise InvalidInput("give either superseded_by or user_said, not both")

        def operation() -> dict:
            conn = self.store.conn
            artifact = conn.execute(
                "SELECT task_id, name, kind FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            if artifact is None:
                raise NotFound(f"artifact {artifact_id} not found")
            if artifact["kind"] != "verdict":
                raise InvalidInput("only verdict artifacts can be accepted")
            accepted = self.verdict_accepted(artifact_id, version)
            if accepted is None:
                opened = self.open_artifact(artifact_id, version)
                failing, total = views.verdict_counts(Path(opened["path"]))
                if superseding is not None:
                    self._check_supersede(artifact["task_id"], artifact_id, version, *superseding)
                    grounds = "superseded"
                elif user_said is not None:
                    grounds = "on_behalf"
                else:
                    grounds = "judged"
                    if surface != "ui" and failing:  # only the page counts as the user's own click
                        raise UserDecisionRequired(
                            f"{artifact['name']} v{version} has {failing} of {total} criteria not pass; only the user"
                            " judges it. Name a later passing verdict on this card (--superseded-by A-n:v) or relay"
                            " the user's words (--user-said)"
                        )
                now = utc_now()
                accepted = {
                    "by": "user" if surface == "ui" else "coordinator", "surface": surface, "at": now,
                    "failing": failing, "total": total, "note": note, "grounds": grounds,
                }
                source = ""
                if superseding is not None:
                    accepted["superseded_by"] = f"{superseding[0]}:{superseding[1]}"
                    source = f"Superseded by {superseding[0]} v{superseding[1]}"
                elif user_said is not None:
                    accepted["user_said"] = user_said
                    source = f"Accepted by coordinator on your behalf: '{user_said}'"
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (f"verdict_accepted:{artifact_id}:{version}", json.dumps(accepted), now),
                )
                body = f"Accepted {artifact['name']} v{version} ({failing} of {total} criteria not pass)"
                for part in (source, note):
                    if part:
                        body += f"\n\n{part}"
                conn.execute(
                    "INSERT INTO comments (task_id, author, author_kind, body, created_at) VALUES (?, ?, ?, ?, ?)",
                    (artifact["task_id"], accepted["by"], "user", body, now),
                )
                self._touch_task(artifact["task_id"])
            return {"artifact_id": artifact_id, "version": version, "accepted": accepted}

        return self.store.run_idempotent(event_id, "artifact.accept", operation)

    def _check_supersede(self, task_id: str, artifact_id: str, version: int, later_id: str, later_version: int) -> None:
        """Refuse unless `later_id`:`later_version` is a verdict on the same card, created later, that passed in full
        or was already accepted."""
        conn = self.store.conn
        later = conn.execute(
            "SELECT a.task_id, a.kind, a.seq, v.created_at FROM artifacts a JOIN artifact_versions v"
            " ON v.artifact_id = a.artifact_id WHERE a.artifact_id = ? AND v.version = ?",
            (later_id, later_version),
        ).fetchone()
        if later is None:
            raise NotFound(f"verdict {later_id} v{later_version} not found")
        own = conn.execute(
            "SELECT a.seq, v.created_at FROM artifacts a JOIN artifact_versions v ON v.artifact_id = a.artifact_id"
            " WHERE a.artifact_id = ? AND v.version = ?",
            (artifact_id, version),
        ).fetchone()
        name = f"{later_id} v{later_version}"
        if later["kind"] != "verdict" or later["task_id"] != task_id:
            raise UserDecisionRequired(f"{name} is not a verdict on this card, so it supersedes nothing here")
        if later_id == artifact_id:
            is_later = later_version > version
        else:
            is_later = (later["created_at"], later["seq"]) > (own["created_at"], own["seq"])
        if not is_later:
            raise UserDecisionRequired(f"{name} is not newer than the verdict it would supersede")
        if self.verdict_accepted(later_id, later_version) is None:
            failing, _total = views.verdict_counts(Path(self.open_artifact(later_id, later_version)["path"]))
            if failing:
                raise UserDecisionRequired(f"{name} is neither a full pass nor accepted, so only the user can judge")

    def apply_diff_artifact(
        self, artifact_id: str, version: int, event_id: str | None = None, *, check: bool = False,
    ) -> dict:
        """Apply a verified `diff` artifact version to the card's checkout and record a system comment."""
        if event_id is not None and not check:
            seen = self.store.conn.execute(
                "SELECT kind, result_json FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if seen is not None:
                if seen["kind"] != "artifact.apply":
                    raise EventConflict(
                        f"event id {event_id!r} was already used for {seen['kind']!r}, not 'artifact.apply'"
                    )
                return json.loads(seen["result_json"])

        artifact = self.store.conn.execute(
            "SELECT artifact_id, task_id, name, kind FROM artifacts WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
        if artifact is None:
            raise NotFound(f"artifact {artifact_id} not found")
        if artifact["kind"] != "diff":
            raise InvalidInput(f"artifact {artifact_id} has kind {artifact['kind']!r}; only 'diff' artifacts can be applied")

        opened = self.open_artifact(artifact_id, version=version)
        checkout = self.repo_checkout_path(artifact["task_id"])
        if checkout is None:
            raise InvalidInput("no checkout of this repository exists on this machine")

        patch_bytes = Path(opened["path"]).read_bytes()
        if check:
            return apply_diff.check_patch(checkout, patch_bytes)
        result: dict = {}

        def record_applied(files: list[str]) -> None:
            nonlocal result
            message = "Other uncommitted changes were left alone."
            shown = ", ".join(
                json.dumps(path) if any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in path) else path
                for path in files
            )
            comment_body = f"Applied {artifact['name']} v{opened['version']} to the checkout. Files: {shown}. {message}"

            def record() -> dict:
                self.store.conn.execute(
                    "INSERT INTO comments (task_id, author, author_kind, body, created_at) VALUES (?, ?, ?, ?, ?)",
                    (artifact["task_id"], "system", "system", comment_body, utc_now()),
                )
                return {"applied": True, "files": files, "message": message}

            result = self.store.run_idempotent(event_id, "artifact.apply", record)

        apply_diff.apply_patch(checkout, patch_bytes, on_applied=record_applied)
        return result

    def unreferenced_blobs(self) -> set[str]:
        """Blob files no artifact version points to (left by a crash between copy and commit)."""
        referenced = {r["sha256"] for r in self.store.conn.execute("SELECT sha256 FROM artifact_versions")}
        return list_blob_hashes(self.store) - referenced

    # ---- internals ------------------------------------------------------------------------

    def _require_task(self, task_id: str):
        row = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"task {task_id} not found")
        return row

    def _touch_task(self, task_id: str) -> None:
        self.store.conn.execute(
            "UPDATE tasks SET revision = revision + 1, updated_at = ? WHERE task_id = ?", (utc_now(), task_id)
        )

    def _require_user_step(self, task_id: str, step_id: str) -> None:
        if not isinstance(step_id, str) or not step_id.strip():
            raise InvalidInput("step_id must be a non-empty string")
        step = self.store.conn.execute(
            "SELECT task_id, role FROM steps WHERE step_id = ?", (step_id,)
        ).fetchone()
        if step is None or step["task_id"] != task_id:
            raise NotFound(f"step {step_id} does not belong to task {task_id}")
        if step["role"] != "user":
            raise InvalidInput(f"step {step_id} has role {step['role']!r}; only user steps can be marked done")

    def _require_step_can_be_marked_done(self, task_id: str, step_id: str, note: str) -> None:
        """A user step can always be marked done. A step of another role only when nobody was ever sent it (no
        attempt for any of its intents, cancelled ones included) and a note says what was done instead."""
        if not isinstance(step_id, str) or not step_id.strip():
            raise InvalidInput("step_id must be a non-empty string")
        step = self.store.conn.execute(
            "SELECT task_id, role FROM steps WHERE step_id = ?", (step_id,)
        ).fetchone()
        if step is None or step["task_id"] != task_id:
            raise NotFound(f"step {step_id} does not belong to task {task_id}")
        if step["role"] == "user":
            return
        attempted = self.store.conn.execute(
            "SELECT 1 FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            " WHERE i.step_id = ? LIMIT 1", (step_id,),
        ).fetchone()
        if attempted is not None:
            raise InvalidInput(
                f"step {step_id} has role {step['role']!r} and was already sent; only a step nobody was sent"
                " can be marked done"
            )
        if not note:
            raise InvalidInput(f"step {step_id} has role {step['role']!r}; say in a note what was done instead")

    def step_done(self, step_id: str) -> dict | None:
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"step_done:{step_id}",)
        ).fetchone()
        return json.loads(row["value"]) if row else None

    def complete_user_step(
        self,
        task_id: str,
        step_id: str,
        created_by: str = "user",
        note: str = "",
        decision_revision: int | None = None,
        event_id: str | None = None,
    ) -> dict:
        """Mark a user step done without starting any agent. Idempotent if already done.

        A step of another role can be marked done the same way, with a note, while it has never had an attempt
        (the coordinator did it by hand)."""
        if not isinstance(created_by, str) or not created_by.strip() or len(created_by.strip()) > 80:
            raise InvalidInput("created_by must be 1 to 80 characters")
        if note is None:
            note = ""
        if not isinstance(note, str):
            raise InvalidInput("note must be text")
        clean_note = note.strip()
        if len(clean_note) > 500:
            raise InvalidInput("note must be at most 500 characters")
        if decision_revision is not None and (isinstance(decision_revision, bool) or not isinstance(decision_revision, int)):
            raise InvalidInput("decision_revision must be an integer")

        def operation() -> dict:
            self._require_task(task_id)
            intents.require_open_task(self.store.conn, task_id)
            existing = self.step_done(step_id) if isinstance(step_id, str) else None
            if existing is not None:
                self._require_step(task_id, step_id)
                return {"task_id": task_id, "step_id": step_id, "done": existing}
            self._require_step_can_be_marked_done(task_id, step_id, clean_note)
            now = utc_now()
            record = {
                "at": now,
                "by": created_by.strip(),
                "decision_revision": decision_revision,
                "note": clean_note,
            }
            self.store.conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (f"step_done:{step_id}", json.dumps(record, sort_keys=True), now),
            )
            self._touch_task(task_id)
            self._usage("step_done", task_id, step_id=step_id)
            return {"task_id": task_id, "step_id": step_id, "done": record}

        return self.store.run_idempotent(event_id, "step.done", operation)

    # ---- decisions, intents, attempts (milestone 3) ---------------------------------------

    def record_decision(
        self,
        task_id: str,
        text: str,
        created_by: str = "user",
        event_id: str | None = None,
        expected_revision: int | None = None,
        viewed_artifacts: list[dict] | None = None,
        step_id: str | None = None,
    ) -> dict:
        def operation() -> dict:
            self._require_task(task_id)
            self._check_view(task_id, expected_revision, viewed_artifacts)
            if step_id is not None:
                self._require_user_step(task_id, step_id)
            result = intents.record_decision(self.store.conn, task_id, text, created_by, step_id=step_id)
            if step_id is not None:
                now = utc_now()
                record = {
                    "at": now,
                    "by": created_by.strip() or "user",
                    "decision_revision": result["revision"],
                    "note": "",
                }
                self.store.conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (f"step_done:{step_id}", json.dumps(record, sort_keys=True), now),
                )
            self._touch_task(task_id)
            return result

        return self.store.run_idempotent(event_id, "decision.record", operation)

    def submit_intent(
        self,
        task_id: str,
        step_id: str,
        target: dict,
        inputs: list[dict] | None = None,
        decision_revision: int | None = None,
        producer_intent: str | None = None,
        created_by: str = "user",
        event_id: str | None = None,
        inherit_producer_inputs: bool = False,
    ) -> dict:
        """Register what to send and to whom. The same bundle always maps to the same intent key."""

        def operation() -> dict:
            self._require_task(task_id)
            peers.require_no_wait_on_peer(self.store.conn, step_id, producer_intent)
            created = intents.create_intent(
                self.store.conn,
                task_id=task_id,
                step_id=step_id,
                decision_revision=decision_revision,
                inputs=inputs or [],
                target=target,
                producer_intent=producer_intent,
                created_by=created_by,
                role_brief=self._brief_for_step(step_id),
                inherit_producer_inputs=inherit_producer_inputs,
            )
            view = intents.intent_view(self.store.conn, created["intent_key"])
            if created["created"]:
                self._usage("dispatch_submitted", task_id, step_id=step_id)
            return {
                "intent_key": created["intent_key"],
                "created": created["created"],
                "status": view["status"],
                "attempt_ids": [a["attempt_id"] for a in view["attempts"]],
            }

        return self.store.run_idempotent(event_id, "intent.submit", operation)

    def decide_and_dispatch(
        self,
        task_id: str,
        step_id: str,
        decision_text: str,
        target: dict,
        event_id: str,
        inputs: list[dict] | None = None,
        producer_intent: str | None = None,
        created_by: str = "user",
        expected_revision: int | None = None,
        viewed_artifacts: list[dict] | None = None,
    ) -> dict:
        """Save the decision and the delivery request in ONE transaction.

        `event_id` is the id of the user's click and is required: pressing the button twice repeats the
        same id, so the second press returns the first result instead of creating another decision.
        """

        def operation() -> dict:
            self._require_task(task_id)
            self._check_view(task_id, expected_revision, viewed_artifacts)
            conn = self.store.conn
            peers.require_no_wait_on_peer(conn, step_id, producer_intent)
            decision = intents.record_decision(conn, task_id, decision_text, created_by, step_id=step_id)
            self._touch_task(task_id)
            created = intents.create_intent(
                conn,
                task_id=task_id,
                step_id=step_id,
                decision_revision=decision["revision"],
                inputs=inputs or [],
                target=target,
                producer_intent=producer_intent,
                created_by=created_by,
                role_brief=self._brief_for_step(step_id),
            )
            view = intents.intent_view(conn, created["intent_key"])
            self._usage("dispatch_submitted", task_id, step_id=step_id)
            return {
                "decision_revision": decision["revision"],
                "intent_key": created["intent_key"],
                "status": view["status"],
                "attempt_ids": [a["attempt_id"] for a in view["attempts"]],
            }

        return self.store.run_idempotent(event_id, "decision.dispatch", operation)

    def get_intent(self, intent_key: str) -> dict:
        return intents.intent_view(self.store.conn, intent_key)

    def get_attempt(self, attempt_id: str) -> dict:
        return intents.attempt_view(self.store.conn, attempt_id)

    def evaluate_waiting(self) -> int:
        """Release every waiting intent whose condition is now met. Plain code, no model call."""
        with self.store.transaction() as conn:
            keys = [r["intent_key"] for r in conn.execute(
                "SELECT intent_key FROM dispatch_intents WHERE status = 'waiting'"
            )]
            return sum(1 for key in keys if intents.try_release(conn, key))

    def quota_read_needed(self, now: datetime) -> bool:
        return intents.quota_read_needed(self.store.conn, self.agent_registry, now)

    def claim_next(self, worker_id: str, reading: QuotaReading | None = None, now: datetime | None = None) -> dict | None:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'dispatch_enabled'").fetchone()
            if row is not None and row["value"] != "1":
                return None  # checked inside the claim's own transaction: a pause cannot be raced
            return intents.claim_next(conn, worker_id, self.agent_registry, reading, now)

    def transition_attempt(self, attempt_id: str, to_state: str, evidence: dict, *,
                           require_queued: bool = False, expected_state: str | None = None) -> dict:
        with self.store.transaction() as conn:
            if require_queued or expected_state is not None:
                row = conn.execute("SELECT state FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
                if row is None:
                    raise NotFound(f"attempt {attempt_id} not found")
                if require_queued and row["state"] != "queued":
                    raise intents.NotStalled("the attempt is no longer queued")
                if expected_state is not None and row["state"] != expected_state:
                    raise InvalidTransition(f"attempt {attempt_id} changed while waiting for the host")
            intents.transition(conn, attempt_id, to_state, evidence)
            view = intents.attempt_view(conn, attempt_id)
            if to_state == "succeeded":
                intents.release_waiting_for_task(conn, view["task_id"])
            self._usage("attempt_state", view["task_id"], step_id=view["step_id"], attempt_id=attempt_id, outcome=to_state)
            if to_state == "failed" and evidence.get("cause") == "quota":
                self._usage("model_quota_limit", view["task_id"], step_id=view["step_id"],
                            attempt_id=attempt_id, outcome="failed")
            if to_state == "running":
                try:
                    queued = next(e for e in reversed(view["events"]) if e["to"] == "queued")
                    observed = view["events"][-1]
                    seconds = (datetime.fromisoformat(observed["at"]) - datetime.fromisoformat(queued["at"])).total_seconds()
                    self._usage("dispatch_timing", view["task_id"], step_id=view["step_id"], attempt_id=attempt_id,
                                outcome="queued_to_running_observed", duration_ms=max(0, int(seconds * 1000)))
                except Exception:  # noqa: BLE001 - measuring time must not roll back a transition
                    pass
            return view

    def withdraw_attempt(self, attempt_id: str) -> dict:
        return self.transition_attempt(
            attempt_id, "cancelled", {"reason": "withdrawn", "via": "user", "delivered": "no"},
            require_queued=True,
        )

    def complete_attempt(self, attempt_id: str, outcome: str, evidence: dict) -> dict:
        """Record the outcome reported by the session (for example a worker_done report)."""
        if outcome not in ("succeeded", "failed"):
            raise InvalidInput("outcome must be 'succeeded' or 'failed'")
        return self.transition_attempt(attempt_id, outcome, evidence)

    def accept_result(self, attempt_id: str, note: str = "", event_id: str | None = None, *,
                      keep_worktree: bool = False) -> dict:
        if not isinstance(note, str):
            raise InvalidInput("note must be text")
        if not isinstance(keep_worktree, bool):
            raise InvalidInput("keep_worktree must be a boolean")

        def operation() -> dict:
            conn = self.store.conn
            attempt = intents.attempt_view(conn, attempt_id)
            if attempt["state"] != "failed":
                raise InvalidInput("only a failed attempt's result can be accepted")
            latest = intents.latest_step_attempt(conn, attempt["step_id"])
            if latest is None or latest["attempt_id"] != attempt_id:
                raise InvalidInput("only the latest attempt of an existing step can be accepted")
            accepted = attempt["result_accepted"]
            if accepted is None:
                now = utc_now()
                accepted = {"by": "user", "at": now, "note": note.strip()}
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (f"result_accepted:{attempt_id}", json.dumps(accepted), now),
                )
                conn.execute("DELETE FROM settings WHERE key = ?", (f"session_retry:{attempt_id}",))
                intents.release_waiting_for_task(conn, attempt["task_id"])
                self._touch_task(attempt["task_id"])
            copy = attempt_worktrees.get(conn, attempt_id)
            if keep_worktree and copy is not None and copy["state"] != "removed":
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, '1', ?)",
                    (f"keepopen:{attempt_id}", utc_now()),
                )
            unblocked = intents.lift_accepted_failure_block(conn, self.agent_registry, attempt)
            return {"attempt_id": attempt_id, "accepted": accepted, "profile_unblocked": unblocked}

        return self.store.run_idempotent(event_id, "attempt.accept_result", operation)

    def resend(self, intent_key: str, created_by: str = "user", confirm_unknown: bool = False, event_id: str | None = None) -> dict:
        def operation() -> dict:
            return intents.resend(self.store.conn, intent_key, created_by, confirm_unknown=confirm_unknown)

        return self.store.run_idempotent(event_id, "intent.resend", operation)

    def resend_attempt(self, attempt_id: str, event_id: str | None = None) -> dict:
        def operation() -> dict:
            conn = self.store.conn
            row = conn.execute("SELECT intent_key FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise NotFound(f"attempt {attempt_id} not found")
            return intents.resend(conn, row["intent_key"], "user", from_attempt=attempt_id)

        return self.store.run_idempotent(event_id, "attempt.resend", operation)

    def attempts_in_states(self, states: tuple[str, ...], older_than_seconds: float | None = None) -> list[dict]:
        marks = ",".join("?" for _ in states)
        rows = self.store.conn.execute(
            f"SELECT attempt_id, state, updated_at FROM attempts WHERE state IN ({marks}) ORDER BY seq", states
        ).fetchall()
        views = []
        for row in rows:
            if older_than_seconds is not None and row["state"] == "claimed":
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["updated_at"])).total_seconds()
                if age < older_than_seconds:
                    continue
            view = intents.attempt_view(self.store.conn, row["attempt_id"])
            if view["state"] in states:
                views.append(view)
        return views

    def check_attempt_inputs(self, attempt_id: str) -> dict:
        """Verify, right before sending, that the inputs are still the ones the user decided on."""
        view = intents.attempt_view(self.store.conn, attempt_id)
        revision = view["decision_revision"]
        if revision is not None:
            latest = intents.superseding_decision_revision(self.store.conn, view["task_id"], view["step_id"], revision)
            if latest is not None:
                return {"ok": False, "kind": "stale", "code": "stale_input",
                        "reason": f"decision {revision} was superseded by {latest}"}
        if self._step_already_answered(attempt_id, view["step_id"]):
            return {"ok": False, "kind": "stale", "code": "stale_input", "reason": "step already has a result"}
        for ref in view["resolved_inputs"]:
            row = self.store.conn.execute(
                "SELECT sha256 FROM artifact_versions WHERE artifact_id = ? AND version = ?",
                (ref["artifact_id"], ref["version"]),
            ).fetchone()
            if row is None:
                return {"ok": False, "kind": "blocked", "code": "input_missing", "reason": "artifact version is not recorded"}
            try:
                verify_blob(self.store, row["sha256"])
            except ArtifactMissing:
                return {"ok": False, "kind": "blocked", "code": "input_missing", "reason": "artifact file is missing"}
            except ChecksumMismatch:
                return {"ok": False, "kind": "blocked", "code": "input_corrupt", "reason": "artifact content changed"}
        return {"ok": True}

    def _step_already_answered(self, attempt_id: str, step_id: str) -> bool:
        """True when the step is voided or marked done, or another attempt on it succeeded while this one waited.

        A success recorded before this attempt's intent was created does not count: the coordinator sent the step
        again on purpose after reading that result. (Only the latest attempt can have its failed result accepted,
        so an accepted failure cannot happen while this one waits.) The attempt never counts against itself."""
        conn = self.store.conn
        step = conn.execute("SELECT voided_at FROM steps WHERE step_id = ?", (step_id,)).fetchone()
        if step is None or step["voided_at"]:
            return True
        if conn.execute("SELECT 1 FROM settings WHERE key = ?", (f"step_done:{step_id}",)).fetchone():
            return True
        return conn.execute(
            "SELECT 1 FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            " JOIN attempt_events e ON e.attempt_id = a.attempt_id AND e.to_state = 'succeeded'"
            " WHERE i.step_id = ? AND a.attempt_id != ? AND a.state = 'succeeded'"
            " AND e.created_at >= (SELECT i2.created_at FROM attempts a2"
            " JOIN dispatch_intents i2 ON i2.intent_key = a2.intent_key WHERE a2.attempt_id = ?) LIMIT 1",
            (step_id, attempt_id, attempt_id),
        ).fetchone() is not None

    def reject_attempt_inputs(self, attempt_id: str, check: dict) -> dict:
        """Close an attempt whose inputs are no longer valid. Nothing was sent to any session."""
        evidence = {"code": check["code"], "reason": check["reason"], "delivered": "no"}
        with self.store.transaction() as conn:
            view = intents.attempt_view(conn, attempt_id)
            if check["kind"] == "stale":
                intents.transition(conn, attempt_id, "cancelled", evidence)
                intents.mark_intent(conn, view["intent_key"], "stale", check["reason"])
            else:
                intents.transition(conn, attempt_id, "failed", evidence)
                intents.mark_intent(conn, view["intent_key"], "blocked", check["reason"])
            return intents.attempt_view(conn, attempt_id)

    def step_role(self, task_id: str, step_id: str) -> str | None:
        row = self.store.conn.execute(
            "SELECT role FROM steps WHERE task_id = ? AND step_id = ?", (task_id, step_id)
        ).fetchone()
        return row["role"] if row else None

    def event_recorded(self, event_id: str) -> bool:
        """Whether a request with this event id was already carried out, so repeating it returns the first result."""
        return self.store.conn.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone() is not None

    def artifact_kind(self, artifact_id: str) -> str | None:
        row = self.store.conn.execute("SELECT kind FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        return row["kind"] if row is not None else None

    def default_dispatch_inputs(self, task_id: str, step_role: str | None = None) -> list[dict]:
        """Return latest versions of default card artifacts for a dispatch, ordered by artifacts.seq."""
        self._require_task(task_id)
        kinds = DEFAULT_DISPATCH_INPUT_KINDS + (("diff",) if step_role == "verifier" else ())
        marks = ",".join("?" for _ in kinds)
        rows = self.store.conn.execute(
            f"SELECT a.artifact_id, a.kind, v.version, v.created_by FROM artifacts a"
            f" JOIN artifact_versions v ON v.artifact_id = a.artifact_id"
            f" WHERE a.task_id = ? AND a.kind IN ({marks})"
            f" AND v.version = (SELECT MAX(version) FROM artifact_versions WHERE artifact_id = a.artifact_id)"
            f" ORDER BY a.seq",
            (task_id, *kinds),
        ).fetchall()
        has_board_diff = any(r["kind"] == "diff" and r["created_by"] == "board" for r in rows)
        return [
            {"artifact_id": r["artifact_id"], "version": r["version"]}
            for r in rows
            if not has_board_diff or r["kind"] != "diff" or r["created_by"] == "board"
        ]

    def attempt_context(self, attempt_id: str) -> dict:
        """Everything a prompt for this attempt needs: task, step, decision text and pinned input versions."""
        view = intents.attempt_view(self.store.conn, attempt_id)
        conn = self.store.conn
        task = self._require_task(view["task_id"])
        step = conn.execute("SELECT * FROM steps WHERE step_id = ?", (view["step_id"],)).fetchone()
        decision = None
        prior_decisions: list[dict] = []
        if view["decision_revision"] is not None:
            row = conn.execute(
                "SELECT revision, text FROM decisions WHERE task_id = ? AND revision = ?",
                (view["task_id"], view["decision_revision"]),
            ).fetchone()
            decision = {"revision": row["revision"], "text": row["text"]} if row else None
            prior_rows = conn.execute(
                "SELECT revision, text FROM decisions WHERE task_id = ? AND revision < ? ORDER BY revision",
                (view["task_id"], view["decision_revision"]),
            ).fetchall()
            prior_decisions = [{"revision": r["revision"], "text": r["text"]} for r in prior_rows]
        return {
            "task_id": task["task_id"],
            "task_title": task["title"],
            "step": {
                "position": step["position"],
                "title": step["title"],
                "role": step["role"],
                "acceptance": json.loads(step["acceptance_json"]),
            },
            "decision": decision,
            "prior_decisions": prior_decisions,
            "inputs": view["resolved_inputs"],
            "peer": peers.prompt_context(conn, view["step_id"]),
        }

    def _check_view(self, task_id: str, expected_revision: int | None, viewed: list[dict] | None) -> None:
        """Refuse a write made from a stale view. Artifact changes are reported before the bare revision."""
        conn = self.store.conn
        changed = []
        for ref in viewed or []:
            row = conn.execute(
                "SELECT MAX(v.version) AS current FROM artifact_versions v JOIN artifacts a"
                " ON a.artifact_id = v.artifact_id WHERE a.task_id = ? AND v.artifact_id = ?",
                (task_id, ref.get("artifact_id")),
            ).fetchone()
            if row is None or row["current"] is None:
                raise InvalidInput(f"artifact {ref.get('artifact_id')} is not on task {task_id}")
            if row["current"] > int(ref.get("version", 0)):
                changed.append(
                    {"artifact_id": ref["artifact_id"], "viewed_version": int(ref["version"]), "current_version": row["current"]}
                )
        if changed:
            raise InputChanged("an artifact has a newer version than the one you reviewed", {"changed": changed})
        if expected_revision is not None:
            current = conn.execute("SELECT revision FROM tasks WHERE task_id = ?", (task_id,)).fetchone()["revision"]
            if current != expected_revision:
                raise RevisionConflict("the card changed after you loaded it", {"current_revision": current})

    # ---- comments and capabilities (milestone 2) ------------------------------------------

    def add_comment(
        self, task_id: str, body: str, author: str, author_kind: str = "user", event_id: str | None = None
    ) -> dict:
        """Store a comment. A comment never starts anything: no intent, no attempt, no revision bump."""
        if author_kind not in ("user", "agent", "system"):
            raise InvalidInput("author_kind must be user, agent or system")
        text = body.strip()
        if not text or len(text) > 10000:
            raise InvalidInput("comment must be 1 to 10000 characters")
        if not author.strip() or len(author) > 80:
            raise InvalidInput("author must be 1 to 80 characters")

        def operation() -> dict:
            self._require_task(task_id)
            cursor = self.store.conn.execute(
                "INSERT INTO comments (task_id, author, author_kind, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (task_id, author.strip(), author_kind, text, utc_now()),
            )
            return {"comment_id": cursor.lastrowid}

        return self.store.run_idempotent(event_id, "comment.add", operation)

    def issue_capability(
        self, task_id: str, scope: str, attempt_id: str | None = None, label: str = "", ttl_seconds: int = 3600
    ) -> str:
        """Create a narrow token for one session on one card. Only its hash is stored; the raw token is returned once."""
        if scope not in ("read", "comment"):
            raise InvalidInput("scope must be 'read' or 'comment'")
        raw = secrets.token_urlsafe(24)
        while raw.startswith("-"):
            raw = secrets.token_urlsafe(24)
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
        with self.store.transaction() as conn:
            self._require_task(task_id)
            conn.execute(
                "INSERT INTO capabilities (token_hash, task_id, attempt_id, scope, label, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_hash_token(raw), task_id, attempt_id, scope, label[:80], utc_now(), expires),
            )
        return raw

    def write_capability(self, task_id: str, attempt_id: str, label: str, ttl_seconds: int = 8 * 3600) -> str:
        """The token an agent uses to add artifacts to its card and complete its attempt over HTTP.

        Derived from a secret that stays in this database, so the same attempt always gets the same token: the prompt
        carries it, and a replayed send must rebuild exactly the same prompt. Only the hash is stored."""
        with self.store.transaction() as conn:
            self._require_task(task_id)
            row = conn.execute("SELECT value FROM settings WHERE key = 'capsecret'").fetchone()
            if row is None:
                secret = secrets.token_hex(32)
                conn.execute("INSERT INTO settings (key, value, updated_at) VALUES ('capsecret', ?, ?)", (secret, utc_now()))
            else:
                secret = row["value"]
            digest = hmac.new(bytes.fromhex(secret), f"write:{task_id}:{attempt_id}".encode(), hashlib.sha256).digest()
            raw = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
            while raw.startswith("-"):
                digest = hmac.new(bytes.fromhex(secret), digest, hashlib.sha256).digest()
                raw = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
            expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
            conn.execute(
                "INSERT INTO capabilities (token_hash, task_id, attempt_id, scope, label, created_at, expires_at)"
                " VALUES (?, ?, ?, 'write', ?, ?, ?)"
                " ON CONFLICT (token_hash) DO UPDATE SET expires_at = excluded.expires_at",
                (_hash_token(raw), task_id, attempt_id, label[:80], utc_now(), expires),
            )
        return raw

    def verify_capability(self, raw: str) -> dict | None:
        row = self.store.conn.execute(
            "SELECT * FROM capabilities WHERE token_hash = ?", (_hash_token(raw),)
        ).fetchone()
        if row is None or datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            return None
        return {"task_id": row["task_id"], "scope": row["scope"], "attempt_id": row["attempt_id"], "label": row["label"]}

    def artifact_task(self, artifact_id: str) -> str | None:
        row = self.store.conn.execute("SELECT task_id FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        return row["task_id"] if row else None

    # ---- role briefs, repo knowledge, dispatch switch (milestone 5) -----------------------

    def _brief_for_step(self, step_id: str) -> dict | None:
        row = self.store.conn.execute("SELECT role FROM steps WHERE step_id = ?", (step_id,)).fetchone()
        return self.briefs.snapshot(row["role"]) if row else None

    def get_role_brief(self, sha256: str) -> str | None:
        row = self.store.conn.execute("SELECT text FROM role_briefs WHERE sha256 = ?", (sha256,)).fetchone()
        return row["text"] if row else None

    def add_repo_note(
        self,
        repo_path: Path | str,
        kind: str,
        key: str,
        summary: str,
        doc_relpath: str | None = None,
        evidence_artifact_id: str | None = None,
        created_by: str = "user",
        run: list[str] | None = None,
    ) -> dict:
        """Record long-lived repo knowledge (a convention or a verified tool) with a pointer to its document.

        The document's hash and the repo's HEAD commit at this moment are stored, so later readers can tell
        whether it changed. A new note under the same (kind, key) replaces the active one; history is kept.
        A tool note whose key starts with `check:` may also store an approved argument list (`run`, no shell).
        """
        if kind not in ("convention", "tool"):
            raise InvalidInput("kind must be 'convention' or 'tool'")
        clean_key = key.strip()
        if not clean_key or not summary.strip():
            raise InvalidInput("key and summary must not be empty")
        command_json: str | None = None
        if run is not None:
            if kind != "tool" or not clean_key.startswith(CHECK_NOTE_PREFIX) or not clean_key[len(CHECK_NOTE_PREFIX):].strip():
                raise InvalidInput("a check command is only allowed on a 'tool' note whose key starts with 'check:'")
            command_json = json.dumps(_validate_run_command(run))
        ref = repos.resolve_repo(self.store, repo_path)
        doc_sha = commit = None
        if doc_relpath is not None:
            if Path(doc_relpath).is_absolute() or ".." in Path(doc_relpath).parts:
                raise InvalidInput("doc_relpath must be a relative path inside the repo")
            doc = _doc_inside(Path(ref.checkout_path), doc_relpath)
            if doc is None or not doc.is_file():
                raise InvalidInput(f"document not found inside the checkout: {doc_relpath}")
            doc_sha = hashlib.sha256(doc.read_bytes()).hexdigest()
            commit = repos._git(Path(ref.checkout_path), "rev-parse", "HEAD")
        with self.store.transaction() as conn:
            if evidence_artifact_id is not None:
                owner = conn.execute(
                    "SELECT t.repo_id FROM artifacts a JOIN tasks t ON t.task_id = a.task_id WHERE a.artifact_id = ?",
                    (evidence_artifact_id,),
                ).fetchone()
                if owner is None or owner["repo_id"] != ref.repo_id:
                    raise InvalidInput("evidence artifact must belong to a card of this repo")
            conn.execute(
                "UPDATE repo_notes SET active = 0 WHERE repo_id = ? AND kind = ? AND note_key = ? AND active = 1",
                (ref.repo_id, kind, clean_key),
            )
            cursor = conn.execute(
                "INSERT INTO repo_notes (repo_id, kind, note_key, summary, doc_relpath, doc_sha256, doc_commit,"
                " evidence_artifact_id, verified_at, created_by, command_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ref.repo_id, kind, clean_key, summary.strip(), doc_relpath, doc_sha, commit,
                 evidence_artifact_id, utc_now(), created_by, command_json),
            )
        return {"note_id": cursor.lastrowid, "repo_id": ref.repo_id, "doc_sha256": doc_sha}

    def repo_checks(self, task_id: str) -> list[dict]:
        """Approved check commands for the task's repo (active notes only; key and label only, never the command)."""
        task = self._require_task(task_id)
        rows = self.store.conn.execute(
            "SELECT note_key, summary FROM repo_notes"
            " WHERE repo_id = ? AND active = 1 AND kind = 'tool'"
            " AND note_key LIKE 'check:%' AND command_json IS NOT NULL"
            " ORDER BY note_key",
            (task["repo_id"],),
        ).fetchall()
        return [{"key": r["note_key"], "label": r["summary"]} for r in rows]

    def resolve_repo_check(self, task_id: str, check_key: str) -> list[str]:
        """Resolve an approved check key for the task's repo to its stored argument list."""
        task = self._require_task(task_id)
        if not isinstance(check_key, str) or not check_key.startswith(CHECK_NOTE_PREFIX):
            raise UnknownCheck(f"unknown check command {check_key!r}")
        row = self.store.conn.execute(
            "SELECT command_json FROM repo_notes"
            " WHERE repo_id = ? AND active = 1 AND kind = 'tool' AND note_key = ? AND command_json IS NOT NULL",
            (task["repo_id"], check_key),
        ).fetchone()
        if row is None:
            raise UnknownCheck(f"unknown check command {check_key!r} for this repository")
        return _validate_run_command(json.loads(row["command_json"]))

    def repo_knowledge(self, task_id: str) -> list[dict]:
        """Active notes of the task's own repo only, each with a status against the document on disk.

        status: ok (hash unchanged), stale (the document changed since it was verified), missing (file is
        gone), unverifiable (no checkout of the repo is available here), or none (the note has no document).
        """
        task = self._require_task(task_id)
        conn = self.store.conn
        checkouts = [Path(r["path"]) for r in conn.execute(
            "SELECT path FROM checkouts WHERE repo_id = ? ORDER BY checkout_id", (task["repo_id"],))]
        usable = [c for c in checkouts if c.is_dir()]
        notes = []
        for row in conn.execute(
            "SELECT * FROM repo_notes WHERE repo_id = ? AND active = 1 ORDER BY kind, note_key", (task["repo_id"],)
        ):
            status = "none"
            if row["doc_relpath"]:
                if not usable:
                    status = "unverifiable"
                else:
                    doc = _doc_inside(usable[0], row["doc_relpath"])
                    if doc is None or not doc.is_file():
                        status = "missing"
                    else:
                        status = "ok" if hashlib.sha256(doc.read_bytes()).hexdigest() == row["doc_sha256"] else "stale"
            notes.append({
                "kind": row["kind"], "key": row["note_key"], "summary": row["summary"],
                "doc_relpath": row["doc_relpath"], "doc_sha256": row["doc_sha256"], "doc_commit": row["doc_commit"],
                "evidence_artifact_id": row["evidence_artifact_id"], "verified_at": row["verified_at"],
                "status": status,
            })
        return notes

    # ---- lessons: what one card teaches the next ones -------------------------------------

    def card_signals(self, task_id: str) -> list[dict]:
        self._require_task(task_id)
        return lessons.card_signals(self.store, task_id)

    def draft_lesson(self, task_id: str, summary: str, signal: str, role: str | None = None,
                     days: int = lessons.DEFAULT_DAYS, event_id: str | None = None) -> dict:
        """Save one short lesson for a card that recorded a problem. It reaches no prompt until it is approved."""
        def operation() -> dict:
            task = self._require_task(task_id)
            return lessons.draft(self.store, self.store.conn, task, summary=summary, signal=signal, role=role, days=days)

        return self.store.run_idempotent(event_id, "lesson.draft", operation)

    def decide_lesson(self, lesson_id: str, action: str, *, surface: str = "ui", user_said: str | None = None,
                      event_id: str | None = None) -> dict:
        return self.store.run_idempotent(
            event_id, f"lesson.{action}",
            lambda: lessons.decide(self.store.conn, lesson_id, action, surface=surface, user_said=user_said))

    def list_lessons(self, repo_id: str | None = None) -> list[dict]:
        return lessons.listing(self.store, repo_id)

    def lessons_for_prompt(self, task_id: str, role: str | None) -> list[dict]:
        return lessons.in_force(self.store.conn, self._require_task(task_id)["repo_id"], role)

    def repo_checkout_path(self, task_id: str) -> str | None:
        """First checkout of the task's repo that exists on this machine (for sessions started elsewhere)."""
        task = self._require_task(task_id)
        for row in self.store.conn.execute(
            "SELECT path FROM checkouts WHERE repo_id = ? ORDER BY checkout_id", (task["repo_id"],)
        ):
            if Path(row["path"]).is_dir():
                return row["path"]
        return None

    def instance_id(self) -> str:
        """A random id for this board database, created once. It travels with backups and restores."""
        with self.store.transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'instance_id'").fetchone()
            if row is not None:
                return row["value"]
            value = secrets.token_hex(4)
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES ('instance_id', ?, ?)", (value, utc_now())
            )
            return value

    def attempt_artifact_stored(self, attempt_id: str) -> bool:
        """Whether any artifact version was stored for this attempt (or on its task since claimed when unattributed)."""
        view = intents.attempt_view(self.store.conn, attempt_id)
        if not view["claimed_at"]:
            return False
        row = self.store.conn.execute(
            "SELECT 1 FROM artifact_versions v JOIN artifacts a ON a.artifact_id = v.artifact_id"
            " WHERE (v.attempt_id = ? OR (v.attempt_id IS NULL AND a.task_id = ? AND v.created_at >= ?))"
            " LIMIT 1",
            (attempt_id, view["task_id"], view["claimed_at"]),
        ).fetchone()
        return row is not None

    def attempt_step_role(self, attempt_id: str) -> str:
        return self.attempt_context(attempt_id)["step"]["role"]

    def keep_open_requested(self, attempt_id: str) -> bool:
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"keepopen:{attempt_id}",)
        ).fetchone()
        return row is not None and row["value"] == "1"

    def request_keep_open(self, attempt_id: str) -> dict:
        """The user asks to keep the host session behind this attempt open. Safe to repeat.

        Refused when the board does not supervise a session for the attempt, or when it was already released
        (a closed terminal cannot be reopened, and saying "kept" would be a lie).
        """
        with self.store.transaction() as conn:
            view = intents.attempt_view(conn, attempt_id)
            if view["session"] is None or view["session"]["reusable"]:
                raise intents.NotSupervised("the board does not supervise a closable host session for this attempt")
            if view["session"]["released"]:
                raise intents.SessionReleased("the session was already released and cannot be kept open")
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, '1', ?)"
                " ON CONFLICT (key) DO UPDATE SET value = '1', updated_at = excluded.updated_at",
                (f"keepopen:{attempt_id}", utc_now()),
            )
            return intents.attempt_view(conn, attempt_id)["session"]

    def cancel_keep_open(self, attempt_id: str) -> dict:
        """The user takes back "keep this session open": the lifecycle policy decides again on its next pass.

        Safe to repeat. Refused, like asking to keep it, when there is no closable session or it is already released."""
        with self.store.transaction() as conn:
            view = intents.attempt_view(conn, attempt_id)
            if view["session"] is None or view["session"]["reusable"]:
                raise intents.NotSupervised("the board does not supervise a closable host session for this attempt")
            if view["session"]["released"]:
                raise intents.SessionReleased("the session was already released")
            conn.execute("DELETE FROM settings WHERE key = ?", (f"keepopen:{attempt_id}",))
            # "kept_open" is the policy's final mark; clear it so the next pass can make the decision again.
            conn.execute("DELETE FROM settings WHERE key = ? AND value IN ('kept_open', 'writer_open')", (f"session:{attempt_id}",))
            return intents.attempt_view(conn, attempt_id)["session"]

    def stall_state(self, attempt_id: str) -> dict | None:
        row = self.store.conn.execute("SELECT value FROM settings WHERE key = ?", (f"stall:{attempt_id}",)).fetchone()
        return json.loads(row["value"]) if row else None

    def _is_observable(self, attempt_id: str) -> bool:
        row = self.store.conn.execute("SELECT state FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        return row is not None and row["state"] in ("accepted", "running", "unknown_sent")

    def set_stall_state(self, attempt_id: str, mark: dict | None, *, observed: bool = False) -> bool:
        """Save or drop the stall mark. A mark that becomes flagged logs `stall_flagged`; dropping a flagged mark logs
        `stall_cleared` (reason `activity` while the attempt is still active, else `ended` with its final state)."""
        with self.store.transaction() as conn:
            if observed and not self._is_observable(attempt_id):
                return False
            previous = self.stall_state(attempt_id)
            was_flagged = bool(previous and previous.get("flagged"))
            if mark is not None and mark.get("flagged") and not was_flagged:
                self._stall_usage("stall_flagged", attempt_id, {
                    "idle_seconds": _stall_idle_seconds(mark), "host_state": mark.get("host_state"),
                    "stage": mark.get("stage")})
            elif mark is None and was_flagged:
                detail = {"idle_seconds": _stall_idle_seconds(previous)}
                row = conn.execute("SELECT state FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
                if row is not None and row["state"] in ACTIVE_STATES:
                    detail["reason"] = "activity"
                else:
                    detail.update(reason="ended", final_state=row["state"] if row is not None else None)
                self._stall_usage("stall_cleared", attempt_id, detail)
            if mark is None:
                conn.execute("DELETE FROM settings WHERE key = ?", (f"stall:{attempt_id}",))
            else:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (f"stall:{attempt_id}", json.dumps(mark, sort_keys=True), utc_now()),
                )
            return True

    def _stall_usage(self, event: str, attempt_id: str, detail: dict) -> None:
        row = self.store.conn.execute(
            "SELECT i.task_id, i.step_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            " WHERE a.attempt_id = ?", (attempt_id,)).fetchone()
        if row is not None:
            self._usage(event, row["task_id"], step_id=row["step_id"], attempt_id=attempt_id, detail=detail)

    def stall_attempt_ids(self) -> list[str]:
        return [r["key"][len("stall:"):] for r in self.store.conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'stall:%'")]

    def inbox_state(self, attempt_id: str) -> dict | None:
        row = self.store.conn.execute("SELECT value FROM settings WHERE key = ?", (f"inbox:{attempt_id}",)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_inbox_state(self, attempt_id: str, state: dict | None, *, observed: bool = False) -> bool:
        with self.store.transaction() as conn:
            if observed and not self._is_observable(attempt_id):
                return False
            if state is None:
                conn.execute("DELETE FROM settings WHERE key = ?", (f"inbox:{attempt_id}",))
            else:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (f"inbox:{attempt_id}", json.dumps(state, sort_keys=True), utc_now()),
                )
            return True

    def inbox_attempt_ids(self) -> list[str]:
        return [r["key"][len("inbox:"):] for r in self.store.conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'inbox:%'")]

    def idle_since(self, attempt_id: str) -> str | None:
        """When the host was first seen idle for this attempt's unsettled worker (ISO time), or None."""
        row = self.store.conn.execute("SELECT value FROM settings WHERE key = ?", (f"idle:{attempt_id}",)).fetchone()
        return row["value"] if row else None

    def set_idle_since(self, attempt_id: str, when: str | None) -> None:
        with self.store.transaction() as conn:
            if when is None:
                conn.execute("DELETE FROM settings WHERE key = ?", (f"idle:{attempt_id}",))
                return
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (f"idle:{attempt_id}", when, utc_now()),
            )

    def session_mark(self, attempt_id: str) -> str | None:
        """What the lifecycle policy already did for this attempt's session: 'released' or 'kept_open'."""
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"session:{attempt_id}",)
        ).fetchone()
        return row["value"] if row else None

    def set_session_mark(self, attempt_id: str, mark: str) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (f"session:{attempt_id}", mark, utc_now()),
            )
            if mark == "released":
                conn.execute("DELETE FROM settings WHERE key = ?", (f"session_retry:{attempt_id}",))
                conn.execute("DELETE FROM settings WHERE key = ?", (f"session_hold:{attempt_id}",))

    def session_retry(self, attempt_id: str) -> dict:
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"session_retry:{attempt_id}",)
        ).fetchone()
        return json.loads(row["value"]) if row else {}

    def set_session_retry(self, attempt_id: str, retry: dict) -> None:
        self.store.execute_write(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (f"session_retry:{attempt_id}", json.dumps(retry), utc_now()),
        )

    def session_hold(self, attempt_id: str) -> str | None:
        """Last automatic session-cleanup hold reason logged for this attempt, if any."""
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"session_hold:{attempt_id}",)
        ).fetchone()
        return row["value"] if row else None

    def set_session_hold(self, attempt_id: str, reason: str) -> None:
        self.store.execute_write(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (f"session_hold:{attempt_id}", reason, utc_now()),
        )

    def worktree_hold(self, attempt_id: str) -> str | None:
        """Why the last worktree pass kept this attempt's working copy although its card is done, if it did."""
        row = self.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"worktree_hold:{attempt_id}",)
        ).fetchone()
        return row["value"] if row else None

    def set_worktree_hold(self, attempt_id: str, reason: str | None) -> None:
        if reason is None:
            self.store.execute_write("DELETE FROM settings WHERE key = ?", (f"worktree_hold:{attempt_id}",))
            return
        self.store.execute_write(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (f"worktree_hold:{attempt_id}", reason, utc_now()),
        )

    def check_mark(self, attempt_id: str, index: int) -> dict | None:
        """The result of running one machine criterion of the attempt's step (see acceptance_checks)."""
        row = self.store.conn.execute("SELECT value FROM settings WHERE key = ?", (f"check:{attempt_id}:{index}",)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_check_mark(self, attempt_id: str, index: int, result: dict, *, only_pending: bool = False) -> None:
        with self.store.transaction() as conn:
            if only_pending:
                checks = self.get_attempt(attempt_id)["checks"]
                if not 0 <= index < len(checks) or checks[index]["status"] != "pending":
                    return
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (f"check:{attempt_id}:{index}", json.dumps(result, sort_keys=True), utc_now()),
            )

    def update_machine_check(self, attempt_id: str, index: int, action: str, *,
                             event_id: str, note: str = "") -> dict:
        if action not in ("rerun", "accept", "approve"):
            raise InvalidInput("unknown check action")
        if not isinstance(note, str):
            raise InvalidInput("note must be text")
        note = note.strip()
        if len(note) > 500:
            raise InvalidInput("note must be at most 500 characters")

        def operation() -> dict:
            attempt = self.get_attempt(attempt_id)
            if attempt["state"] != "succeeded":
                raise InvalidInput("only checks of succeeded attempts can be changed")
            checks = attempt["checks"]
            if not 0 <= index < len(checks):
                raise NotFound("no such check on this attempt")
            check = checks[index]
            if action == "approve":
                return self._approve_human_check(attempt, index, check, note)
            if check["check"] != "machine" or not check.get("run"):
                raise InvalidInput("only machine criteria with a command can be changed")

            conn = self.store.conn
            key = f"check:{attempt_id}:{index}"
            now = utc_now()
            text = check["text"]
            if action == "rerun":
                if check["status"] not in ("failed", "passed", "accepted"):
                    raise InvalidInput("only completed checks can be run again")
                conn.execute("DELETE FROM settings WHERE key = ?", (key,))
                cwd_key = f"check-checkout:{attempt_id}:{index}"
                if host_action_pending(conn, "worktree", attempt_id):
                    conn.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, '1', ?)",
                                 (cwd_key, now))
                else:
                    conn.execute("DELETE FROM settings WHERE key = ?", (cwd_key,))
                author = "system"
            else:
                if check["status"] != "failed":
                    raise InvalidInput("only failed checks can be accepted")
                mark = self.check_mark(attempt_id, index)
                mark["accepted"] = {"by": "user", "at": now, "note": note}
                conn.execute("UPDATE settings SET value = ?, updated_at = ? WHERE key = ?",
                             (json.dumps(mark, sort_keys=True), now, key))
                body, author = f'Accepted the failed check "{text}"', "user"
                if note:
                    body += f"\n\n{note}"
            updated = intents.check_info(conn, attempt_id, attempt["step_id"], attempt["state"])[index]
            if action == "rerun":
                body = f'Running "{text}" again (in the {updated["runs_in"]}).'
            conn.execute(
                "INSERT INTO comments (task_id, author, author_kind, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (attempt["task_id"], author, author, body, now),
            )
            self._touch_task(attempt["task_id"])
            updated.pop("run", None)
            return updated

        return self.store.run_idempotent(event_id, f"check.{action}", operation)

    def _approve_human_check(self, attempt: dict, index: int, check: dict, note: str) -> dict:
        """Record that a person judged a `human` criterion to hold. Approving again returns the first approval."""
        if check["check"] != "human":
            raise InvalidInput("only criteria a person judges can be approved")
        attempt_id = attempt["attempt_id"]
        if check["status"] != "approved":
            conn = self.store.conn
            now = utc_now()
            mark = {"approved": {"by": "user", "at": now, "note": note}}
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (f"check:{attempt_id}:{index}", json.dumps(mark, sort_keys=True), now),
            )
            text = check["text"]
            body = f'Approved "{text}"'
            if note:
                body += f"\n\n{note}"
            conn.execute(
                "INSERT INTO comments (task_id, author, author_kind, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (attempt["task_id"], "user", "user", body, now),
            )
            self._touch_task(attempt["task_id"])
        return intents.check_info(self.store.conn, attempt_id, attempt["step_id"], attempt["state"])[index]

    def in_flight_choices(self, exclude: str | None = None) -> list[tuple[str, dict]]:
        """(attempt id, model choice) of the claimed, accepted and running attempts whose model the board chose."""
        return intents.in_flight_choices(self.store.conn, exclude)

    def spend_estimates(self) -> dict[str, dict[str, float]]:
        """What one attempt spends of each quota group's windows, from finished attempts' readings before and after."""
        return estimate_spend(intents.spend_samples(self.store.conn))

    def wait_for_quota(self, attempt_id: str, evidence: dict, waiting_on: list[str]) -> dict:
        """Put a claimed attempt that sent nothing back in the queue until attempts it waits on end (F24)."""
        with self.store.transaction() as conn:
            row = conn.execute("SELECT state FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise NotFound(f"attempt {attempt_id} not found")
            if row["state"] != "claimed":
                return intents.attempt_view(conn, attempt_id)  # a concurrent outcome is authoritative
            intents.wait_for_quota(conn, attempt_id, evidence, waiting_on)
            view = intents.attempt_view(conn, attempt_id)
        self._usage("attempt_state", view["task_id"], step_id=view["step_id"], attempt_id=attempt_id,
                    outcome="queued", detail={"reason": intents.QUOTA_BUSY})
        return view

    def release_quota_waits(self) -> int:
        with self.store.transaction() as conn:
            return intents.release_quota_waits(conn)

    def attempts_without_model(self, limit: int = 20) -> list[tuple[str, str]]:
        """(attempt id, working copy) of ended attempts whose real model was not looked up yet, newest first."""
        rows = self.store.conn.execute(
            "SELECT a.attempt_id, w.path FROM attempts a JOIN attempt_worktrees w ON w.attempt_id = a.attempt_id"
            " WHERE a.state IN ('succeeded', 'failed', 'cancelled')"
            " AND NOT EXISTS (SELECT 1 FROM settings s WHERE s.key = 'model:' || a.attempt_id)"
            " ORDER BY a.seq DESC LIMIT ?", (limit,)).fetchall()
        return [(row["attempt_id"], row["path"]) for row in rows]

    def set_actual_model(self, attempt_id: str, model: str | None) -> None:
        """Keep the model id that really ran; an empty value means it was looked up and is not known."""
        with self.store.transaction() as conn:
            intents._save_setting(conn, f"model:{attempt_id}", model or "")

    def quota_mark(self, attempt_id: str) -> dict | None:
        """What the account had left right after this attempt ended ({"unreadable": True} if it could not be read)."""
        row = self.store.conn.execute("SELECT value FROM settings WHERE key = ?", (f"quota:{attempt_id}",)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_quota_mark(self, attempt_id: str, reading: dict) -> None:
        """Keep the reading taken after the attempt ended.

        When the attempt failed with no recognised cause and the reading shows its group at or below QUOTA_STOP_LEFT,
        it probably stopped on quota: `model_quota_limit` is logged (source `reading_after`) and `likely_cause` is
        added to the reading (the attempt view shows it as `quota_after`; the event log is never rewritten). The attempt's state and the profile are left alone: a
        block needs the agent's own words."""
        with self.store.transaction() as conn:
            tag = self._quota_stop_tag(attempt_id, reading)
            if tag is not None:
                reading = {**reading, "likely_cause": "quota"}
                _event, view, window = tag
                self._usage("model_quota_limit", view["task_id"], step_id=view["step_id"], attempt_id=attempt_id,
                            outcome="failed", detail={"source": "reading_after", "window": window})
                self._touch_task(view["task_id"])
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (f"quota:{attempt_id}", json.dumps(reading, sort_keys=True), utc_now()),
            )

    def _quota_stop_tag(self, attempt_id: str, reading: object) -> tuple[dict, dict, str] | None:
        """(failure event, attempt, window) when a reading after a failure points at quota as the likely cause."""
        if not isinstance(reading, dict) or reading.get("unreadable"):
            return None
        window = next((w for w in ("five_hour", "weekly")
                       if isinstance(reading.get(w), (int, float)) and not isinstance(reading.get(w), bool)
                       and reading[w] <= QUOTA_STOP_LEFT), None)
        if window is None:
            return None
        conn = self.store.conn
        row = conn.execute(
            "SELECT a.state, i.task_id, i.step_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            " WHERE a.attempt_id = ?", (attempt_id,)).fetchone()
        if row is None or row["state"] != "failed":
            return None
        last = conn.execute(
            "SELECT seq, evidence_json FROM attempt_events WHERE attempt_id = ? AND to_state = 'failed'"
            " ORDER BY seq DESC LIMIT 1", (attempt_id,)).fetchone()
        if last is None:
            return None
        try:
            evidence = json.loads(last["evidence_json"])
        except (TypeError, ValueError):
            return None
        # A recognised cause (a quota or sign-in line, or a send that never reached the host) explains it already.
        if not isinstance(evidence, dict) or evidence.get("cause") or evidence.get("delivered") == "no":
            return None
        if conn.execute("SELECT 1 FROM usage_events WHERE event = 'model_quota_limit' AND attempt_id = ? LIMIT 1",
                        (attempt_id,)).fetchone() is not None:
            return None
        return ({"seq": last["seq"], "evidence": evidence},
                {"task_id": row["task_id"], "step_id": row["step_id"]}, window)

    def dispatch_pending(self) -> bool:
        """True when there is something a dispatch pass could act on: a queued attempt, or an intent that waits for an
        input or condition and may now be ready. Cheap: it is asked on every collection cycle."""
        conn = self.store.conn
        return (conn.execute("SELECT 1 FROM attempts WHERE state = 'queued' LIMIT 1").fetchone() is not None
                or conn.execute("SELECT 1 FROM dispatch_intents WHERE status = 'waiting' LIMIT 1").fetchone() is not None)

    def dispatch_enabled(self) -> bool:
        row = self.store.conn.execute("SELECT value FROM settings WHERE key = 'dispatch_enabled'").fetchone()
        return row is None or row["value"] == "1"

    def set_dispatch_enabled(self, enabled: bool) -> dict:
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_enabled', ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                ("1" if enabled else "0", utc_now()),
            )
        return {"dispatch_enabled": enabled}


def _doc_inside(checkout: Path, relpath: str) -> Path | None:
    """The document's real path, or None when it would resolve (through `..` or a symlink) outside the checkout."""
    root = checkout.resolve()
    candidate = (root / relpath).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _stall_idle_seconds(mark: dict) -> int | None:
    """Idle time as of the mark's last check (last_seen - first_idle), like the attempt view shows it."""
    try:
        idle = datetime.fromisoformat(mark["last_seen"]) - datetime.fromisoformat(mark["first_idle"])
    except (KeyError, TypeError, ValueError):
        return None
    return max(0, int(idle.total_seconds()))
