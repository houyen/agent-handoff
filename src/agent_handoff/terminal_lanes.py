"""Which terminal the board started for an agent profile running a given model in a given worktree.

A terminal running the Antigravity TUI retitles itself (observed: whatever title it was created with, it becomes the
command name), so the title cannot tell two models of the same profile apart. The board remembers the handle it
was given instead. The file sits next to the agent registry, is per machine (handles mean nothing elsewhere), and a
damaged or stale entry only costs one extra terminal, never a wrong send: the caller still checks the terminal.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class LaneStore:
    def __init__(self, path: Path | str):
        self._path = Path(path)

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}

    def _save(self, lanes: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=self._path.parent, prefix=".lanes-", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(lanes, stream, indent=2, sort_keys=True)
                stream.write("\n")
            os.replace(temp, self._path)
        except BaseException:
            if os.path.exists(temp):
                os.unlink(temp)
            raise

    def get(self, key: str) -> str | None:
        return self._load().get(key)

    def put(self, key: str, handle: str) -> None:
        lanes = self._load()
        lanes[key] = handle
        self._save(lanes)

    def forget(self, key: str) -> None:
        lanes = self._load()
        if lanes.pop(key, None) is not None:
            self._save(lanes)
