"""Per-attempt git worktrees: create one for a writing attempt, save its changes, remove it when it is safe.

Policy (see the per-attempt worktree section of docs/agent-coordination-orca-orchestration.md):
  * A worktree is created only for a target written `<profile>@isolated:<repo path>`, named after the attempt,
    from the repo's current commit. Changes that are not committed in the repo are NOT in it.
  * When the attempt finishes, the board saves the worktree's full state as a git tree and stores the patch against
    the base commit as a `diff` artifact. The board makes this record itself; it does not trust the agent's own.
  * A worktree is removed only when the attempt is finished, its changes are saved, and the tree on disk still
    equals the saved tree. If it changed, the changes are saved again and nothing is removed.
  * A failed attempt keeps its worktree as evidence until the user removes it, unless nothing changed in it.
    A working copy the user pins (`kept`) is left alone by every pass until the user removes or unpins it.
  * Nothing is ever removed because of age.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import adapters
from . import attempt_worktrees as store
from . import copy_rules
from . import intents
from .board import Board
from .errors import BoardError, InvalidInput, NotFound, TransportError
from .orca_cli import OrcaCli
from .store import utc_now
from typing import Callable, NamedTuple, Protocol, runtime_checkable

from .worktree_git import (
    branch_commit, changed_paths,
    DiffApplyError, GitError, PatchTooLarge, apply_diffs_and_commit, commit_exists, commit_tree, delete_branch,
    diff_between, diff_snapshot_parent,
    head_commit, ignored_files, oversize_paths, snapshot_tree, tree_without, untracked_summary,
    worktree_add, worktree_list, worktree_prune, worktree_remove,
)

ISOLATED_PREFIX = "isolated:"
WORKING_TREE_PREFIX = "isolated-wt:"
DIFF_PREFIX = "isolated-diff:"
DEFAULT_MAX_SNAPSHOT_BYTES = 20_000_000
TERMINAL_ATTEMPT_STATES = ("succeeded", "failed", "cancelled")
DEFAULT_MAX_PATCH_BYTES = 5_000_000
DEFAULT_MAX_FILE_BYTES = 1_000_000
LEFT_OUT_LIMIT = 50
LEFT_OUT_NOTE_PREFIX = "left out of the diff"
OVERSIZE_LEFT_OUT_PREFIX = f"{LEFT_OUT_NOTE_PREFIX} (kept in the working copy):"
GENERATED_LEFT_OUT_PREFIX = f"{LEFT_OUT_NOTE_PREFIX} (generated):"
LEFT_OUT_NOTE_NAMES = 5
CACHE_CLONE_TIMEOUT_S = 600.0
CACHES_SETTING_PREFIX = "caches:"
REBUILDABLE_IGNORED_SEGMENTS = frozenset({
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".next", ".turbo", ".cache",
    "dist", "build", "target", "coverage", ".DS_Store",
    ".coverage", "htmlcov", ".hypothesis", ".eslintcache",
})
_COMPARE_CHUNK_BYTES = 64 * 1024


class WorktreeChanged(BoardError):
    code = "worktree_changed"


class WorktreeIgnoredFiles(BoardError):
    code = "worktree_ignored_files"


class WorktreeNotRemovable(BoardError):
    code = "worktree_not_removable"


class Isolation(NamedTuple):
    profile: str
    repo_path: str
    base: str  # "head", "working_tree", or "head_with_diffs"


def parse_isolated(session_ref: str) -> Isolation | None:
    """`p@isolated:/r` starts from HEAD; `p@isolated-wt:/r` from working state; `p@isolated-diff:/r` from HEAD+diffs."""
    profile, sep, rest = session_ref.partition("@")
    if not sep:
        return None
    for prefix, base in (
        (ISOLATED_PREFIX, "head"),
        (WORKING_TREE_PREFIX, "working_tree"),
        (DIFF_PREFIX, "head_with_diffs"),
    ):
        if rest.startswith(prefix) and rest[len(prefix):]:
            return Isolation(profile, rest[len(prefix):], base)
    return None


def worktree_name(namespace: str, attempt_id: str) -> str:
    safe = re.sub(r"[^a-z0-9-]+", "-", f"{namespace}-{attempt_id}".lower()).strip("-")
    return f"ah-{safe}"[:60]


def _failed_without_agent_report(view: dict) -> bool:
    """True when the attempt failed on the host without an agent report (for example, the worker died early)."""
    if view.get("state") != "failed":
        return False
    for event in reversed(view.get("events") or []):
        if event.get("to") == "failed":
            evidence = event.get("evidence") or {}
            return evidence.get("via") == "orca_worker_status" and evidence.get("delivered") != "no"
    return False


def _left_out_note(oversize: list[tuple[str, int]]) -> str:
    shown = [f"{path} ({size / 1_000_000:.1f} MB)" for path, size in oversize[:LEFT_OUT_NOTE_NAMES]]
    if len(oversize) > LEFT_OUT_NOTE_NAMES:
        shown.append(f"and {len(oversize) - LEFT_OUT_NOTE_NAMES} more")
    return f"{OVERSIZE_LEFT_OUT_PREFIX} {', '.join(shown)}"


def _generated_left_out_note(paths: list[str]) -> str:
    shown = list(paths[:LEFT_OUT_NOTE_NAMES])
    if len(paths) > LEFT_OUT_NOTE_NAMES:
        shown.append(f"and {len(paths) - LEFT_OUT_NOTE_NAMES} more")
    return f"{GENERATED_LEFT_OUT_PREFIX} {', '.join(shown)}"


def _ignored_files_message(paths: list[str]) -> str:
    shown = list(paths[:LEFT_OUT_NOTE_NAMES])
    if len(paths) > LEFT_OUT_NOTE_NAMES:
        shown.append(f"and {len(paths) - LEFT_OUT_NOTE_NAMES} more")
    return (
        "Git ignores these files so they were not saved with the card: "
        f"{', '.join(shown)}. Move what you need out of the working copy, or remove it and discard them."
    )


def _is_rebuildable_ignored(path: str) -> bool:
    if path.endswith((".pyc", ".tsbuildinfo", ".egg-info/")):
        return True
    parts = path.rstrip("/").split("/")
    return any(part in REBUILDABLE_IGNORED_SEGMENTS for part in parts) or any(
        part.endswith(".egg-info") for part in parts[:-1]
    )


def _is_under_provided_cache(path: str, provided: tuple[str, ...]) -> bool:
    clean = path.rstrip("/")
    return any(clean == cache or clean.startswith(cache + "/") for cache in provided)


def _open_regular_nofollow(root: Path, rel: str) -> tuple[int, os.stat_result] | None:
    """Open `root / rel` as a regular file without following any symlink along `rel`, or return None."""
    current = root
    parts = rel.split("/")
    for part in parts[:-1]:
        current = current / part
        try:
            st = os.lstat(current)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
    target = current / parts[-1]
    # O_NONBLOCK: opening a named pipe must not wait for a writer; the type is checked below.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        return fd, st
    except OSError:
        os.close(fd)
        return None


def _files_identical_to_main(wt_root: Path, main_root: Path, rel: str) -> bool:
    """True only when `wt_root / rel` and `main_root / rel` are regular files with identical bytes (no symlinks)."""
    wt_opened = _open_regular_nofollow(wt_root, rel)
    if wt_opened is None:
        return False
    wt_fd, wt_stat = wt_opened
    main_opened = _open_regular_nofollow(main_root, rel)
    if main_opened is None:
        os.close(wt_fd)
        return False
    main_fd, main_stat = main_opened
    with os.fdopen(wt_fd, "rb") as wt_file, os.fdopen(main_fd, "rb") as main_file:
        if wt_stat.st_size != main_stat.st_size:
            return False
        try:
            while True:
                left = wt_file.read(_COMPARE_CHUNK_BYTES)
                right = main_file.read(_COMPARE_CHUNK_BYTES)
                if left != right:
                    return False
                if not left:
                    return True
        except OSError:
            return False


def _expand_ignored_dir(wt_root: Path, main_root: Path, rel_dir: str, provided: tuple[str, ...]) -> list[str]:
    """Walk a collapsed ignored folder without following symlinks; return unsaved repo-relative paths inside it."""
    clean_dir = rel_dir.rstrip("/")
    try:
        st = os.lstat(wt_root / clean_dir)
    except OSError:
        return [rel_dir]
    if not stat.S_ISDIR(st.st_mode):
        return [rel_dir]
    unsaved: list[str] = []
    stack = [clean_dir]
    while stack:
        current_rel = stack.pop()
        try:
            with os.scandir(wt_root / current_rel) as it:
                entries = list(it)
        except OSError:
            unsaved.append(f"{current_rel}/")
            continue
        for entry in entries:
            child_rel = f"{current_rel}/{entry.name}"
            try:
                is_link = entry.is_symlink()
                is_dir = not is_link and entry.is_dir(follow_symlinks=False)
            except OSError:
                unsaved.append(child_rel)
                continue
            if is_dir:
                dir_rel = f"{child_rel}/"
                if _is_rebuildable_ignored(dir_rel) or _is_under_provided_cache(dir_rel, provided):
                    continue
                stack.append(child_rel)
            else:
                if _is_rebuildable_ignored(child_rel) or _is_under_provided_cache(child_rel, provided):
                    continue
                if is_link or not _files_identical_to_main(wt_root, main_root, child_rel):
                    unsaved.append(child_rel)
    return unsaved


def _has_left_out_note(row: dict) -> bool:
    return (row.get("note") or "").startswith(OVERSIZE_LEFT_OUT_PREFIX)


def _is_empty_copy(row: dict | None, view: dict) -> bool:
    return (
        row is not None
        and row["state"] == "captured"
        and row["diff_artifact_id"] is None
        and not _has_left_out_note(row)
        and view["state"] == "succeeded"
    )


def cache_report(conn, attempt_id: str) -> dict | None:
    """The caches cloned into the attempt's copy and the ones skipped, or None when no cache was declared.

    Shape: {"provided": [{"path", "seconds"}], "skipped": [{"path", "reason"}]}."""
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (f"{CACHES_SETTING_PREFIX}{attempt_id}",)
    ).fetchone()
    if row is None:
        return None
    try:
        report = json.loads(row["value"])
    except ValueError:
        return None
    if not isinstance(report, dict):
        return None
    return {"provided": list(report.get("provided") or []), "skipped": list(report.get("skipped") or [])}


def _clone_argv(source: Path, dest: Path, platform: str | None = None) -> list[str] | None:
    """A copy-on-write clone of directory `source` to the new path `dest`, never a link; None if unsupported."""
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        return ["cp", "-c", "-R", str(source), str(dest)]  # APFS clonefile
    if platform.startswith("linux"):
        return ["cp", "-R", "--reflink=auto", str(source), str(dest)]
    return None


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _discard_partial(dest: Path) -> None:
    """Remove what a failed clone left at `dest` (a path inside the copy that did not exist before the clone)."""
    try:
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        elif dest.is_dir():
            shutil.rmtree(dest, ignore_errors=True)
    except OSError:
        pass


def _clone_cache(main: Path, copy: Path, rel_path: str) -> dict:
    """Clone one declared cache directory from the main checkout into the same path in the copy.

    Returns {"path", "seconds"} on success, or {"path", "reason"} when the cache is skipped. Never raises for an
    expected failure: a skipped cache must not fail the copy."""
    source = main / rel_path
    dest = copy / rel_path
    if source.is_symlink():
        return {"path": rel_path, "reason": "it is a symlink in the main checkout"}
    if not source.is_dir():
        return {"path": rel_path, "reason": "it is missing in the main checkout"}
    if not _inside(source, main):
        return {"path": rel_path, "reason": "it resolves outside the main checkout"}
    try:
        if not copy_rules.is_git_ignored(main, rel_path):
            return {"path": rel_path, "reason": "it is not ignored by Git in the main checkout"}
        if not copy_rules.is_git_ignored(copy, rel_path):
            return {"path": rel_path, "reason": "it is not ignored by Git in this copy"}
    except copy_rules.CopyRulesError as error:
        return {"path": rel_path, "reason": f"git check-ignore failed: {str(error)[:160]}"}
    if dest.is_symlink() or dest.exists():
        if dest.is_dir() and not dest.is_symlink() and _inside(dest, copy):
            return {"path": rel_path, "seconds": 0.0}  # already there, from an earlier try at this copy
        return {"path": rel_path, "reason": "another file is in the way in this copy"}
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"path": rel_path, "reason": f"cannot create its parent folder: {error.strerror or error}"}
    if not _inside(dest.parent, copy):
        return {"path": rel_path, "reason": "its parent folder resolves outside this copy"}
    # Clone under a temporary name and rename it into place, so a board killed mid-clone never leaves a folder at
    # `dest` that a later try would take for a complete cache. A leftover from such a kill is cleared first.
    staging = dest.parent / f".{dest.name}.cloning"
    _discard_partial(staging)
    argv = _clone_argv(source, staging)
    if argv is None:
        return {"path": rel_path, "reason": f"no copy-on-write clone on this platform ({sys.platform})"}
    started = time.monotonic()
    try:
        completed = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=CACHE_CLONE_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired:
        _discard_partial(staging)
        return {"path": rel_path, "reason": f"the clone took longer than {CACHE_CLONE_TIMEOUT_S:g} s"}
    except OSError as error:
        _discard_partial(staging)
        return {"path": rel_path, "reason": f"the clone could not start: {error.strerror or error}"}
    seconds = round(time.monotonic() - started, 3)
    if completed.returncode != 0:
        _discard_partial(staging)
        detail = (completed.stderr or completed.stdout or "").strip()[:160] or f"exit {completed.returncode}"
        return {"path": rel_path, "reason": f"the clone failed: {detail}"}
    if staging.is_symlink() or not staging.is_dir():
        _discard_partial(staging)
        return {"path": rel_path, "reason": "the clone did not produce a directory"}
    try:
        os.rename(staging, dest)
    except OSError as error:
        _discard_partial(staging)
        return {"path": rel_path, "reason": f"the clone could not be moved into place: {error.strerror or error}"}
    return {"path": rel_path, "seconds": float(seconds)}


def _save_captured(txn, attempt_id: str, tree: str, artifact_id: str | None, note: str | None) -> dict:
    row = store.mark_captured(txn, attempt_id, tree, artifact_id)
    if row["note"] != note:
        txn.execute("UPDATE attempt_worktrees SET note = ? WHERE attempt_id = ?", (note, attempt_id))
        row = store.get(txn, attempt_id)
    return row


@runtime_checkable
class WorktreeHost(Protocol):
    """Host operations needed by WorktreeManager to manage per-attempt working copies."""

    def find(self, name: str) -> dict | None: ...
    def create(self, name: str, repo_path: str, base_commit: str) -> dict: ...
    def remove(self, path: str) -> None: ...


class OrcaWorktreeHost:
    """The three host operations the manager needs, over the orca CLI."""

    def __init__(self, cli: OrcaCli):
        self._cli = cli

    def find(self, name: str) -> dict | None:
        """The worktree whose display name is exactly `name`. `worktree create` is NOT idempotent: creating the
        same name twice makes a second worktree called `<name>-2`, so callers must look first."""
        matches = [
            w for w in self._cli.call("worktree", "list", "--limit", "500").get("worktrees") or []
            if w.get("displayName") == name
        ]
        if len(matches) > 1:
            raise TransportError(f"more than one worktree is named {name!r}", code="worktree_ambiguous")
        return matches[0] if matches else None

    def create(self, name: str, repo_path: str, base_commit: str) -> dict:
        try:
            result = self._cli.call(
                "worktree", "create", "--name", name, "--repo", f"path:{repo_path}", "--base-branch", base_commit,
                "--setup", "skip", timeout_s=120.0,
            )
        except TransportError as error:
            if error.code in ("timeout", "bad_output"):  # it may have been created anyway
                found = self.find(name)
                if found is not None:
                    return found
            raise TransportError(f"could not create the worktree: {error.message}", code="worktree_create_failed") from error
        worktree = result.get("worktree") or {}
        if not worktree.get("path"):
            raise TransportError("orca did not return the worktree path", code="bad_output")
        return worktree

    def remove(self, path: str) -> None:
        try:
            self._cli.call("worktree", "rm", "--worktree", f"path:{path}", "--force", "--delete-branch", timeout_s=120.0)
        except TransportError as error:
            if error.code == "selector_not_found":
                return  # already gone
            raise


OrcaWorktrees = OrcaWorktreeHost


class GitWorktreeHost:
    """Per-attempt detached git worktrees under `<home>/worktrees/<name>`, requiring no Orca CLI."""

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser().resolve()

    def _path_for(self, name: str) -> Path:
        if not isinstance(name, str) or not name or Path(name).name != name or name in (".", ".."):
            raise TransportError(f"invalid worktree name: {name!r}", code="worktree_create_failed")
        return self.root / name

    def owns(self, path: str | Path) -> bool:
        try:
            resolved = Path(path).expanduser().resolve()
        except OSError:
            return False
        return resolved != self.root and resolved.is_relative_to(self.root)

    def find(self, name: str) -> dict | None:
        try:
            target = self._path_for(name)
        except TransportError:
            return None
        if not target.is_dir():
            return None
        try:
            entries = worktree_list(target)
        except GitError:
            return None
        resolved_target = target.resolve()
        for entry in entries:
            if not entry.get("prunable") and Path(entry["path"]).resolve() == resolved_target:
                return {
                    "displayName": name,
                    "path": str(resolved_target),
                    "branch": entry.get("branch"),
                    "head": entry.get("head"),
                }
        return None

    def create(self, name: str, repo_path: str, base_commit: str) -> dict:
        target = self._path_for(name)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            worktree_prune(repo_path)
            worktree_add(repo_path, target, base_commit)
        except GitError as error:
            raise TransportError(
                f"could not create the worktree: {error}", code="worktree_create_failed"
            ) from error
        found = self.find(name)
        if found is None:
            raise TransportError("git did not register the worktree", code="worktree_create_failed")
        return found

    def remove(self, path: str) -> None:
        target = Path(path).expanduser().resolve()
        if not target.exists():
            return
        # Only copies this host made: never a path outside its root, also not one reached through a symlink.
        if not self.owns(target):
            raise TransportError("refusing to remove a worktree outside the board's worktree folder",
                                 code="worktree_remove_failed")
        try:
            entries = worktree_list(target)
        except GitError as error:
            raise TransportError(
                f"could not inspect the worktree: {error}", code="worktree_remove_failed"
            ) from error
        if not entries:
            return
        main_repo = Path(entries[0]["path"]).resolve()
        if target == main_repo:
            raise TransportError("refusing to remove the main repository", code="worktree_remove_failed")
        if not any(Path(entry["path"]).resolve() == target for entry in entries):
            return
        try:
            worktree_remove(main_repo, target)
        except GitError as error:
            raise TransportError(
                f"could not remove the worktree: {error}", code="worktree_remove_failed"
            ) from error


class WorktreeManager:
    def __init__(
        self,
        board: Board,
        cli: OrcaCli | None = None,
        namespace: str = "",
        max_patch_bytes: int = DEFAULT_MAX_PATCH_BYTES,
        max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        *,
        git_host: WorktreeHost | None = None,
        orca_host: WorktreeHost | None = None,
    ):
        self._max_snapshot_bytes = max_snapshot_bytes
        self._board = board
        self._namespace = namespace
        self._max_patch_bytes = max_patch_bytes
        self._max_file_bytes = max_file_bytes
        if orca_host is not None:
            self._orca_host: WorktreeHost | None = orca_host
        elif cli is not None:
            self._orca_host = OrcaWorktreeHost(cli)
        else:
            self._orca_host = None
        if git_host is not None:
            self._git_host: WorktreeHost | None = git_host
        elif self._orca_host is None:
            self._git_host = GitWorktreeHost(board.store.home / "worktrees")
        else:
            self._git_host = None

    @property
    def _host(self) -> WorktreeHost:
        if self._orca_host is not None:
            return self._orca_host
        assert self._git_host is not None
        return self._git_host

    @_host.setter
    def _host(self, value: WorktreeHost) -> None:
        if self._orca_host is not None:
            self._orca_host = value
        else:
            self._git_host = value

    def _host_for_attempt(self, view: dict) -> WorktreeHost:
        adapter = (view.get("target") or {}).get("adapter") or ""
        if adapters.has_capability(adapter, "workspace"):
            if self._orca_host is None:
                raise TransportError("Orca worktree host is not configured", code="worktree_host_unavailable")
            return self._orca_host
        if self._git_host is not None:
            return self._git_host
        if self._orca_host is not None:
            return self._orca_host
        raise TransportError("no worktree host is configured", code="worktree_host_unavailable")

    def _host_for_row(self, row: dict, view: dict) -> WorktreeHost:
        adapter = (view.get("target") or {}).get("adapter") or ""
        if adapters.has_capability(adapter, "workspace"):
            if self._orca_host is None:
                raise TransportError("Orca worktree host is not configured", code="worktree_host_unavailable")
            return self._orca_host
        if self._git_host is not None:
            owns = getattr(self._git_host, "owns", None)
            if callable(owns) and not owns(row["path"]) and self._orca_host is not None:
                return self._orca_host
            return self._git_host
        if self._orca_host is not None:
            return self._orca_host
        raise TransportError("no worktree host is configured", code="worktree_host_unavailable")

    # ---- create -------------------------------------------------------------------------------

    def prepare(
        self,
        attempt_id: str,
        repo_path: str,
        base: str = "head",
        diffs: list[Path | str | bytes] | None = None,
        *,
        exclude: list[str] | None = None,
        captured_base: str | None = None,
    ) -> dict:
        """The attempt's worktree record, creating the worktree if needed. Safe to call again after a crash.

        base="working_tree" starts the worktree from a snapshot of the repo's uncommitted state (tracked edits and
        untracked files not covered by .gitignore are copied into the agent's worktree). base="head_with_diffs" starts
        from HEAD or a shared captured base, applies diffs in order, and creates a worktree at the resulting snapshot.
        The snapshot becomes the base of the saved diff, so that diff holds only what the agent changed."""
        conn = self._board.store.conn
        existing = store.get(conn, attempt_id)
        if existing is not None:
            if not Path(existing["path"]).is_dir():
                raise TransportError("the attempt's worktree directory is missing", code="worktree_missing")
            return existing
        repo = Path(repo_path).expanduser()
        if not repo.is_dir():
            raise TransportError("the repository path does not exist", code="worktree_repo_missing")
        patches: list[bytes] = []
        if base == "head_with_diffs":
            if not diffs:
                raise TransportError("no diff inputs were provided for head_with_diffs", code="no_diff_inputs")
            patches = self._read_diffs(diffs)
        try:
            head = head_commit(repo)
        except GitError as error:
            raise TransportError(f"cannot read the repository: {error}", code="worktree_git_failed") from error
        host = self._host_for_attempt(intents.attempt_view(conn, attempt_id))
        name = worktree_name(self._namespace, attempt_id)
        found = host.find(name)  # a crash after create and before register leaves one behind
        resolved_repo = str(repo.resolve())
        diff_base = None
        snapshot_message = f"agent-handoff: diff base snapshot for {attempt_id}"
        if found is not None:
            worktree = found
            if base == "head_with_diffs":
                try:
                    diff_base = diff_snapshot_parent(found["path"], snapshot_message)
                except GitError as error:
                    self._cleanup_failed_worktree(host, worktree, name, resolved_repo)
                    raise TransportError(str(error), code="worktree_git_failed") from error
            try:
                start = head_commit(found["path"]) if Path(found["path"]).is_dir() else (found.get("head") or head)
            except GitError:
                start = found.get("head") or head  # recovery: the worktree's own starting commit is the base
        elif base == "working_tree":
            left_out: list[str] = []
            untracked: list[str] = []
            start = self._snapshot_commit(repo, head, attempt_id, left_out, untracked, exclude)
            # Save the inventory before creating the worktree so a lost host reply can be recovered.
            with self._board.store.transaction() as txn:
                for key, value in ((f"leftout:{attempt_id}", left_out[:LEFT_OUT_LIMIT]),
                                   (f"untracked:{attempt_id}", untracked_summary(untracked))):
                    txn.execute(
                        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                        " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (key, json.dumps(value), utc_now()),
                    )
            worktree = host.create(name, resolved_repo, start)
        elif base == "head_with_diffs":
            try:
                diff_base = head
                try:
                    start = apply_diffs_and_commit(repo, head, patches, snapshot_message)
                except DiffApplyError as first_error:
                    if captured_base is None or captured_base == head or not commit_exists(repo, captured_base):
                        raise
                    diff_base = captured_base
                    try:
                        start = apply_diffs_and_commit(repo, diff_base, patches, snapshot_message)
                    except DiffApplyError:
                        raise first_error from None
            except DiffApplyError as error:
                raise TransportError(str(error), code="diff_does_not_apply") from error
            except GitError as error:
                raise TransportError(f"cannot build the diff snapshot: {error}", code="worktree_git_failed") from error
            worktree = host.create(name, resolved_repo, start)
        else:
            start = head
            worktree = host.create(name, resolved_repo, start)
        caches = self._clone_caches(attempt_id, Path(resolved_repo), Path(worktree["path"]))
        with self._board.store.transaction() as txn:
            row = store.register(
                txn, attempt_id, name, worktree["path"], worktree.get("branch"), resolved_repo, start, base,
            )
            if diff_base is not None:
                txn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT (key) DO NOTHING",
                    (f"diff_base:{attempt_id}", diff_base, utc_now()),
                )
            if caches is not None:
                txn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (f"{CACHES_SETTING_PREFIX}{attempt_id}", json.dumps(caches), utc_now()),
                )
            return row

    def _clone_caches(self, attempt_id: str, main: Path, copy: Path) -> dict | None:
        """Clone the repo's declared caches into a new copy. None when the repo declares no cache.

        A malformed copy-rules.json declares nothing here (capture notes it). Each cache's clone time is kept in
        the returned report, which `prepare` stores with the copy."""
        try:
            rules = copy_rules.load_copy_rules(self._board.store.home)
        except copy_rules.CopyRulesError:
            return None
        repo_id = self._repo_id_for_attempt(attempt_id, str(main))
        entry = rules.for_repo(repo_id) if repo_id else None
        if entry is None or not entry.caches:
            return None
        provided: list[dict] = []
        skipped: list[dict] = []
        for cache in entry.caches:
            if not copy.is_dir():
                result = {"path": cache.path, "reason": "the copy's folder is not on this machine"}
            else:
                result = _clone_cache(main, copy, cache.path)
            (provided if "seconds" in result else skipped).append(result)
        return {"provided": provided, "skipped": skipped}

    def captured_diff_base(self, opened: dict) -> str | None:
        """Only the board's capture of this exact version can supply a fallback base."""
        conn = self._board.store.conn
        artifact, version = opened["artifact_id"], opened["version"]
        recorded = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (f"diff_capture:{artifact}:{version}",),
        ).fetchone()
        if recorded:
            return recorded["value"]

        # Older captures lack a version record. Check the pinned blob against the saved tree.
        row = conn.execute(
            "SELECT w.repo_path, w.base_commit, w.tree_sha FROM attempt_worktrees w"
            " JOIN artifact_versions v ON v.artifact_id = w.diff_artifact_id"
            " WHERE w.diff_artifact_id = ? AND v.version = ? AND v.created_by = 'board'",
            (artifact, version),
        ).fetchone()
        if row is not None and row["tree_sha"] is not None:
            try:
                patch = diff_between(row["repo_path"], row["base_commit"], row["tree_sha"], self._max_patch_bytes)
            except GitError:
                return None
            if hashlib.sha256(patch).hexdigest() == opened["sha256"]:
                return row["base_commit"]
        return None

    @staticmethod
    def _read_diffs(diffs: list[Path | str | bytes]) -> list[bytes]:
        patches: list[bytes] = []
        for entry in diffs:
            if isinstance(entry, (bytes, bytearray)):
                patches.append(bytes(entry))
            else:
                try:
                    patches.append(Path(entry).read_bytes())
                except OSError as error:
                    raise TransportError(f"cannot read diff input: {error}", code="worktree_git_failed") from error
        return patches

    def _cleanup_failed_worktree(self, host: WorktreeHost, worktree: dict, name: str, repo_path: str) -> None:
        try:
            host.remove(worktree["path"])
        except TransportError:
            pass
        self._delete_own_branch({"name": name, "branch": worktree.get("branch"), "repo_path": repo_path})

    def _snapshot_commit(self, repo: Path, head: str, attempt_id: str, left_out: list[str],
                         untracked: list[str], exclude: list[str] | None) -> str:
        """HEAD itself when nothing is uncommitted, else an unreferenced commit holding the working state.

        Untracked files that look like secrets are left out of the copy and their paths added to `left_out`."""
        try:
            tree = snapshot_tree(repo, left_out=left_out, untracked=untracked, exclude=exclude, base_commit=head)
            changes = diff_between(repo, head, tree, self._max_snapshot_bytes)
            if not changes:
                return head
            return commit_tree(repo, tree, head, f"agent-handoff: working-tree snapshot for {attempt_id}")
        except PatchTooLarge as error:
            raise TransportError(
                f"the uncommitted changes are larger than {self._max_snapshot_bytes // 1_000_000} MB",
                code="worktree_snapshot_too_large",
            ) from error
        except GitError as error:
            raise TransportError(f"cannot snapshot the repository: {error}", code="worktree_git_failed") from error

    # ---- save ---------------------------------------------------------------------------------

    def _repo_id_for_attempt(self, attempt_id: str, repo_path: str) -> str | None:
        conn = self._board.store.conn
        checkout = conn.execute("SELECT repo_id FROM checkouts WHERE path = ?", (repo_path,)).fetchone()
        if checkout is not None:
            return checkout["repo_id"]
        task_id = intents.attempt_view(conn, attempt_id)["task_id"]
        task = conn.execute("SELECT repo_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return task["repo_id"] if task is not None else None

    def capture(self, attempt_id: str) -> dict:
        """Save the worktree's state (tree sha) and its patch against the base commit as a `diff` artifact."""
        conn = self._board.store.conn
        row = store.get(conn, attempt_id)
        if row is None:
            raise NotFound(f"attempt {attempt_id} has no worktree")
        if row["state"] == "removed":
            return row
        try:
            tree = snapshot_tree(row["path"])
            if row["state"] == "captured" and row["tree_sha"] == tree:
                return row  # nothing new
            capture_tree = tree
            extra_notes: list[str] = []
            try:
                rules = copy_rules.load_copy_rules(self._board.store.home)
            except copy_rules.CopyRulesError as error:
                extra_notes.append(
                    f"{copy_rules.FILE_NAME} is malformed (captured without filtering): {str(error)[:160]}"
                )
            else:
                repo_id = self._repo_id_for_attempt(attempt_id, row["repo_path"])
                repo_rules = rules.for_repo(repo_id) if repo_id else None
                if repo_rules and repo_rules.generated:
                    generated = [
                        path for path in changed_paths(row["path"], row["base_commit"], tree)
                        if repo_rules.matches_generated(path)
                    ]
                    if generated:
                        capture_tree = tree_without(row["path"], row["base_commit"], tree, generated)
                        extra_notes.append(_generated_left_out_note(generated))
            oversize_note: str | None = None
            try:
                patch = diff_between(row["path"], row["base_commit"], capture_tree, self._max_patch_bytes)
            except PatchTooLarge:
                oversize = oversize_paths(row["path"], row["base_commit"], capture_tree, self._max_file_bytes)
                if not oversize:
                    raise
                reduced = tree_without(row["path"], row["base_commit"], capture_tree, [path for path, _ in oversize])
                patch = diff_between(row["path"], row["base_commit"], reduced, self._max_patch_bytes)
                oversize_note = _left_out_note(oversize)
            note_parts = ([oversize_note] if oversize_note else []) + extra_notes
            note: str | None = "; ".join(note_parts) if note_parts else None
        except PatchTooLarge:
            return self._attention(attempt_id, f"the changes are larger than {self._max_patch_bytes // 1_000_000} MB")
        except GitError as error:
            return self._attention(attempt_id, f"cannot read the working copy: {str(error)[:160]}")
        artifact_id = row["diff_artifact_id"]
        if patch:
            task_id = intents.attempt_view(conn, attempt_id)["task_id"]
            scratch = self._board.store.tmp_dir / f"{attempt_id}-{hashlib.sha256(patch).hexdigest()[:12]}.diff"
            scratch.write_bytes(patch)
            try:
                artifact_id = self._board.add_artifact(
                    task_id, scratch, "diff", name=f"{attempt_id}.diff", created_by="board",
                    captured_base=row["base_commit"], attempt_id=attempt_id,
                )["artifact_id"]
            finally:
                scratch.unlink(missing_ok=True)
        with self._board.store.transaction() as txn:
            return _save_captured(txn, attempt_id, tree, artifact_id, note)

    def save_for_session_release(self, attempt_id: str) -> bool:
        """Save the accepted result before closing its terminal, unless the copy needs to stay open."""
        row = store.get(self._board.store.conn, attempt_id)
        if row is None or row["state"] == "removed":
            return True
        if row["state"] in ("kept", "needs_attention") or _has_left_out_note(row):
            return False
        if row["state"] == "created":
            row = self.capture(attempt_id)
        try:
            return (row["state"] == "captured" and not _has_left_out_note(row)
                    and snapshot_tree(row["path"]) == row["tree_sha"])
        except GitError:
            return False

    def _attention(self, attempt_id: str, note: str) -> dict:
        with self._board.store.transaction() as txn:
            current = store.get(txn, attempt_id)
            if current["state"] == "needs_attention":
                return current
            return store.mark_needs_attention(txn, attempt_id, note)

    # ---- remove -------------------------------------------------------------------------------

    def keep(self, attempt_id: str) -> dict:
        """Pin a saved working copy: no pass removes it, and the user can still remove it by hand.

        Only after its changes are saved, so pinning never stops them being captured. Repeating it changes nothing."""
        row = store.get(self._board.store.conn, attempt_id)
        if row is None:
            raise NotFound(f"attempt {attempt_id} has no worktree")
        if row["state"] == "kept":
            return row
        if row["state"] not in ("captured", "needs_attention"):
            raise InvalidInput("a working copy can be kept once its changes are saved and while it still exists")
        with self._board.store.transaction() as txn:
            return store.mark_kept(txn, attempt_id)

    def unkeep(self, attempt_id: str) -> dict:
        """Let go of a pinned working copy; the passes may remove it again once it is safe."""
        row = store.get(self._board.store.conn, attempt_id)
        if row is None:
            raise NotFound(f"attempt {attempt_id} has no worktree")
        if row["state"] != "kept":
            return row
        with self._board.store.transaction() as txn:
            return store.mark_unkept(txn, attempt_id)

    def _unsaved_ignored(self, row: dict) -> list[str]:
        wt_root = Path(row["path"])
        main_root = Path(row["repo_path"])
        report = cache_report(self._board.store.conn, row["attempt_id"])
        provided = tuple(
            entry["path"].strip("/")
            for entry in (report or {}).get("provided", [])
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"].strip("/")
        )
        unsaved: list[str] = []
        for rel in ignored_files(wt_root):
            if _is_rebuildable_ignored(rel) or _is_under_provided_cache(rel, provided):
                continue
            if rel.endswith("/"):
                unsaved.extend(_expand_ignored_dir(wt_root, main_root, rel, provided))
            elif not _files_identical_to_main(wt_root, main_root, rel):
                unsaved.append(rel)
        return sorted(set(unsaved))  # git lists a file and its new untracked folder separately

    def _check_unsaved_ignored(self, row: dict) -> None:
        try:
            ignored = self._unsaved_ignored(row)
        except GitError as error:
            raise WorktreeNotRemovable(f"cannot read the working copy: {str(error)[:160]}") from error
        if ignored:
            raise WorktreeIgnoredFiles(_ignored_files_message(ignored))

    def remove(self, attempt_id: str, force: bool = False, *,
               eligible: Callable[[dict, dict], bool] | None = None,
               discard_ignored: bool = False) -> dict:
        """Remove the worktree if the attempt is finished and its saved changes are still exactly what is on disk."""
        conn = self._board.store.conn
        row = store.get(conn, attempt_id)
        if row is None:
            raise NotFound(f"attempt {attempt_id} has no worktree")
        if row["state"] == "removed":
            return row
        view = intents.attempt_view(conn, attempt_id)
        if view["state"] not in TERMINAL_ATTEMPT_STATES:
            raise WorktreeNotRemovable("the attempt is still running")
        if row["state"] == "created":
            row = self.capture(attempt_id)
            if not force and _has_left_out_note(row):
                raise WorktreeNotRemovable(row["note"])
        missing = store.is_missing(row)
        if row["state"] == "needs_attention" and not missing:
            raise WorktreeNotRemovable(row["note"] or "the working copy needs your attention first")
        if missing and row["state"] != "captured" and not Path(row["repo_path"]).is_dir():
            raise WorktreeNotRemovable("the repository is missing too, so the working copy may only be out of reach")
        if not force and row["state"] == "captured" and _has_left_out_note(row):
            raise WorktreeNotRemovable(row["note"])
        try:
            current = snapshot_tree(row["path"]) if Path(row["path"]).is_dir() else None
        except GitError as error:
            raise WorktreeNotRemovable(f"cannot read the working copy: {str(error)[:160]}") from error
        if current is not None and current != row["tree_sha"]:
            self.capture(attempt_id)  # keep the new work; the user looks at it before it goes
            raise WorktreeChanged(
                "The working copy changed after its changes were saved. They were saved again; "
                "review the new diff, then remove it once more."
            )
        if current is not None and not discard_ignored:
            self._check_unsaved_ignored(row)

        def still_eligible():
            latest = store.get(conn, attempt_id)
            if latest != row:
                return False
            fresh = intents.attempt_view(conn, attempt_id)
            return (fresh["state"] in TERMINAL_ATTEMPT_STATES
                    and (force or not any(check["status"] == "pending" for check in fresh["checks"]))
                    and (eligible is None or eligible(latest, fresh)))

        host = self._host_for_row(row, view)
        with self._board.store.host_action("worktree", attempt_id, still_eligible) as started:
            if not started:
                raise WorktreeNotRemovable("the working copy is still needed or is already being removed")
            if current is not None:
                if not discard_ignored and Path(row["path"]).is_dir():
                    self._check_unsaved_ignored(row)
                host.remove(row["path"])
            elif isinstance(host, GitWorktreeHost):
                try:
                    worktree_prune(row["repo_path"])
                except GitError:
                    pass
            if not missing or self._nothing_unsaved_on_branch(row):
                self._delete_own_branch(row)
            with self._board.store.transaction() as txn:
                return store.mark_removed(txn, attempt_id)

    @staticmethod
    def _nothing_unsaved_on_branch(row: dict) -> bool:
        """For a copy whose folder is gone: its branch can be the only trace of work the board never saved."""
        if row["state"] == "captured":
            return True
        try:
            return branch_commit(row["repo_path"], row["branch"] or "") == row["base_commit"]
        except GitError:
            return False

    def _delete_own_branch(self, row: dict) -> None:
        """The host's own delete is a safe `git branch -d`, which keeps a branch whose commits are not merged into
        anything (the working-tree snapshot commit is exactly that). The changes are saved by now, so finish the job,
        but only for a branch the board's own worktree name identifies, never an arbitrary one."""
        branch = row.get("branch") or ""
        if not branch.startswith("refs/heads/"):
            return
        short = branch[len("refs/heads/"):]
        if short.rsplit("/", 1)[-1] != row["name"]:
            return
        try:
            delete_branch(row["repo_path"], short)
        except GitError:
            pass  # already gone, or the repository moved: nothing left to do

    # ---- the periodic pass --------------------------------------------------------------------

    def sweep(self, hold: Callable[[dict], str | None] | None = None, *,
              stopping: Callable[[], bool] = lambda: False, attempt_id: str | None = None,
              on_hold: Callable[[dict, str | None], None] = lambda view, reason: None) -> list[dict]:
        """Save changes of finished attempts and remove worktrees that are safe to remove. Returns what it removed.

        `hold(attempt_view)` lets the caller hold removal back by naming a reason (changes are still saved); it is how
        the dispatcher waits for the host to show the worker quiet before its terminal is closed.
        `on_hold(attempt_view, reason)` hears why each finished attempt's copy stayed, or None once it is removed."""
        conn = self._board.store.conn
        removed: list[dict] = []
        # No pass removes a copy in these states; they are visited only to report why it stays.
        untouchable = {"needs_attention": "working copy needs attention", "kept": "working copy kept for the user"}
        states = ("created", "captured", *untouchable)
        rows = store.list_by_state(conn, states) if attempt_id is None else [store.get(conn, attempt_id)]
        for row in rows:
            if row is None or row["state"] not in states:
                continue
            if stopping():
                break
            attempt_id = row["attempt_id"]
            view = intents.attempt_view(conn, attempt_id)
            if view["state"] not in TERMINAL_ATTEMPT_STATES:
                continue
            if row["state"] in untouchable:
                on_hold(view, "working copy is missing" if store.is_missing(row) else untouchable[row["state"]])
                continue
            try:
                if row["state"] == "created":
                    row = self.capture(attempt_id)
                    if row["state"] != "captured":
                        on_hold(view, "working copy needs attention")
                        continue
                # An empty captured diff remains eligible for retry after a failed removal.
                # remove() still verifies the current tree against that saved snapshot.
                untouched = (view["state"] != "succeeded" and row["diff_artifact_id"] is None
                             and not _failed_without_agent_report(view))
                if stopping():
                    break
                reason = self._sweep_hold(row, view, untouched) or (hold(view) if hold is not None else None)
                if reason is None:
                    removed.append(self.remove(
                        attempt_id, eligible=lambda latest, fresh: (
                            not stopping() and self._sweep_hold(latest, fresh, untouched) is None
                        )
                    ))
                on_hold(view, reason)
            except WorktreeIgnoredFiles:
                if not stopping():
                    on_hold(view, "ignored files not saved")
            except (WorktreeChanged, WorktreeNotRemovable, TransportError, GitError, BoardError) as error:
                # Try again on the next pass. Only the code is reported: the message can name a path on this machine.
                if not stopping():
                    on_hold(view, f"removal failed ({getattr(error, 'code', 'git_error')})")
        return removed

    def is_empty_copy(self, view: dict) -> bool:
        """True when the attempt succeeded and its saved copy has no changes to keep."""
        return _is_empty_copy(store.get(self._board.store.conn, view["attempt_id"]), view)

    def _sweep_hold(self, row: dict, view: dict, untouched: bool) -> str | None:
        """Why the board's own records keep this working copy, or None when they let it go."""
        from . import views  # local: views imports the board

        if row["state"] != "captured":
            return "working copy needs attention"
        if _has_left_out_note(row):
            return "files too large to save"
        if self._board.keep_open_requested(view["attempt_id"]):
            return "user keep-open"
        if _is_empty_copy(row, view):
            return None
        conn = self._board.store.conn
        if view["result_accepted"] or views.derive_status(conn, view["task_id"], self._board)["status"] == "done":
            return None
        if view["state"] != "succeeded" and row["diff_artifact_id"] is None:
            return None if untouched else "unfinished card"
        return None if views.step_is_done(conn, view["task_id"], view["step_id"], self._board) else "unfinished step"
