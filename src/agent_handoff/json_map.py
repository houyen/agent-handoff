"""A small persistent map of text to text in one JSON file, safe for several writing processes.

Used for facts that belong to this machine and its host (the terminal started for a model, the Run created for a
request), so they live next to the agent registry and not in the board database. A damaged file reads as empty:
losing an entry costs one extra lookup or terminal, never a wrong action.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .file_lock import file_lock


class JsonMap:
    def __init__(self, path: Path | str, limit: int | None = None):
        self._path = Path(path)
        self._limit = limit  # keep only this many newest entries

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}

    def _save(self, entries: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=self._path.parent, prefix=".map-", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(entries, stream, indent=2)
                stream.write("\n")
            os.replace(temp, self._path)
        except BaseException:
            if os.path.exists(temp):
                os.unlink(temp)
            raise

    def items(self) -> dict:
        return self._load()

    def get(self, key: str) -> str | None:
        return self._load().get(key)

    def put(self, key: str, value: str) -> None:
        with file_lock(self._path):
            entries = self._load()
            entries.pop(key, None)  # re-insert last, so the newest entries are the ones kept
            entries[key] = value
            if self._limit is not None and len(entries) > self._limit:
                entries = dict(list(entries.items())[-self._limit:])
            self._save(entries)

    def forget(self, key: str) -> None:
        with file_lock(self._path):
            entries = self._load()
            if entries.pop(key, None) is not None:
                self._save(entries)
