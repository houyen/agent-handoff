"""Capture a checkout in Git objects without staging changes in its index."""

import os
import subprocess
import tempfile
from pathlib import Path

from .copy_guard import secret_reason


class GitError(Exception):
    """Git could not read or capture the requested checkout."""


class PatchTooLarge(GitError):
    """The generated patch exceeds the caller's byte limit."""


class DiffApplyError(GitError):
    """Git refused to apply a diff inside a checkout."""


def _git(worktree, *args, index=None, data=None, output=subprocess.PIPE):
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env["LC_ALL"] = "C"
    if index is not None:
        env["GIT_INDEX_FILE"] = os.fspath(index)
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.splitIndex=false",
             "-c", "core.fileMode=true", *args],
            cwd=worktree, env=env, input=data, stdout=output, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise GitError(f"Cannot run Git in {worktree}: {exc}") from exc
    if result.returncode:
        raise GitError(result.stderr.decode(errors="replace").strip() or "Git command failed")
    return result.stdout


def _resolve(worktree, rev, kind):
    return _git(worktree, "rev-parse", "--verify", "--end-of-options",
                f"{rev}^{{{kind}}}").strip().decode("ascii")


def head_commit(worktree) -> str:
    return _resolve(worktree, "HEAD", "commit")


def _temp_index_parent(worktree) -> tuple[Path, Path]:
    root = Path(os.fsdecode(_git(worktree, "rev-parse", "--show-toplevel")[:-1])).resolve()
    temp_parent = Path(tempfile.gettempdir()).resolve()
    if temp_parent.is_relative_to(root):
        temp_parent = root.parent
    return root, temp_parent


def snapshot_tree(worktree, left_out: list | None = None) -> str:
    """Capture the whole working state as a git tree.

    Pass a list as `left_out` to leave untracked files that look like secrets out of the tree; their paths are
    appended to it. Leave it None to capture everything, as the agent's own worktree must be."""
    root, temp_parent = _temp_index_parent(worktree)

    # Preserve tracked names (including force-added ignored files), but discard
    # cached stat data and assume-unchanged bits so add reads the working files.
    entries = _git(root, "ls-files", "--stage", "-z")
    try:
        with tempfile.TemporaryDirectory(dir=temp_parent) as folder:
            index = Path(folder) / "index"
            _git(root, "update-index", "-z", "--index-info", index=index, data=entries)
            skipped = []
            if left_out is not None:
                untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
                skipped = [p for p in (os.fsdecode(u) for u in untracked if u) if secret_reason(root, p)]
            _git(root, "add", "--all", "--", ".", index=index)
            if skipped:
                _git(root, "update-index", "--force-remove", "-z", "--stdin", index=index,
                     data=b"".join(os.fsencode(p) + b"\0" for p in skipped))
                left_out.extend(sorted(skipped))
            return _git(root, "write-tree", index=index).strip().decode("ascii")
    except OSError as exc:
        raise GitError(f"Cannot create snapshot for {root}: {exc}") from exc


def diff_between(worktree, base_commit, tree, max_bytes=5_000_000) -> bytes:
    base = _resolve(worktree, base_commit, "commit")
    target = _resolve(worktree, tree, "tree")
    with tempfile.TemporaryFile() as patch:
        _git(worktree, "diff-tree", "-p", "--binary", "--no-color", "-r",
             "--no-commit-id", "--no-ext-diff", "--no-textconv", "--no-renames",
             "--src-prefix=a/", "--dst-prefix=b/", base, target, "--", output=patch)
        size = patch.tell()
        if size > max_bytes:
            raise PatchTooLarge(f"Patch is {size} bytes, exceeding limit of {max_bytes}")
        patch.seek(0)
        return patch.read()


