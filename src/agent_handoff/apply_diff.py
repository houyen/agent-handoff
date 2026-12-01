"""Apply a verified diff artifact to a repository checkout without touching its index or history."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .errors import BoardError, InvalidInput

GIT_TIMEOUT_SECONDS = 30


class CheckoutNotClean(BoardError):
    """The checkout has uncommitted changes to tracked files."""

    code = "checkout_not_clean"


class DiffDoesNotApply(BoardError):
    """Git refused the diff during --check or apply."""

    code = "diff_does_not_apply"


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env["LC_ALL"] = "C"
    return env


def _run_git(checkout: Path, args: list[str], *, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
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
            files.append(os.fsdecode(tokens[index + 1]))
            index += 2
    return list(dict.fromkeys(files))


def apply_patch(checkout: Path | str, patch_bytes: bytes) -> list[str]:
    """Check that tracked files are clean, verify the patch applies, then apply it to the working tree only."""
    root = Path(checkout)
    status = _run_git(root, ["status", "--porcelain", "--untracked-files=no"])
    if status.returncode != 0:
        raise InvalidInput(_first_error_line(status, "git status failed"))
    if status.stdout.strip():
        raise CheckoutNotClean("checkout has uncommitted changes to tracked files")

    checked = _run_git(root, ["apply", "--check", "-"], data=patch_bytes)
    if checked.returncode != 0:
        raise DiffDoesNotApply(_first_error_line(checked, "diff does not apply"))

    stat = _run_git(root, ["apply", "--numstat", "-z", "-"], data=patch_bytes)
    if stat.returncode != 0:
        raise DiffDoesNotApply(_first_error_line(stat, "diff does not apply"))
    files = _parse_numstat_z(stat.stdout)

    applied = _run_git(root, ["apply", "-"], data=patch_bytes)
    if applied.returncode != 0:
        raise DiffDoesNotApply(_first_error_line(applied, "diff does not apply"))
    return files
