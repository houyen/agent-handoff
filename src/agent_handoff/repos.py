"""Stable repo identity.

A git repo gets a random UUID stored in `<git-common-dir>/agent-handoff-id`. The common dir is shared by
every linked worktree of one repo and is never committed, so all worktrees map to one repo id while two
repos with the same folder name get different ids. Plain folders (no git) are identified by real path.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import BoardError, InvalidInput
from .store import Store, utc_now

MARKER_NAME = "agent-handoff-id"


@dataclass(frozen=True)
class RepoRef:
    repo_id: str
    kind: str  # 'git' | 'folder'
    display_name: str
    checkout_path: str


class RepoIdentityConflict(BoardError):
    code = "repo_identity_conflict"


def _git(path: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _read_or_create_marker(marker: Path, proposed_id: str) -> str:
    """Create the marker exclusively so two racing processes agree on one id."""
    try:
        with open(marker, "x", encoding="utf-8") as handle:
            handle.write(proposed_id + "\n")
        return proposed_id
    except FileExistsError:
        return marker.read_text(encoding="utf-8").strip()


def resolve_repo(store: Store, path: Path | str) -> RepoRef:
    """Return the repo for `path`, registering the repo and checkout on first sight."""
    real = Path(path).expanduser().resolve()
    if not real.exists():
        raise InvalidInput(f"path does not exist: {real}")
    probe = real if real.is_dir() else real.parent

    top = _git(probe, "rev-parse", "--show-toplevel")
    common = _git(probe, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if top and common:
        return _resolve_git(store, Path(top).resolve(), Path(common).resolve())
    return _resolve_folder(store, probe)


def _resolve_git(store: Store, toplevel: Path, common_dir: Path) -> RepoRef:
    marker = common_dir / MARKER_NAME
    row = store.conn.execute("SELECT repo_id FROM checkouts WHERE path = ?", (str(toplevel),)).fetchone()
    if row is not None:
        repo_id = row["repo_id"]
        marker_id = _read_or_create_marker(marker, repo_id)
        if marker_id != repo_id:
            raise RepoIdentityConflict(
                f"checkout {toplevel} is registered as {repo_id} but its repo marker says {marker_id}"
            )
    else:
        repo_id = _read_or_create_marker(marker, str(uuid.uuid4()))

    main_dir = common_dir.parent if common_dir.name == ".git" else common_dir
    return _register(store, repo_id, "git", main_dir.name, toplevel)


def _resolve_folder(store: Store, folder: Path) -> RepoRef:
    row = store.conn.execute("SELECT repo_id FROM checkouts WHERE path = ?", (str(folder),)).fetchone()
    repo_id = row["repo_id"] if row is not None else str(uuid.uuid4())
    return _register(store, repo_id, "folder", folder.name, folder)


def _register(store: Store, repo_id: str, kind: str, display_name: str, checkout: Path) -> RepoRef:
    now = utc_now()
    with store.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO repos (repo_id, display_name, kind, created_at) VALUES (?, ?, ?, ?)",
            (repo_id, display_name, kind, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO checkouts (repo_id, path, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?)",
            (repo_id, str(checkout), now, now),
        )
        conn.execute("UPDATE checkouts SET last_seen_at = ? WHERE path = ?", (now, str(checkout)))
    return RepoRef(repo_id=repo_id, kind=kind, display_name=display_name, checkout_path=str(checkout))


def find_checkout_containing(store: Store, file_path: Path) -> tuple[str, str] | None:
    """Return (repo_id, relative path) for the longest registered checkout that contains the file."""
    real = os.path.realpath(file_path)
    best: tuple[str, str] | None = None
    best_len = -1
    for row in store.conn.execute("SELECT repo_id, path FROM checkouts"):
        root = row["path"]
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            if len(root) > best_len:
                best_len = len(root)
                best = (row["repo_id"], os.path.relpath(real, root))
    return best