def oversize_paths(worktree, base_commit, tree, max_file_bytes: int) -> list[tuple[str, int]]:
    """Return sorted `(path, size)` for blobs new or changed in `tree` vs `base_commit` larger than `max_file_bytes`."""
    base = _resolve(worktree, base_commit, "commit")
    target = _resolve(worktree, tree, "tree")
    raw = _git(worktree, "diff-tree", "-r", "--raw", "-z", "--no-commit-id", "--no-renames", base, target)
    changed: set[str] = set()
    tokens = raw.split(b"\0")
    idx = 0
    while idx < len(tokens):
        meta = tokens[idx]
        idx += 1
        if not meta or idx >= len(tokens):
            continue
        status = meta.rsplit(b" ", 1)[-1].decode("ascii", errors="replace")
        path = os.fsdecode(tokens[idx])
        idx += 1
        if status.startswith(("R", "C")) and idx < len(tokens):
            path = os.fsdecode(tokens[idx])
            idx += 1
        if not status.startswith("D"):
            changed.add(path)
    if not changed:
        return []
    ls = _git(worktree, "ls-tree", "-r", "-l", "-z", target)
    oversize: list[tuple[str, int]] = []
    for entry in ls.split(b"\0"):
        if not entry:
            continue
        header, _, raw_path = entry.partition(b"\t")
        parts = header.split()
        if len(parts) < 4 or parts[1] != b"blob":
            continue
        path = os.fsdecode(raw_path)
        if path not in changed:
            continue
        size = int(parts[3])
        if size > max_file_bytes:
            oversize.append((path, size))
    return sorted(oversize)


def tree_without(worktree, base_commit, tree, paths) -> str:
    """Return a tree equal to `tree`, with each path in `paths` reverted to `base_commit` (or absent)."""
    base = _resolve(worktree, base_commit, "commit")
    target = _resolve(worktree, tree, "tree")
    drop = set(paths)
    if not drop:
        return target
    root, temp_parent = _temp_index_parent(worktree)
    try:
        with tempfile.TemporaryDirectory(dir=temp_parent) as folder:
            index = Path(folder) / "index"
            _git(root, "read-tree", target, index=index)
            _git(
                root, "update-index", "--force-remove", "-z", "--stdin",
                index=index, data=b"".join(os.fsencode(p) + b"\0" for p in sorted(drop)),
            )
            base_entries = b"".join(
                entry + b"\0"
                for entry in _git(root, "ls-tree", "-r", "-z", base).split(b"\0")
                if entry and os.fsdecode(entry.partition(b"\t")[2]) in drop
            )
            if base_entries:
                _git(root, "update-index", "-z", "--index-info", index=index, data=base_entries)
            return _git(root, "write-tree", index=index).strip().decode("ascii")
    except OSError as exc:
        raise GitError(f"Cannot build reduced tree for {root}: {exc}") from exc


def commit_tree(worktree, tree, parent, message) -> str:
    """Create a commit object holding `tree` on top of `parent` and return its sha. No ref, index or file moves.

    The commit is unreferenced until something (here: a worktree's branch) points at it. A fixed identity and
    signing switched off make it independent of the user's git configuration."""
    _resolve(worktree, tree, "tree")
    _resolve(worktree, parent, "commit")
    out = _git(worktree, "-c", "user.name=agent-handoff", "-c", "user.email=agent-handoff@localhost",
               "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", parent, "-m", message)
    return out.strip().decode("ascii")


def apply_diffs_and_commit(worktree, patches: list[bytes], message: str) -> str:
    """Apply `patches` in order inside `worktree` and commit the result as the worktree's base snapshot.

    Uses `git apply --index` so later diffs see earlier ones and no shell is invoked. Returns the new HEAD sha."""
    for index, patch in enumerate(patches, start=1):
        try:
            _git(worktree, "apply", "--index", "-", data=patch)
        except GitError as exc:
            raise DiffApplyError(f"diff {index} does not apply: {exc}") from exc
    _git(
        worktree,
        "-c", "user.name=agent-handoff",
        "-c", "user.email=agent-handoff@localhost",
        "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "-m", message,
    )
    return head_commit(worktree)


def delete_branch(repo, branch) -> None:
    """Force-delete a local branch. The caller must have saved what is on it: unmerged commits are lost."""
    _git(repo, "branch", "-D", "--", branch)
