"""Shared test helpers: import path setup and throwaway git repos. Fake data only."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Tests must never register throwaway repos in a real Orca: the CLI skips workspace opening under this flag.
os.environ.setdefault("AGENT_HANDOFF_NO_WORKSPACE", "1")

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return completed.stdout.strip()


def make_git_repo(parent: Path, name: str, commit: bool = True) -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    if commit:
        (repo / "README.md").write_text("fixture\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "-q", "-m", "init")
    return repo


def add_worktree(repo: Path, path: Path, branch: str) -> Path:
    git(repo, "worktree", "add", "-q", "-b", branch, str(path))
    return path


class TempDirTestCase(unittest.TestCase):
    """Gives each test an isolated temp directory (`self.tmp`) and a board home (`self.home`)."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="agent-handoff-test-")
        self.addCleanup(holder.cleanup)
        # resolve() so assertions are not confused by /var -> /private/var on macOS
        self.tmp = Path(holder.name).resolve()
        self.home = self.tmp / "home"
