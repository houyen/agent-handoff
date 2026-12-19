"""Per-attempt git worktree records, as functions over an open connection.

Callers own the transaction; nothing here commits or nests one.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .errors import BoardError, InvalidInput, NotFound
from .store import utc_now

STATES = ("created", "captured", "removed", "kept", "needs_attention")

_COLUMNS = (
    "attempt_id, name, path, branch, repo_path, base_commit, state, tree_sha, diff_artifact_id, note,"
    " created_at, updated_at, base_mode"
)
BASE_MODES = ("head", "working_tree", "head_with_diffs")


class InvalidWorktreeTransition(BoardError):
    code = "invalid_worktree_transition"


def _row(conn: sqlite3.Connection, attempt_id: str) -> dict | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM attempt_worktrees WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()
    return None if row is None else dict(zip(row.keys(), tuple(row)))


def _required(conn: sqlite3.Connection, attempt_id: str) -> dict:
    row = _row(conn, attempt_id)
    if row is None:
        raise NotFound(f"no worktree recorded for attempt {attempt_id!r}")
    return row


def _nonblank(label: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInput(f"{label} must not be blank")
    return value


def register(
    conn: sqlite3.Connection,
    attempt_id: str,
    name: str,
    path: str,
    branch: str | None,
    repo_path: str,
    base_commit: str,
    base_mode: str = "head",
) -> dict:
    _nonblank("name", name)
    _nonblank("path", path)
    _nonblank("repo_path", repo_path)
    _nonblank("base_commit", base_commit)
    if base_mode not in BASE_MODES:
        raise InvalidInput(f"base_mode must be one of {BASE_MODES}")
    if conn.execute("SELECT 1 FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone() is None:
        raise NotFound(f"attempt not found: {attempt_id!r}")
    wanted = {"name": name, "path": path, "branch": branch, "repo_path": repo_path, "base_commit": base_commit,
              "base_mode": base_mode}
    existing = _row(conn, attempt_id)
    if existing is not None:
        differing = sorted(k for k, v in wanted.items() if existing[k] != v)
        if differing:
            raise InvalidInput(
                f"attempt {attempt_id!r} already has a different worktree ({', '.join(differing)} differ)"
            )
        return existing
    now = utc_now()
    conn.execute(
        "INSERT INTO attempt_worktrees (attempt_id, name, path, branch, repo_path, base_commit, base_mode, state,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'created', ?, ?)",
        (attempt_id, name, path, branch, repo_path, base_commit, base_mode, now, now),
    )
    return _required(conn, attempt_id)


def is_missing(row: dict) -> bool:
    """True when something outside the board deleted the folder of a copy the board still has on record."""
    return row["state"] != "removed" and not Path(row["path"]).is_dir()


def get(conn: sqlite3.Connection, attempt_id: str) -> dict | None:
    return _row(conn, attempt_id)


def list_by_state(conn: sqlite3.Connection, states: tuple[str, ...]) -> list[dict]:
    states = tuple(states)
    for state in states:
        if state not in STATES:
            raise InvalidInput(f"unknown worktree state: {state!r}")
    if not states:
        return []
    marks = ", ".join("?" for _ in states)
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM attempt_worktrees WHERE state IN ({marks}) ORDER BY created_at, attempt_id",
        states,
    ).fetchall()
    return [dict(zip(r.keys(), tuple(r))) for r in rows]


def _move(conn: sqlite3.Connection, attempt_id: str, allowed: tuple[str, ...], to_state: str, **fields: object) -> dict:
    current = _required(conn, attempt_id)
    if current["state"] not in allowed:
        raise InvalidWorktreeTransition(f"cannot move a worktree from {current['state']} to {to_state}")
    fields["state"] = to_state
    fields["updated_at"] = utc_now()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE attempt_worktrees SET {sets} WHERE attempt_id = ?", (*fields.values(), attempt_id))
    return _required(conn, attempt_id)


def mark_captured(
    conn: sqlite3.Connection, attempt_id: str, tree_sha: str, diff_artifact_id: str | None = None
) -> dict:
    _required(conn, attempt_id)
    _nonblank("tree_sha", tree_sha)
    return _move(
        conn,
        attempt_id,
        ("created", "captured", "needs_attention"),
        "captured",
        tree_sha=tree_sha,
        diff_artifact_id=diff_artifact_id,
    )


def mark_kept(conn: sqlite3.Connection, attempt_id: str, note: str = "") -> dict:
    return _move(conn, attempt_id, ("created", "captured", "needs_attention"), "kept", note=note)


def mark_needs_attention(conn: sqlite3.Connection, attempt_id: str, note: str) -> dict:
    _required(conn, attempt_id)
    _nonblank("note", note)
    return _move(conn, attempt_id, ("created", "captured"), "needs_attention", note=note)


def mark_unkept(conn: sqlite3.Connection, attempt_id: str) -> dict:
    """The user lets go of a pinned working copy: it is a saved, ordinary one again."""
    return _move(conn, attempt_id, ("kept",), "captured")


def mark_removed(conn: sqlite3.Connection, attempt_id: str) -> dict:
    return _move(conn, attempt_id, ("created", "captured", "kept", "needs_attention"), "removed")
