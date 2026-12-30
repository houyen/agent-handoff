"""Peer steps: two steps of one card whose agents may message each other, always through the board.

The board is the only way in, so the rules hold whatever an agent was told: the user pairs the steps, the recipient
follows from the pair, a verifier never takes part, and each step has a message limit. Storing a message sends
nothing; delivery is a separate step that reads messages in the `waiting` state.

Every function here runs inside a transaction opened by `Board`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import attempt_worktrees, intents
from .attempts import ACTIVE_STATES, TERMINAL_STATES
from .blobs import blob_path, verify_blob
from .errors import ArtifactMissing, BoardError, ChecksumMismatch, InvalidInput, NotFound
from .stop_cause import STOP_CAUSES
from .store import utc_now

EXCLUDED_ROLES = frozenset({"verifier", "user"})
DEFAULT_MESSAGE_LIMIT = 5
MAX_BODY_CHARS = 4000
MAX_EXTRA_MESSAGES = 20
# How long an agent must have been seen idle, counted from the last message it got, before it counts as paused.
# A message wakes an idle agent within seconds; one that arrives mid-turn is read when that turn ends.
QUIET_SECONDS = 60
# A captured diff bigger than this is not read when the card opens (the board itself stops at 5 MB).
MAX_DIFF_BYTES = 8 * 1024 * 1024
HARD_STOPS = STOP_CAUSES  # causes no peer message can fix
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


def prompt_context(conn: sqlite3.Connection, step_id: str) -> dict | None:
    """What the prompt of a paired step says about the other one."""
    peer_id = peer_of(conn, step_id)
    if peer_id is None:
        return None
    row = conn.execute("SELECT position, title FROM steps WHERE step_id = ?", (peer_id,)).fetchone()
    return {"position": row["position"], "title": row["title"], "remaining":
            max(0, message_limit(conn, step_id) - messages_used(conn, step_id))}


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


def usage(conn: sqlite3.Connection, step_id: str) -> dict:
    return {"used": messages_used(conn, step_id), "limit": message_limit(conn, step_id),
            "wants_more": limit_hit(conn, step_id) is not None}


def note_limit_hit(conn: sqlite3.Connection, attempt_id: str) -> None:
    """Remember that the step wanted to write more than it may, so the card can ask the user."""
    row = conn.execute(
        "SELECT i.step_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key WHERE a.attempt_id = ?",
        (attempt_id,)).fetchone()
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (f"peer_limit_hit:{row['step_id']}", str(message_limit(conn, row["step_id"])), utc_now()))


def clear_limit_hit(conn: sqlite3.Connection, step_id: str) -> None:
    conn.execute("DELETE FROM settings WHERE key = ?", (f"peer_limit_hit:{step_id}",))


def limit_hit(conn: sqlite3.Connection, step_id: str) -> int | None:
    """The limit the step ran into, until the user allows more or answers its agent."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"peer_limit_hit:{step_id}",)).fetchone()
    return int(row["value"]) if row else None


def _idle_mark(conn: sqlite3.Connection, attempt_id: str) -> dict | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"stall:{attempt_id}",)).fetchone()
    return json.loads(row["value"]) if row else None


def _quiet(conn: sqlite3.Connection, attempt_id: str, mark: dict | None) -> bool:
    """Seen idle for a while since it last had something to read. Uses check times only, never today's clock."""
    if mark is None:
        return False
    since = datetime.fromisoformat(mark["first_idle"])
    got = conn.execute(
        "SELECT MAX(updated_at) AS at FROM peer_messages WHERE to_attempt_id = ? AND state IN ('sent', 'unknown_sent')",
        (attempt_id,)).fetchone()["at"]
    if got:
        since = max(since, datetime.fromisoformat(got))
    return (datetime.fromisoformat(mark["last_seen"]) - since).total_seconds() >= QUIET_SECONDS


