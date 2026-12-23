"""Peer steps: two steps of one card whose agents may message each other, always through the board.

The board is the only way in, so the rules hold whatever an agent was told: the user pairs the steps, the recipient
follows from the pair, a verifier never takes part, and each step has a message limit. Storing a message sends
nothing; delivery is a separate step that reads messages in the `waiting` state.

Every function here runs inside a transaction opened by `Board`.
"""

from __future__ import annotations

import sqlite3

from . import intents
from .attempts import ACTIVE_STATES
from .errors import BoardError, InvalidInput, NotFound
from .store import utc_now

EXCLUDED_ROLES = frozenset({"verifier", "user"})
DEFAULT_MESSAGE_LIMIT = 5
MAX_BODY_CHARS = 4000
MAX_EXTRA_MESSAGES = 20
# An attempt nobody has picked up yet has no agent that could write a message.
SENDER_STATES = ACTIVE_STATES - {"queued"}


class PeerLimitReached(BoardError):
    """The step used all its messages. Only the user can allow more."""

    code = "peer_limit_reached"


class PeerFinished(BoardError):
    """The other step already ended, so nobody would act on the message."""

    code = "peer_finished"


def _step(conn: sqlite3.Connection, task_id: str, step_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM steps WHERE step_id = ? AND task_id = ?", (step_id, task_id)).fetchone()
    if row is None:
        raise NotFound(f"step {step_id} not found in task {task_id}")
    return row


def _was_used(conn: sqlite3.Connection, step_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM dispatch_intents WHERE step_id = ? UNION ALL SELECT 1 FROM settings WHERE key = ? LIMIT 1",
        (step_id, f"step_done:{step_id}"),
    ).fetchone() is not None


def peer_of(conn: sqlite3.Connection, step_id: str) -> str | None:
    """The other live step of the pair, or None."""
    row = conn.execute(
        "SELECT other.step_id FROM steps me JOIN steps other ON other.task_id = me.task_id"
        " AND other.peer_group = me.peer_group AND other.step_id != me.step_id"
        " WHERE me.step_id = ? AND me.voided_at IS NULL AND other.voided_at IS NULL",
        (step_id,),
    ).fetchone()
    return row["step_id"] if row else None


def pair(conn: sqlite3.Connection, task_id: str, step_id: str, other_id: str) -> dict:
    """Make two unsent steps peers. The prompt tells each agent about the other, so pairing comes before sending."""
    if step_id == other_id:
        raise InvalidInput("a step cannot be its own peer")
    rows = [_step(conn, task_id, step_id), _step(conn, task_id, other_id)]
    result = {"task_id": task_id, "steps": sorted((step_id, other_id))}
    if rows[0]["peer_group"] is not None and rows[0]["peer_group"] == rows[1]["peer_group"]:
        return result
    for row in rows:
        if row["voided_at"]:
            raise InvalidInput(f"step {row['step_id']} is voided")
        if row["role"] in EXCLUDED_ROLES:
            raise InvalidInput(f"step {row['step_id']} has role {row['role']!r}, which cannot work as a peer")
        if row["peer_group"] is not None:
            raise InvalidInput(f"step {row['step_id']} already has a peer")
        if _was_used(conn, row["step_id"]):
            raise InvalidInput(f"step {row['step_id']} was already used: pair steps before sending them")
    group = min(step_id, other_id)
    conn.execute("UPDATE steps SET peer_group = ? WHERE step_id IN (?, ?)", (group, step_id, other_id))
    return result


def unpair(conn: sqlite3.Connection, task_id: str, step_id: str) -> dict:
    group = _step(conn, task_id, step_id)["peer_group"]
    if group is None:
        return {"task_id": task_id, "steps": []}
    members = [row["step_id"] for row in conn.execute(
        "SELECT step_id FROM steps WHERE task_id = ? AND peer_group = ? ORDER BY step_id", (task_id, group))]
    for member in members:
        if _was_used(conn, member):
            raise InvalidInput(f"step {member} was already used: its peer cannot change")
    conn.execute("UPDATE steps SET peer_group = NULL WHERE task_id = ? AND peer_group = ?", (task_id, group))
    return {"task_id": task_id, "steps": members}


def require_no_wait_on_peer(conn: sqlite3.Connection, step_id: str, producer_intent: str | None) -> None:
    """Peers run at the same time: one that starts only after the other finished could never answer it."""
    if producer_intent is None:
        return
    row = conn.execute("SELECT step_id FROM dispatch_intents WHERE intent_key = ?", (producer_intent,)).fetchone()
    if row is not None and row["step_id"] == peer_of(conn, step_id):
        raise InvalidInput("peer steps run at the same time: neither can wait for the other to finish")


def message_limit(conn: sqlite3.Connection, step_id: str) -> int:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"peer_extra:{step_id}",)).fetchone()
    return DEFAULT_MESSAGE_LIMIT + (int(row["value"]) if row else 0)


