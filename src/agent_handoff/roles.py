"""Role briefs: the text that defines a role, loaded from roles/<role>.md and pinned by hash per intent."""

from __future__ import annotations

import hashlib
import os
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path


def _package_roles_dir() -> Traversable | None:
    try:
        candidate = resources.files("agent_handoff").joinpath("_roles")
    except (ModuleNotFoundError, TypeError):
        return None
    if not candidate.is_dir():
        return None
    try:
        if any(item.name.endswith(".md") for item in candidate.iterdir()):
            return candidate
    except OSError:
        return None
    return None


def default_roles_dir() -> Path | Traversable:
    override = os.environ.get("AGENT_HANDOFF_ROLES_DIR")
    if override:
        return Path(override)
    packaged = _package_roles_dir()
    if packaged is not None:
        return packaged
    return Path(__file__).resolve().parents[2] / "roles"


class RoleBriefs:
    def __init__(self, directory: Path | str | Traversable | None = None):
        if directory is None:
            self.directory: Path | Traversable = default_roles_dir()
        elif isinstance(directory, (str, Path)):
            self.directory = Path(directory)
        else:
            self.directory = directory

    def snapshot(self, role: str) -> dict | None:
        """Return {'role', 'sha256', 'text'} for a role, or None when the role has no brief file."""
        path = self.directory.joinpath(f"{role}.md")
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip() + "\n"
        return {"role": role, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text}