def wait_state(conn: sqlite3.Connection, attempt_id: str, step_id: str, mark: dict | None = None) -> dict | None:
    """Whether an active attempt is waiting for its peer. None when its step has no peer.

    status: working (not seen idle), waiting (idle, and the peer can still wake it), or stuck (idle, and nothing will
    wake it but the user). `why` says what the peer did when that is the reason.
    `mark` is the idle mark of this attempt when the caller has a newer one than the store."""
    peer_id = peer_of(conn, step_id)
    if peer_id is None:
        return None
    position = conn.execute("SELECT position FROM steps WHERE step_id = ?", (peer_id,)).fetchone()["position"]

    def answer(status: str, why: str | None = None) -> dict:
        return {"step_id": peer_id, "position": position, "status": status, "why": why}

    mark = mark or _idle_mark(conn, attempt_id)
    if mark is None:
        return answer("working")
    if mark.get("exited") or (mark.get("flagged") and mark.get("cause") in HARD_STOPS):
        return answer("stuck")
    if not _quiet(conn, attempt_id, mark):
        return answer("waiting")
    moving = {row["to_step_id"] for row in conn.execute(
        "SELECT to_step_id FROM peer_messages WHERE state IN ('waiting', 'sending') AND to_step_id IN (?, ?)",
        (step_id, peer_id))}
    if step_id in moving:
        return answer("waiting")
    peer = intents.latest_step_attempt(conn, peer_id)
    if conn.execute("SELECT 1 FROM settings WHERE key = ?", (f"step_done:{peer_id}",)).fetchone():
        return answer("stuck", "already ended")
    if peer is None:
        return answer("stuck", "was not sent")
    if peer["state"] in TERMINAL_STATES:
        return answer("stuck", "already ended")
    if peer_id not in moving and _quiet(conn, peer["attempt_id"], _idle_mark(conn, peer["attempt_id"])):
        return answer("stuck", "paused too")
    return answer("waiting")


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
    clear_limit_hit(conn, step_id)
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


def activity(conn: sqlite3.Connection, task_id: str) -> str | None:
    """Changes whenever a message of the card is stored or moves on, so an open page knows to reload."""
    states = [row["state"] for row in conn.execute(
        "SELECT state FROM peer_messages WHERE task_id = ? ORDER BY seq", (task_id,))]
    return ",".join(states) or None


