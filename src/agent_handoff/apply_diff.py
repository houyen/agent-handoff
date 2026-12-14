"""Apply a verified diff artifact to a repository checkout without touching its index or history."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Callable

from .errors import BoardError, InvalidInput

GIT_TIMEOUT_SECONDS = 30
CONFLICT_LIMIT = 20


class CheckoutNotClean(BoardError):
    """A patch path overlaps uncommitted changes in the checkout."""

    code = "checkout_not_clean"


class DiffDoesNotApply(BoardError):
    """Git refused the diff during --check or apply."""

    code = "diff_does_not_apply"


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env["LC_ALL"] = "C"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run_git(checkout: Path, args: list[str], *, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fileMode=true", "-c", "core.fsmonitor=false",
             "-c", "core.protectHFS=true", "-c", "core.protectNTFS=true", *args],
            cwd=checkout,
            env=_clean_env(),
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InvalidInput(f"cannot run git in checkout: {exc}") from exc


def _first_error_line(completed: subprocess.CompletedProcess[bytes], fallback: str) -> str:
    for stream in (completed.stderr, completed.stdout):
        for raw_line in stream.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line:
                return line
    return fallback


def _parse_numstat_z(output: bytes) -> list[str]:
    tokens = output.split(b"\x00")
    files: list[str] = []
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry:
            continue
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            continue
        path_bytes = parts[2]
        if path_bytes:
            files.append(os.fsdecode(path_bytes))
        elif index + 1 < len(tokens):
            files.extend(os.fsdecode(path) for path in tokens[index:index + 2])
            index += 2
    return list(dict.fromkeys(files))


def _checkout_root(checkout: Path | str) -> Path:
    root = Path(checkout).resolve()
    found = _run_git(root, ["rev-parse", "--show-toplevel"])
    if found.returncode or Path(os.fsdecode(found.stdout.removesuffix(b"\n"))).resolve() != root:
        raise InvalidInput("the checkout must be the root of a Git working tree")
    return root


def _patch_files(root: Path, patch: bytes) -> list[str]:
    # Git's forward numstat names the destination of a rename or copy; reverse names the source.
    files: set[str] = set()
    for direction in ([], ["-R"]):
        result = _run_git(root, ["apply", *direction, "--numstat", "-z", "-"], data=patch)
        if result.returncode:
            raise DiffDoesNotApply(_first_error_line(result, "diff does not apply"))
        files.update(_parse_numstat_z(result.stdout))
    for name in files:
        if any(part in ("", ".", "..", ".git") for part in name.lower().split("/")):
            raise DiffDoesNotApply(f"unsafe patch path: {json.dumps(name)}")
    return sorted(files)


def _parents(name: str):
    while "/" in name:
        name = name.rsplit("/", 1)[0]
        yield name


def _conflicts(root: Path, files: list[str]) -> list[str]:
    status = _run_git(root, ["status", "--porcelain=v1", "-z", "--no-renames",
                             "--untracked-files=no", "--ignore-submodules=none"])
    # No exclude rules: ignored files need protection too.
    untracked = _run_git(root, ["ls-files", "--others", "-z"])
    config = _run_git(root, ["config", "--bool", "core.ignoreCase"])
    for result in (status, untracked, config):
        if result.returncode and (result is not config or result.returncode != 1):
            raise InvalidInput(_first_error_line(result, "cannot inspect checkout changes"))
    names = {os.fsdecode(entry[3:]) for entry in status.stdout.split(b"\0") if entry}
    names.update(os.fsdecode(entry).rstrip("/") for entry in untracked.stdout.split(b"\0") if entry)

    def key(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold() if config.stdout == b"true\n" else name

    touched = {key(name) for name in files}
    ancestors = {parent for name in touched for parent in _parents(name)}
    def overlaps(name: str) -> bool:
        normalized = key(name)
        return (normalized in touched or normalized in ancestors
                or any(parent in touched for parent in _parents(normalized)))

    conflicts = {name for name in names if overlaps(name)}
    entries = _run_git(root, ["ls-files", "-v", "--stage", "-z"])
    if entries.returncode:
        raise InvalidInput(_first_error_line(entries, "cannot inspect checkout index"))
    for entry in entries.stdout.split(b"\0"):
        if not entry or not (entry[:1].islower() or entry.startswith(b"S ")):
            continue
        header, _, path = entry.partition(b"\t")
        tag, mode, oid, _ = header.split()
        name = os.fsdecode(path)
        if name not in conflicts and overlaps(name) and _hidden_edit(root, name, tag, mode, oid):
            conflicts.add(name)
    return sorted(conflicts)


def _hidden_edit(root: Path, name: str, tag: bytes, mode: bytes, oid: bytes) -> bool:
    """Compare files that status omits because of assume-unchanged or skip-worktree bits."""
    state = _path_stats(root, [*reversed(list(_parents(name))), name])[name]
    if state is None:
        return tag.upper() != b"S"
    path = root / name
    if stat.S_ISLNK(state.st_mode):
        actual_mode = b"120000"
        result = _run_git(root, ["hash-object", "--stdin"], data=os.fsencode(os.readlink(path)))
    elif stat.S_ISREG(state.st_mode):
        actual_mode = b"100755" if state.st_mode & stat.S_IXUSR else b"100644"
        result = _run_git(root, ["hash-object", f"--path={name}", "--", name])
    elif mode == b"160000" and stat.S_ISDIR(state.st_mode):
        if not (path / ".git").exists():
            return False
        head = _run_git(path, ["rev-parse", "HEAD"])
        status = _run_git(path, ["status", "--porcelain", "--ignore-submodules=none"])
        return bool(head.returncode or status.returncode or head.stdout.strip() != oid or status.stdout)
    else:
        return True
    if result.returncode:
        raise InvalidInput(_first_error_line(result, "cannot inspect checkout file"))
    return actual_mode != mode or result.stdout.strip() != oid


def _conflict_message(paths: list[str]) -> str:
    shown = ", ".join(json.dumps(path, ensure_ascii=False) for path in paths[:CONFLICT_LIMIT])
    suffix = f" and {len(paths) - CONFLICT_LIMIT} more" if len(paths) > CONFLICT_LIMIT else ""
    return f"{len(paths)} checkout path(s) have overlapping uncommitted changes: {shown}{suffix}"


def _check(root: Path, patch: bytes) -> None:
    checked = _run_git(root, ["apply", "--check", "-"], data=patch)
    if checked.returncode:
        raise DiffDoesNotApply(_first_error_line(checked, "diff does not apply"))


def check_patch(checkout: Path | str, patch_bytes: bytes) -> dict:
    """Return a read-only preview of the paths and the reason an apply would fail."""
    root = _checkout_root(checkout)
    files: list[str] = []
    paths: list[str] = []
    message = None
    try:
        files = _patch_files(root, patch_bytes)
        paths = _conflicts(root, files)
        if paths:
            raise CheckoutNotClean(_conflict_message(paths))
        _check(root, patch_bytes)
    except (CheckoutNotClean, DiffDoesNotApply) as error:
        message = error.message
    return {"would_apply": message is None, "files": files,
            "conflicts": {"count": len(paths), "paths": paths[:CONFLICT_LIMIT]}, "message": message}


def _path_stats(root: Path, names: list[str]) -> dict[str, os.stat_result | None]:
    """Walk parents before children and never look through a symlink or file."""
    states = {}
    for name in names:
        parent = name.rpartition("/")[0]
        state = states.get(parent)
        if parent and (state is None or not stat.S_ISDIR(state.st_mode)):
            states[name] = None
            continue
        try:
            states[name] = (root / name).lstat()
        except FileNotFoundError:
            states[name] = None
    return states


def _signature(state: os.stat_result | None):
    if state is None or stat.S_ISDIR(state.st_mode):
        return None if state is None else (state.st_dev, state.st_ino, state.st_mode)
    return state.st_dev, state.st_ino, state.st_mode, state.st_size, state.st_mtime_ns, state.st_ctime_ns


def _restore(
    root: Path, backup: Path, names: list[str], before: dict[str, os.stat_result | None], root_stat: os.stat_result,
) -> None:
    after = _path_stats(root, names)
    changed = {name for name in names if _signature(before[name]) != _signature(after[name])}
    for name in reversed(names):
        if name not in changed or after[name] is None:
            continue
        target = root / name
        if stat.S_ISDIR(after[name].st_mode):
            if before[name] is None or not stat.S_ISDIR(before[name].st_mode):
                target.rmdir()
        else:
            target.unlink()
    for name in names:
        state = before[name]
        if state is None or name not in changed:
            continue
        target = root / name
        if stat.S_ISDIR(state.st_mode):
            target.mkdir(mode=stat.S_IMODE(state.st_mode), exist_ok=True)
        else:
            shutil.copy2(backup / name, target, follow_symlinks=False)
    # Restore directory times after restoring their entries.
    for name, state in [("", root_stat), *before.items()]:
        if state is not None and stat.S_ISDIR(state.st_mode):
            target = root / name
            current = target.stat()
            times = (state.st_atime_ns, state.st_mtime_ns)
            if (current.st_atime_ns, current.st_mtime_ns) != times:
                os.utime(target, ns=times)


def apply_patch(
    checkout: Path | str, patch_bytes: bytes, *, on_applied: Callable[[list[str]], None] | None = None,
) -> list[str]:
    """Apply only after overlap and Git checks, with backups for a late write failure."""
    root = _checkout_root(checkout)
    files = _patch_files(root, patch_bytes)
    paths = _conflicts(root, files)
    if paths:
        raise CheckoutNotClean(_conflict_message(paths))
    names = sorted(set(files) | {parent for name in files for parent in _parents(name)},
                   key=lambda name: (name.count("/"), name))
    temp_parent = Path(tempfile.gettempdir()).resolve()
    if temp_parent.is_relative_to(root):
        temp_parent = root.parent
    try:
        with tempfile.TemporaryDirectory(dir=temp_parent) as folder:
            backup = Path(folder)
            root_stat = root.stat()
            before = _path_stats(root, names)
            for name in files:
                state = before[name]
                if state is not None and not stat.S_ISDIR(state.st_mode):
                    if not (stat.S_ISREG(state.st_mode) or stat.S_ISLNK(state.st_mode)):
                        raise DiffDoesNotApply(f"unsupported checkout file type: {json.dumps(name)}")
                    target = backup / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root / name, target, follow_symlinks=False)
            # Recheck after copying, then keep the check-to-apply interval to a stat pass.
            paths = _conflicts(root, files)
            if paths:
                raise CheckoutNotClean(_conflict_message(paths))
            _check(root, patch_bytes)
            current = _path_stats(root, names)
            changed = [name for name in names if _signature(current[name]) != _signature(before[name])]
            if changed:
                raise CheckoutNotClean(_conflict_message(changed))
            try:
                applied = _run_git(root, ["apply", "-"], data=patch_bytes)
                if applied.returncode:
                    raise DiffDoesNotApply(_first_error_line(applied, "diff does not apply"))
                if on_applied is not None:
                    on_applied(files)
            except BaseException:
                try:
                    _restore(root, backup, names, before, root_stat)
                except OSError as error:
                    raise DiffDoesNotApply(f"could not restore the checkout after apply failed: {error}") from error
                raise
    except OSError as error:
        raise DiffDoesNotApply(f"cannot prepare or apply the diff: {error}") from error
    return files
