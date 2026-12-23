"""The board's own Orca terminal, named as `--from` on orchestration commands.

A board service started outside Orca (for example by launchd) has no calling terminal. Orca then refuses the
command, or acts for whichever terminal looks active, so a worker's messages reach a user's own session. The board
keeps one plain terminal for itself instead. Orca types its messages into that terminal; a `cat` there swallows
them, because the board reads worker state from `worker-show` and HTTP reports, never from messages.

A service started inside an Orca terminal is bound to it: Orca refuses to let it send as any other. That terminal is
then the sender, and the service itself swallows what Orca types there (`discard_typed_input`).
"""

from __future__ import annotations

import os
import select
import signal
import termios
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from .errors import TransportError
from .json_map import JsonMap
from .orca_cli import OrcaCli

TITLE = "agent-handoff board"
COMMAND = "printf 'agent-handoff board: Orca messages typed here are ignored. Leave this terminal open.\\n'; " \
          "stty -echo; cat >/dev/null"

_STDIN = 0
_POLL_SECONDS = 0.2


def own_terminal() -> str | None:
    """The Orca terminal this process runs in, or None outside Orca."""
    return os.environ.get("ORCA_TERMINAL_HANDLE", "").strip() or None


@contextmanager
def discard_typed_input() -> Iterator[None]:
    """Inside an Orca terminal, swallow what is typed there until the block ends, so the shell does not run it later.
    Does nothing outside Orca or when stdin is not a terminal."""
    if own_terminal() is None or not os.isatty(_STDIN):
        yield
        return
    stopping = threading.Event()
    thread = threading.Thread(target=_discard_until, args=(stopping,), name="agent-handoff-typed-input", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopping.set()
        thread.join(timeout=2)


def _in_foreground() -> bool:
    try:
        return os.tcgetpgrp(_STDIN) == os.getpgrp()
    except OSError:  # the terminal is gone, or is not the one that controls this process
        return False


def _discard_until(stopping: threading.Event) -> None:
    # The shell can move this process to the background right after a foreground check. With SIGTTIN and SIGTTOU
    # blocked, a read then fails instead of stopping the service. The rest are blocked so that Ctrl-C goes to the
    # main thread. The mask is per thread, so agents started by other threads do not inherit it.
    signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    while not stopping.is_set():
        try:
            # Checked again on every pass: `fg` and `bg` move a running process.
            if _in_foreground():
                if not select.select([_STDIN], [], [], _POLL_SECONDS)[0] or os.read(_STDIN, 4096):
                    continue
        except OSError:
            pass
        # In the background, after Ctrl-D or after a failed read: the terminal may still look readable, so wait.
        stopping.wait(_POLL_SECONDS)
    # A read returns whole lines only; this also drops a line that has no Enter yet.
    if _in_foreground():
        try:
            termios.tcflush(_STDIN, termios.TCIFLUSH)
        except termios.error:
            pass


class SenderTerminal:
    def __init__(self, cli: OrcaCli, path: Path | str, default_worktree: Callable[[], str | None]):
        """`cli` must not itself use this object as its sender. `default_worktree` returns a folder Orca knows,
        where the terminal is opened when none exists."""
        self._cli = cli
        self._store = JsonMap(path)
        self._default_worktree = default_worktree
        self._lock = threading.Lock()

    def handle(self) -> str | None:
        """The terminal this service runs in, else the live board terminal, opened if needed. None when Orca or a
        folder to open it in is unavailable."""
        own = own_terminal()
        if own:
            # Not stored: a service outside Orca on the same home still uses the remembered terminal.
            return own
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
