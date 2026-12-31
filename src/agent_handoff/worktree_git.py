"""Capture a checkout in Git objects without staging changes in its index."""

import os
import subprocess
import tempfile
from pathlib import Path

from .copy_guard import secret_reason
from .errors import InvalidInput


UNTRACKED_PATH_LIMIT = 50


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


def has_uncommitted_changes(worktree) -> bool:
    return bool(_git(worktree, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"))


def _resolve(worktree, rev, kind):
    return _git(worktree, "rev-parse", "--verify", "--end-of-options",
                f"{rev}^{{{kind}}}").strip().decode("ascii")


def head_commit(worktree) -> str:
    return _resolve(worktree, "HEAD", "commit")


def branch_commit(repo, ref: str) -> str:
    return _resolve(repo, ref, "commit")


def _temp_index_parent(worktree) -> tuple[Path, Path]:
    root = Path(os.fsdecode(_git(worktree, "rev-parse", "--show-toplevel")[:-1])).resolve()
    temp_parent = Path(tempfile.gettempdir()).resolve()
    if temp_parent.is_relative_to(root):
        temp_parent = root.parent
    return root, temp_parent


def snapshot_exclusions(worktree, paths: object) -> list[str]:
    """Validate literal, checkout-relative exclusions before passing any of them to Git."""
    if not isinstance(paths, list):
        raise InvalidInput("exclude must be a list of repository-relative paths")
    root = Path(worktree).resolve()
    cleaned = set()
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
            raise InvalidInput("each exclusion must be a non-empty repository-relative path")
        path = Path(raw)
        if path.is_absolute() or not path.parts or ".." in path.parts or ".git" in path.parts:
            raise InvalidInput(f"invalid repository-relative exclusion: {raw!r}")
        try:
            parent = (root / path.parent).resolve()
        except (OSError, RuntimeError):
            raise InvalidInput(f"cannot resolve exclusion path: {raw!r}") from None
        if not parent.is_relative_to(root):
            raise InvalidInput(f"exclusion is outside the repository: {raw!r}")
        cleaned.add(path.as_posix())
    return sorted(cleaned)


def untracked_summary(paths) -> dict:
    names = sorted(paths)
    return {"paths": names[:UNTRACKED_PATH_LIMIT], "count": len(names)}


def _path_names(raw: bytes) -> set[str]:
    return {os.fsdecode(name) for name in raw.split(b"\0") if name}


def _is_excluded(path: str, exclusions) -> bool:
    return any(path == name or path.startswith(name + "/") for name in exclusions)


def preview_untracked(worktree, exclusions) -> dict:
    root, _ = _temp_index_parent(worktree)
    paths = _path_names(_git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    names = {path.rstrip("/") for path in paths}
    return untracked_summary(
        name for name in names if not _is_excluded(name, exclusions) and not secret_reason(root, name)
    )


def ignored_files(worktree) -> list[str]:
    """Return sorted repo-relative POSIX paths of ignored, untracked files. Collapsed folders keep their trailing `/`."""
    raw = _git(worktree, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
    return sorted(_path_names(raw))


def snapshot_tree(worktree, left_out: list | None = None, *, untracked: list[str] | None = None,
                  exclude: list[str] | None = None, base_commit: str | None = None) -> str:
    """Capture the whole working state as a git tree.

    Pass a list as `left_out` to leave untracked files that look like secrets out of the tree; their paths are
    appended to it. Leave it None to capture everything, as the agent's own worktree must be.
    Excluded paths retain their base-commit contents. Report only untracked paths present in the resulting tree."""
    root, temp_parent = _temp_index_parent(worktree)

    # Preserve tracked names (including force-added ignored files), but discard
    # cached stat data and assume-unchanged bits so add reads the working files.
    entries = _git(root, "ls-files", "--stage", "-z")
    try:
        with tempfile.TemporaryDirectory(dir=temp_parent) as folder:
            index = Path(folder) / "index"
            _git(root, "update-index", "-z", "--index-info", index=index, data=entries)
            exclusions = snapshot_exclusions(root, exclude) if exclude else []
            pathspecs = [f":(exclude,literal){name}" for name in exclusions]
            _git(root, "add", "--all", "--", ".", *pathspecs, index=index)
            added = set()
            if left_out is not None or untracked is not None:
                tracked = _path_names(b"\0".join(
                    entry.partition(b"\t")[2] for entry in entries.split(b"\0") if entry
                ))
                added = _path_names(_git(root, "ls-files", "-z", index=index)) - tracked
            if left_out is not None:
                skipped = {path for path in added if secret_reason(root, path)}
                if skipped:
                    _git(root, "update-index", "--force-remove", "-z", "--stdin", index=index,
                         data=b"".join(os.fsencode(path) + b"\0" for path in sorted(skipped)))
                    left_out.extend(sorted(skipped))
                    added -= skipped
            tree = _git(root, "write-tree", index=index).strip().decode("ascii")
            if exclusions:
                if base_commit is None:
                    raise GitError("Excluding files requires a base commit")
                changed = _path_names(_git(root, "diff-tree", "-r", "--name-only", "-z", "--no-commit-id",
                                           "--no-renames", base_commit, tree))
                tree = tree_without(root, base_commit, tree, {p for p in changed if _is_excluded(p, exclusions)})
            if untracked is not None:
                if exclusions and added:
                    added &= _path_names(_git(root, "ls-tree", "-r", "--name-only", "-z", tree))
                untracked.extend(added)
            return tree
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


def changed_paths(worktree, base_commit, tree) -> list[str]:
    """Return sorted repo-relative POSIX paths added, modified, or deleted between `base_commit` and `tree`."""
    base = _resolve(worktree, base_commit, "commit")
    target = _resolve(worktree, tree, "tree")
    raw = _git(worktree, "diff-tree", "-r", "--name-only", "-z", "--no-commit-id", "--no-renames", base, target)
    return sorted(_path_names(raw))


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


def apply_diffs_and_commit(repo, base_commit: str, patches: list[bytes], message: str) -> str:
    """Build a snapshot by applying patches in order to a temporary index seeded from the base."""
    root, temp_parent = _temp_index_parent(repo)
    try:
        with tempfile.TemporaryDirectory(dir=temp_parent) as folder:
            index = Path(folder) / "index"
            _git(root, "read-tree", base_commit, index=index)
            for number, patch in enumerate(patches, start=1):
                try:
                    _git(root, "-c", "core.protectHFS=true", "-c", "core.protectNTFS=true",
                         "apply", "--cached", "-", index=index, data=patch)
                except GitError as error:
                    raise DiffApplyError(f"diff {number} does not apply: {error}") from error
            tree = _git(root, "write-tree", index=index).strip().decode("ascii")
    except OSError as error:
        raise GitError(f"Cannot create diff snapshot for {root}: {error}") from error
    return commit_tree(root, tree, base_commit, message)


def commit_exists(repo, commit: str) -> bool:
    try:
        return _resolve(repo, commit, "commit") == commit
    except GitError:
        return False


def diff_snapshot_parent(worktree, message: str) -> str:
    """Recover the input base from a completed snapshot after a lost host reply."""
    subject = _git(worktree, "log", "-1", "--format=%s").decode("utf-8").rstrip("\n")
    if subject != message:
        raise GitError("the worktree does not contain the attempt's diff snapshot")
    return _resolve(worktree, "HEAD^", "commit")


def delete_branch(repo, branch) -> None:
    """Force-delete a local branch. The caller must have saved what is on it: unmerged commits are lost."""
    _git(repo, "branch", "-D", "--", branch)


def worktree_list(repo) -> list[dict]:
    """Return registered worktrees for `repo` parsed from `git worktree list --porcelain`."""
    raw = _git(repo, "worktree", "list", "--porcelain")
    entries: list[dict] = []
    current: dict | None = None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line:
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {
                "path": line[len("worktree "):],
                "head": None,
                "branch": None,
                "detached": False,
                "prunable": False,
            }
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD "):].strip()
            elif line.startswith("branch "):
                current["branch"] = line[len("branch "):].strip()
            elif line == "detached":
                current["detached"] = True
            elif line == "prunable" or line.startswith("prunable "):
                current["prunable"] = True
    if current is not None:
        entries.append(current)
    return entries


def worktree_add(repo, path, base_commit: str) -> None:
    """Create a detached git worktree at `path` checked out at `base_commit`."""
    commit = _resolve(repo, base_commit, "commit")
    _git(repo, "worktree", "add", "--detach", os.fspath(path), commit)


def worktree_remove(repo, path) -> None:
    """Force-remove a registered git worktree and prune stale worktree metadata."""
    _git(repo, "worktree", "remove", "--force", os.fspath(path))
    _git(repo, "worktree", "prune")


def worktree_prune(repo) -> None:
    """Prune stale git worktree administrative files in `repo`."""
    _git(repo, "worktree", "prune")