def list_messages(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    return [
        {
            "message_id": row["seq"], "from_step_id": row["from_step_id"], "from_attempt_id": row["from_attempt_id"],
            "to_step_id": row["to_step_id"], "to_attempt_id": row["to_attempt_id"], "body": row["body"],
            "state": row["state"], "reason": row["reason"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        for row in conn.execute("SELECT * FROM peer_messages WHERE task_id = ? ORDER BY seq", (task_id,))
    ]


class UnreadableDiff(Exception):
    """A captured diff that cannot be compared: missing, changed, too large or not a diff."""


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(token: str) -> str:
    """A git path as printed in a diff header: plain, or in double quotes with C escapes and octal bytes."""
    if len(token) < 2 or not (token.startswith('"') and token.endswith('"')):
        return token
    raw, body, i = bytearray(), token[1:-1], 0
    while i < len(body):
        char = body[i]
        if char != "\\" or i + 1 >= len(body):
            raw += char.encode("utf-8")
            i += 1
        elif body[i + 1] in "01234567":
            digits = re.match(r"[0-7]{1,3}", body[i + 1:]).group(0)
            raw.append(int(digits, 8) & 0xFF)
            i += 1 + len(digits)
        else:
            code = _C_ESCAPES.get(body[i + 1])
            raw += body[i + 1].encode("utf-8") if code is None else bytes([code])
            i += 2
    return raw.decode("utf-8", errors="replace")


def _strip_prefix(path: str) -> str:
    return path[2:] if path[:2] in ("a/", "b/") else path


def _header_names(rest: str) -> set[str]:
    """The path(s) in `diff --git <a> <b>`. Unquoted names may hold spaces, so split where both halves agree."""
    if rest.startswith('"'):
        quoted = re.match(r'"(?:[^"\\]|\\.)*"', rest)
        if quoted is None:
            return set()
        first, other = quoted.group(0), rest[quoted.end():].strip()
        return {_strip_prefix(_unquote(first)), _strip_prefix(_unquote(other))} - {""}
    if rest.startswith("a/"):
        for match in re.finditer(r" b/", rest):
            left, right = rest[2:match.start()], rest[match.start() + 3:]
            if left == right:
                return {left}
        cut = rest.rfind(" b/")
        if cut > 0:
            return {rest[2:cut], rest[cut + 3:]}
    return set()


def diff_paths(text: str) -> set[str]:
    """Every path a unified `git diff` touches: added, deleted, changed, and both names of a rename or copy.

    Only the header lines of each file block are read, so a changed line that looks like a header is not a file."""
    paths: set[str] = set()
    found_block = False
    header: set[str] = set()
    in_header = False
    named = False

    def close() -> None:
        if not named:
            paths.update(header)

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            if found_block:
                close()
            found_block, in_header, named = True, True, False
            header = _header_names(line[len("diff --git "):].rstrip("\r"))
        elif not in_header:
            continue
        elif line.startswith("@@") or line.startswith("Binary files") or line.startswith("GIT binary patch"):
            in_header = False
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            paths.add(_unquote(line.split(" ", 2)[2].rstrip("\r")))
            named = True
        elif line.startswith(("--- ", "+++ ")):
            name = line[4:].rstrip("\r").split("\t")[0]
            if name != "/dev/null":
                paths.add(_strip_prefix(_unquote(name)))
                named = True
    if found_block:
        close()
    if text.strip() and not found_block:
        raise UnreadableDiff("not a git diff")
    return paths


def step_diff_files(conn: sqlite3.Connection, store, step_id: str) -> set[str] | None:
    """Paths changed by the captured diff of the step's latest attempt; None when it has none yet.

    Raises UnreadableDiff when a diff is recorded but cannot be read."""
    attempt = intents.latest_step_attempt(conn, step_id)
    worktree = attempt_worktrees.get(conn, attempt["attempt_id"]) if attempt else None
    if worktree is None or worktree["diff_artifact_id"] is None:
        return None
    version = conn.execute(
        "SELECT sha256, size_bytes FROM artifact_versions WHERE artifact_id = ? ORDER BY version DESC LIMIT 1",
        (worktree["diff_artifact_id"],)).fetchone()
    if version is None or version["size_bytes"] > MAX_DIFF_BYTES:
        raise UnreadableDiff("missing or too large")
    try:
        verify_blob(store, version["sha256"])
        data = Path(blob_path(store, version["sha256"])).read_bytes()
    except (ArtifactMissing, ChecksumMismatch, OSError) as error:
        raise UnreadableDiff(str(error)) from error
    return diff_paths(data.decode("utf-8", errors="replace"))


def overlaps(conn: sqlite3.Connection, store, steps: list[dict]) -> list[dict]:
    """For each pair whose steps both have a captured diff: the files both changed (or that they could not be compared).

    Pairs without a shared file, or with a diff not captured yet, give no entry. A card without a pair reads nothing."""
    by_id = {step["step_id"]: step for step in steps}
    found = []
    for step in sorted(steps, key=lambda item: item["position"]):
        other = by_id.get(step.get("peer_step_id"))
        if other is None or other["position"] < step["position"]:
            continue
        results = []
        for item in (step, other):
            try:
                results.append(step_diff_files(conn, store, item["step_id"]))
            except UnreadableDiff:
                results.append(UnreadableDiff)
        if any(result is None for result in results):
            continue  # a diff is not captured yet: nothing to compare
        unreadable = UnreadableDiff in results
        files = set() if unreadable else results[0] & results[1]
        if not unreadable and not files:
            continue
        found.append({"step_ids": [step["step_id"], other["step_id"]],
                      "positions": [step["position"], other["position"]],
                      "files": sorted(files), "unreadable": unreadable})
    return found
