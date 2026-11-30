"""Role briefs: the text that defines a role, loaded from roles/<role>.md and pinned by hash per intent."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path


def default_roles_dir() -> Path:
    override = os.environ.get("AGENT_HANDOFF_ROLES_DIR")
    return Path(override) if override else Path(__file__).resolve().parents[2] / "roles"


class RoleBriefs:
    def __init__(self, directory: Path | str | None = None):
        self.directory = Path(directory) if directory is not None else default_roles_dir()

    def snapshot(self, role: str) -> dict | None:
        """Return {'role', 'sha256', 'text'} for a role, or None when the role has no brief file."""
        path = self.directory / f"{role}.md"
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip() + "\n"
        return {"role": role, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text}
