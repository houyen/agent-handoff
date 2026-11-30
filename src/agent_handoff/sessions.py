"""Sessions someone is driving by hand in Orca, and how to give one a card.

A hand-driven agent terminal has no card until the user makes one: nothing here guesses a link or starts anything.
The list shows each agent terminal with the card it is bound to, if any; making a card binds the terminal to a new
card in the repository of the terminal's working folder, so the card's later steps can be sent to that session.
"""

from __future__ import annotations

from pathlib import Path

from .board import Board
from .errors import NotFound

AGENT_IDENTITIES = ("claude", "codex", "antigravity")
ADAPTER = "orca-terminal"


def _bound_task(board: Board, handle: str) -> str | None:
    row = board.store.conn.execute(
        "SELECT task_id FROM session_bindings WHERE adapter = ? AND session_ref = ? ORDER BY binding_id LIMIT 1",
        (ADAPTER, handle),
    ).fetchone()
    return row["task_id"] if row else None


def list_sessions(board: Board, rows: list[dict], hide: set | frozenset = frozenset()) -> list[dict]:
    """Connected agent terminals, each with its card (or None). `hide` holds terminals the board started itself."""
    sessions = []
    for row in rows:
        handle = str(row.get("handle") or "")
        if row.get("agentIdentity") not in AGENT_IDENTITIES or not row.get("connected") or not handle or handle in hide:
            continue
        branch = str(row.get("branch") or "")
        sessions.append({
            "handle": handle,
            "title": str(row.get("title") or ""),
            "agent": row["agentIdentity"],
            "worktree_label": Path(str(row.get("worktreePath") or "")).name,  # a name, never the machine's path
            "branch": branch.removeprefix("refs/heads/"),
            "task_id": _bound_task(board, handle),
        })
    return sessions


def create_card_from_session(board: Board, row: dict, title: str | None, event_id: str | None = None) -> dict:
    """A card for this session in its repository, bound to it. A session that already has a card keeps that one."""
    handle = str(row["handle"])
    existing = _bound_task(board, handle)
    if existing is not None:
        return {"task_id": existing, "created": False}
    name = (title or "").strip() or str(row.get("title") or "").strip() or f"{row.get('agentIdentity') or 'agent'} session {handle[:8]}"
    path = str(row.get("worktreePath") or "")
    if not path:
        raise NotFound("the session has no working folder, so its repository is unknown")
    task = board.create_task(path, name, event_id=event_id)
    board.bind_session(task["task_id"], ADAPTER, handle)
    return {"task_id": task["task_id"], "created": True, "title": task["title"]}
