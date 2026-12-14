"""Open the repo a card belongs to as an Orca workspace, once, so its work shows up where the person is looking.

Observed on this machine (Orca CLI): `repo list` shows registered projects with their `path`; `repo add --path P
[--kind folder]` registers one; `worktree activate --worktree path:P` opens a git workspace and answers
`activated: true`. A plain folder cannot be activated from the CLI, so it is only registered. Nothing here sends
anything to a running agent. An Orca that is missing or busy never blocks a card: the answer says so and the next
card tries again.
"""

from __future__ import annotations

from pathlib import Path

from .board import Board
from .errors import BoardError, TransportError
from .store import utc_now


class WorkspaceOpener:
    def __init__(self, board: Board, cli):
        self._board = board
        self._cli = cli

    def _checkout(self, repo_id: str) -> tuple[Path, str] | None:
        conn = self._board.store.conn
        repo = conn.execute("SELECT kind FROM repos WHERE repo_id = ?", (repo_id,)).fetchone()
        if repo is None:
            return None
        for row in conn.execute("SELECT path FROM checkouts WHERE repo_id = ? ORDER BY checkout_id", (repo_id,)):
            if Path(row["path"]).is_dir():
                return Path(row["path"]).resolve(), repo["kind"]
        return None

    def ensure(self, repo_id: str) -> dict:
        """Register and open the repo's workspace in Orca the first time; do nothing after that."""
        conn = self._board.store.conn
        key = f"workspace_opened:{repo_id}"
        if conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone():
            return {"status": "already_open", "repo_id": repo_id}
        found = self._checkout(repo_id)
        if found is None:
            return {"status": "skipped", "repo_id": repo_id}
        path, kind = found
        try:
            known = {
                str(Path(item["path"]).resolve())
                for item in self._cli.call("repo", "list").get("repos") or []
                if isinstance(item, dict) and item.get("path")
            }
            if str(path) not in known:
                args = ["repo", "add", "--path", str(path)]
                if kind == "folder":
                    args += ["--kind", "folder"]
                self._cli.call(*args)
            if kind == "folder":
                status = "registered"
            else:
                self._cli.call("worktree", "activate", "--worktree", f"path:{path}")
                status = "opened"
        except (TransportError, BoardError) as error:
            return {"status": "unavailable", "repo_id": repo_id, "code": getattr(error, "code", "error")}
        now = utc_now()
        self._board.store.execute_write(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)", (key, status, now)
        )
        self._board.usage.record("workspace_opened", repo_id=repo_id, outcome=status)
        return {"status": status, "repo_id": repo_id}
