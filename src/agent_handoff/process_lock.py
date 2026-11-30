"""Only one process at a time drives dispatching for a board.

Dispatch passes read host state, move attempts, release sessions and remove worktrees. Two processes doing that at
once repeat host calls and race on the marks they keep (stall, idle, session). A service that dispatches therefore
holds this lock for as long as it runs, and a command line dispatch command takes it for the length of the command.
Writes to the board database itself stay safe either way, because every write transaction is BEGIN IMMEDIATE.
The lock is an OS file lock, so it is dropped if the holder dies, and the holder's pid in the file only explains
a refusal.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path

from .errors import BoardError


class DispatcherBusy(BoardError):
    code = "dispatcher_busy"


class DispatcherLock:
    def __init__(self, home: Path | str):
        self._path = Path(home).expanduser() / "dispatcher.lock"
        self._handle: int | None = None

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                holder = os.pread(handle, 32, 0).decode("ascii", "ignore").strip()
            finally:
                os.close(handle)
            who = f" (process {holder})" if holder.isdigit() else ""
            raise DispatcherBusy(
                f"another process{who} is running dispatch for this board; use its board, or stop it first"
            ) from None
        os.ftruncate(handle, 0)
        os.pwrite(handle, str(os.getpid()).encode("ascii"), 0)
        self._handle = handle

    def release(self) -> None:
        if self._handle is not None:
            os.close(self._handle)
            self._handle = None

    def __enter__(self) -> "DispatcherLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
