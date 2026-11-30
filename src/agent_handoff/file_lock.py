"""An advisory lock on a file path, so two processes cannot read-modify-write the same JSON file at once.

The service and the command line both write the agent registry and the terminal and run maps. Each write reads the
file, changes it and writes it back, so without a lock the later writer silently undoes the earlier one. The lock
is held only around that one step, on a sidecar `<file>.lock`, and the OS drops it if the process dies.
"""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import BoardError


class FileLockTimeout(BoardError):
    code = "file_locked"


@contextmanager
def file_lock(path: Path | str, timeout: float = 10.0):
    lock_path = Path(f"{path}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise FileLockTimeout(f"{Path(path).name} is being written by another process") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(handle)  # closing the descriptor releases the lock