def messages_used(conn: sqlite3.Connection, step_id: str) -> int:
    """Counted per step, over all its attempts, so sending the step again does not reset the limit."""
    return conn.execute("SELECT COUNT(*) FROM peer_messages WHERE from_step_id = ?", (step_id,)).fetchone()[0]


def allow_more(conn: sqlite3.Connection, task_id: str, step_id: str, extra: int) -> dict:
    if isinstance(extra, bool) or not isinstance(extra, int) or not 1 <= extra <= MAX_EXTRA_MESSAGES:
        raise InvalidInput(f"extra must be 1 to {MAX_EXTRA_MESSAGES}")
    if _step(conn, task_id, step_id)["peer_group"] is None:
        raise InvalidInput(f"step {step_id} has no peer")
    total = message_limit(conn, step_id) - DEFAULT_MESSAGE_LIMIT + extra
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (f"peer_extra:{step_id}", str(total), utc_now()),
    )
    return {"step_id": step_id, "limit": DEFAULT_MESSAGE_LIMIT + total, "used": messages_used(conn, step_id)}


def clean_body(body: object) -> str:
    text = body.strip() if isinstance(body, str) else ""
    if not text or len(text) > MAX_BODY_CHARS:
        raise InvalidInput(f"message must be 1 to {MAX_BODY_CHARS} characters")
    return text


def store_message(conn: sqlite3.Connection, attempt_id: str, text: str) -> dict:
    """Record a message from one attempt to its step's peer. The sender never names a recipient."""
    sender = conn.execute(
        "SELECT a.state, i.task_id, i.step_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " WHERE a.attempt_id = ?", (attempt_id,),
    ).fetchone()
    if sender is None:
        raise NotFound(f"attempt {attempt_id} not found")
    if sender["state"] not in SENDER_STATES:
        raise InvalidInput(f"attempt {attempt_id} is {sender['state']}: only a working attempt can message its peer")
    step_id = sender["step_id"]
    peer_id = peer_of(conn, step_id)
    if peer_id is None:
        raise InvalidInput(f"step {step_id} has no peer to message")
    peer = conn.execute("SELECT role, position FROM steps WHERE step_id = ?", (peer_id,)).fetchone()
    if peer["role"] in EXCLUDED_ROLES:
        raise InvalidInput(f"step {peer_id} has role {peer['role']!r}, which cannot work as a peer")
    latest = intents.latest_step_attempt(conn, peer_id)
    done_by_hand = conn.execute("SELECT 1 FROM settings WHERE key = ?", (f"step_done:{peer_id}",)).fetchone()
    if done_by_hand or (latest is not None and latest["state"] not in ACTIVE_STATES):
        raise PeerFinished(f"step {peer['position']} already ended: the message was not sent")
    limit, used = message_limit(conn, step_id), messages_used(conn, step_id)
    if used >= limit:
        raise PeerLimitReached(f"this step used all its {limit} messages: finish without the peer, or ask the user")
    now = utc_now()
    cursor = conn.execute(
        "INSERT INTO peer_messages (task_id, from_step_id, from_attempt_id, to_step_id, body, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sender["task_id"], step_id, attempt_id, peer_id, text, now, now),
    )
    return {"message_id": cursor.lastrowid, "task_id": sender["task_id"], "from_step_id": step_id,
            "to_step_id": peer_id, "state": "waiting", "remaining": limit - used - 1}


def to_deliver(conn: sqlite3.Connection) -> list[dict]:
    """Waiting messages in the order they were written."""
    return [dict(row) for row in conn.execute(
        "SELECT m.*, s.position AS from_position FROM peer_messages m JOIN steps s ON s.step_id = m.from_step_id"
        " WHERE m.state = 'waiting' ORDER BY m.seq")]


def set_state(conn: sqlite3.Connection, message_id: int, expected: str, state: str, *,
              to_attempt_id: str | None = None, reason: str | None = None) -> bool:
    """Move one message on, only from the state the caller saw."""
    cursor = conn.execute(
        "UPDATE peer_messages SET state = ?, to_attempt_id = COALESCE(?, to_attempt_id), reason = ?, updated_at = ?"
        " WHERE seq = ? AND state = ?",
        (state, to_attempt_id, reason, utc_now(), message_id, expected),
    )
    return cursor.rowcount == 1


def settle_interrupted(conn: sqlite3.Connection) -> int:
    """A message still marked `sending` when no pass is running was cut off mid-call: the host may have it."""
    return conn.execute(
        "UPDATE peer_messages SET state = 'unknown_sent', reason = 'interrupted', updated_at = ? WHERE state = 'sending'",
        (utc_now(),),
    ).rowcount


def list_messages(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    return [
        {
            "message_id": row["seq"], "from_step_id": row["from_step_id"], "from_attempt_id": row["from_attempt_id"],
            "to_step_id": row["to_step_id"], "to_attempt_id": row["to_attempt_id"], "body": row["body"],
            "state": row["state"], "reason": row["reason"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        for row in conn.execute("SELECT * FROM peer_messages WHERE task_id = ? ORDER BY seq", (task_id,))
    ]
