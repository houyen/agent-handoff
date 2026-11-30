"""The board's own Orca terminal, named as `--from` on orchestration commands.

A board service started outside Orca (for example by launchd) has no calling terminal. Orca then refuses the
command, or acts for whichever terminal looks active, so a worker's messages reach a user's own session. The board
keeps one plain terminal for itself instead. Orca types its messages into that terminal; a `cat` there swallows
them, because the board reads worker state from `worker-show` and HTTP reports, never from messages.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from .errors import TransportError
from .json_map import JsonMap
from .orca_cli import OrcaCli

TITLE = "agent-handoff board"
COMMAND = "printf 'agent-handoff board: Orca messages typed here are ignored. Leave this terminal open.\\n'; " \
          "stty -echo; cat >/dev/null"


class SenderTerminal:
    def __init__(self, cli: OrcaCli, path: Path | str, default_worktree: Callable[[], str | None]):
        """`cli` must not itself use this object as its sender. `default_worktree` returns a folder Orca knows,
        where the terminal is opened when none exists."""
        self._cli = cli
        self._store = JsonMap(path)
        self._default_worktree = default_worktree
        self._lock = threading.Lock()

    def handle(self) -> str | None:
        """The live board terminal, opened if needed. None when Orca or a folder to open it in is unavailable."""
        with self._lock:
            try:
                stored = self._store.get("handle")
                if stored and self._is_live(stored):
                    return stored
                worktree = self._default_worktree()
                if not worktree:
                    return None
                result = self._cli.call("terminal", "create", "--worktree", f"path:{worktree}", "--title", TITLE,
                                        "--command", COMMAND)
            except TransportError:
                return None
            handle = (result.get("terminal") or {}).get("handle")
            if not handle:
                return None
            self._store.put("handle", str(handle))
            return str(handle)

    def _is_live(self, handle: str) -> bool:
        rows = self._cli.call("terminal", "list").get("terminals") or []
        return any(row.get("handle") == handle and row.get("connected") for row in rows)
