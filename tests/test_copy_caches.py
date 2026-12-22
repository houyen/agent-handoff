"""Tests for F5: declared caches are cloned from the main checkout into each attempt's copy."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from orchestration_fake import FakeOrchestration
from support import git
import test_dispatch_recovery as base

from agent_handoff import copy_rules
from agent_handoff import worktree_manager
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.prompts import ContextPrompt
from agent_handoff.worktree_manager import WorktreeManager, cache_report

SKIP_LINE = "Cache {path} is not in this copy; tests that need it will skip or fail for that reason."


def _write_rules(home: Path, payload: object) -> None:
    home.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2) + "\n"
    (home / copy_rules.FILE_NAME).write_text(text, encoding="utf-8")


class CacheBase(base.DispatchBase):
    def setUp(self) -> None:
        super().setUp()
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        self.manager = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1")
        self.repo_id = self.board.register_repo(self.repo)["repo_id"]
        (self.repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore", "src/a.py")
        git(self.repo, "commit", "-qm", "ignore caches")
        cache = self.repo / ".cache" / "x"
        cache.mkdir(parents=True)
        (cache / "f").write_text("main\n", encoding="utf-8")
        (cache / "nested").mkdir()
        (cache / "nested" / "g").write_text("deep\n", encoding="utf-8")

    def set_caches(self, paths: list[str]) -> None:
        _write_rules(self.home, {
            "version": 1,
            "repos": {self.repo_id: {"name": "book", "caches": [{"path": p} for p in paths]}},
        })

    def new_attempt(self) -> str:
        intent = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]

    def prepare(self, base_mode: str = "head") -> tuple[str, Path]:
        attempt_id = self.new_attempt()
        row = self.manager.prepare(attempt_id, str(self.repo), base_mode)
        return attempt_id, Path(row["path"])

    def prompt(self, attempt_id: str) -> str:
        return ContextPrompt(self.board)(self.board.get_attempt(attempt_id))


class CacheCloneAcceptanceTest(CacheBase):
    def test_copy_has_the_cached_file_as_a_real_directory(self) -> None:
        self.set_caches([".cache/x"])
        _attempt_id, wt = self.prepare()
        self.assertEqual((wt / ".cache" / "x" / "f").read_text(encoding="utf-8"), "main\n")
        self.assertEqual((wt / ".cache" / "x" / "nested" / "g").read_text(encoding="utf-8"), "deep\n")
        self.assertFalse((wt / ".cache" / "x").is_symlink())
        self.assertFalse((wt / ".cache").is_symlink())

    def test_writing_in_the_copy_leaves_the_main_checkout_unchanged(self) -> None:
        self.set_caches([".cache/x"])
        _attempt_id, wt = self.prepare()
        (wt / ".cache" / "x" / "f").write_text("changed in copy\n", encoding="utf-8")
        (wt / ".cache" / "x" / "new").write_text("only in copy\n", encoding="utf-8")
        (wt / ".cache" / "x" / "nested" / "g").unlink()
        self.assertEqual((self.repo / ".cache" / "x" / "f").read_text(encoding="utf-8"), "main\n")
        self.assertFalse((self.repo / ".cache" / "x" / "new").exists())
        self.assertTrue((self.repo / ".cache" / "x" / "nested" / "g").is_file())

    def test_a_missing_cache_gives_the_prompt_line_and_does_not_fail_the_copy(self) -> None:
        self.set_caches([".cache/x", ".cache/missing"])
        attempt_id, wt = self.prepare()
        self.assertTrue((wt / "src" / "a.py").is_file())
        self.assertTrue((wt / ".cache" / "x" / "f").is_file())
        self.assertFalse((wt / ".cache" / "missing").exists())
        prompt = self.prompt(attempt_id)
        self.assertIn(SKIP_LINE.format(path=".cache/missing"), prompt)
        self.assertNotIn(SKIP_LINE.format(path=".cache/x"), prompt)
        provided = [line for line in prompt.splitlines() if line.startswith("Caches provided in this copy")]
        self.assertEqual(len(provided), 1)
        self.assertIn(".cache/x", provided[0])
        self.assertNotIn(".cache/missing", provided[0])

    def test_a_tracked_cache_path_is_refused_by_check_and_not_cloned(self) -> None:
        tracked = self.repo / ".cache" / "tracked"
        tracked.mkdir(parents=True)
        (tracked / "seed.txt").write_text("tracked\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".cache/tracked/seed.txt")
        git(self.repo, "commit", "-qm", "track a cache file")
        self.set_caches([".cache/tracked"])

        result = copy_rules.validate_copy_rules(self.home)
        self.assertFalse(result["ok"])
        self.assertEqual([p["code"] for p in result["problems"]], ["cache_not_ignored"])

        (tracked / "local-only.txt").write_text("not committed\n", encoding="utf-8")
        attempt_id, wt = self.prepare()
        self.assertTrue((wt / ".cache" / "tracked" / "seed.txt").is_file())  # from the commit, not a clone
        self.assertFalse((wt / ".cache" / "tracked" / "local-only.txt").exists())
        self.assertIn(SKIP_LINE.format(path=".cache/tracked"), self.prompt(attempt_id))

    def test_captured_diffs_never_include_cache_files(self) -> None:
        self.set_caches([".cache/x"])
        attempt_id, wt = self.prepare()
        (wt / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        (wt / ".cache" / "x" / "f").write_text("changed in copy\n", encoding="utf-8")
        (wt / ".cache" / "x" / "new").write_text("only in copy\n", encoding="utf-8")
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        row = self.manager.capture(attempt_id)
        self.assertIsNotNone(row["diff_artifact_id"])
        patch_bytes = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"src/a.py", patch_bytes)
        self.assertNotIn(b".cache", patch_bytes)

    def test_a_copy_that_changed_only_cache_files_has_no_diff(self) -> None:
        self.set_caches([".cache/x"])
        attempt_id, wt = self.prepare()
        (wt / ".cache" / "x" / "f").write_text("changed in copy\n", encoding="utf-8")
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})
        row = self.manager.capture(attempt_id)
        self.assertEqual(row["state"], "captured")
        self.assertIsNone(row["diff_artifact_id"])

    def test_no_rules_file_means_behaviour_as_today(self) -> None:
        attempt_id, wt = self.prepare()
        self.assertFalse((wt / ".cache").exists())
        self.assertIsNone(cache_report(self.board.store.conn, attempt_id))
        prompt = self.prompt(attempt_id)
        self.assertNotIn("Cache", prompt)


class CacheCloneDetailTest(CacheBase):
    def test_clone_time_is_recorded_per_cache(self) -> None:
        self.set_caches([".cache/x", ".cache/missing"])
        attempt_id, _wt = self.prepare()
        report = cache_report(self.board.store.conn, attempt_id)
        self.assertEqual([item["path"] for item in report["provided"]], [".cache/x"])
        seconds = report["provided"][0]["seconds"]
        self.assertIsInstance(seconds, float)
        self.assertGreaterEqual(seconds, 0.0)
        self.assertEqual([item["path"] for item in report["skipped"]], [".cache/missing"])
        self.assertTrue(report["skipped"][0]["reason"])

    def test_working_tree_copies_also_get_the_caches(self) -> None:
        self.set_caches([".cache/x"])
        _attempt_id, wt = self.prepare("working_tree")
        self.assertEqual((wt / ".cache" / "x" / "f").read_text(encoding="utf-8"), "main\n")

    def test_a_cache_that_is_not_ignored_by_git_is_skipped(self) -> None:
        loose = self.repo / "data" / "cache"
        loose.mkdir(parents=True)
        (loose / "f").write_text("loose\n", encoding="utf-8")
        self.set_caches(["data/cache"])
        attempt_id, wt = self.prepare()
        self.assertFalse((wt / "data").exists())
        self.assertIn(SKIP_LINE.format(path="data/cache"), self.prompt(attempt_id))

    def test_a_failed_clone_is_skipped_and_leaves_nothing_behind(self) -> None:
        self.set_caches([".cache/x"])

        def failing(source: Path, dest: Path, platform: str | None = None) -> list[str]:
            dest.mkdir(parents=True)
            (dest / "partial").write_text("half\n", encoding="utf-8")
            return [sys.executable, "-c", "import sys; sys.exit(3)"]

        with patch.object(worktree_manager, "_clone_argv", failing):
            attempt_id, wt = self.prepare()
        self.assertTrue((wt / "src" / "a.py").is_file())
        self.assertFalse((wt / ".cache" / "x").exists())
        self.assertIn(SKIP_LINE.format(path=".cache/x"), self.prompt(attempt_id))
        report = cache_report(self.board.store.conn, attempt_id)
        self.assertEqual(report["provided"], [])

    def test_a_clone_that_times_out_is_skipped(self) -> None:
        self.set_caches([".cache/x"])
        slow = [sys.executable, "-c", "import time; time.sleep(5)"]
        with patch.object(worktree_manager, "_clone_argv", lambda s, d, platform=None: slow), \
                patch.object(worktree_manager, "CACHE_CLONE_TIMEOUT_S", 0.2):
            attempt_id, wt = self.prepare()
        self.assertFalse((wt / ".cache" / "x").exists())
        self.assertIn(SKIP_LINE.format(path=".cache/x"), self.prompt(attempt_id))

    def test_a_symlinked_cache_in_the_main_checkout_is_not_cloned(self) -> None:
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "f").write_text("outside\n", encoding="utf-8")
        os.symlink(elsewhere, self.repo / ".cache" / "linked")
        self.set_caches([".cache/linked"])
        attempt_id, wt = self.prepare()
        self.assertFalse(os.path.lexists(wt / ".cache" / "linked"))
        self.assertIn(SKIP_LINE.format(path=".cache/linked"), self.prompt(attempt_id))

    def test_malformed_rules_do_not_fail_the_copy(self) -> None:
        _write_rules(self.home, "{not json")
        attempt_id, wt = self.prepare()
        self.assertTrue((wt / "src" / "a.py").is_file())
        self.assertIsNone(cache_report(self.board.store.conn, attempt_id))

    def test_clone_command_is_copy_on_write_and_never_a_link(self) -> None:
        src, dest = Path("/m/.cache/x"), Path("/c/.cache/x")
        self.assertEqual(worktree_manager._clone_argv(src, dest, "darwin"),
                         ["cp", "-c", "-R", "/m/.cache/x", "/c/.cache/x"])
        self.assertEqual(worktree_manager._clone_argv(src, dest, "linux"),
                         ["cp", "-R", "--reflink=auto", "/m/.cache/x", "/c/.cache/x"])
        self.assertIsNone(worktree_manager._clone_argv(src, dest, "win32"))

    def test_a_clone_that_dies_midway_leaves_nothing_that_looks_complete(self) -> None:
        copy = self.tmp / "copy-a"
        copy.mkdir()
        git(copy, "init", "-q")
        (copy / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        half = "import os, sys; os.makedirs(sys.argv[1]); open(os.path.join(sys.argv[1], 'f'), 'w').close(); sys.exit(1)"
        with patch.object(worktree_manager, "_clone_argv", lambda source, dest, platform=None: [sys.executable, "-c", half, str(dest)]):
            result = worktree_manager._clone_cache(self.repo, copy, ".cache/x")
        self.assertIn("reason", result)
        self.assertFalse((copy / ".cache" / "x").exists())
        self.assertEqual([p.name for p in (copy / ".cache").iterdir()], [])
        # The retry clones the whole cache instead of trusting a half-made folder.
        result = worktree_manager._clone_cache(self.repo, copy, ".cache/x")
        self.assertIn("seconds", result)
        self.assertEqual((copy / ".cache" / "x" / "nested" / "g").read_text(encoding="utf-8"), "deep\n")

    def test_a_leftover_from_a_killed_clone_is_cleared_before_cloning(self) -> None:
        copy = self.tmp / "copy-b"
        (copy / ".cache" / ".x.cloning").mkdir(parents=True)
        (copy / ".cache" / ".x.cloning" / "f").write_text("half\n", encoding="utf-8")
        git(copy, "init", "-q")
        (copy / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        result = worktree_manager._clone_cache(self.repo, copy, ".cache/x")
        self.assertIn("seconds", result)
        self.assertEqual((copy / ".cache" / "x" / "f").read_text(encoding="utf-8"), "main\n")
        self.assertFalse((copy / ".cache" / ".x.cloning").exists())

    def test_preparing_again_does_not_clone_again(self) -> None:
        self.set_caches([".cache/x"])
        attempt_id, wt = self.prepare()
        (wt / ".cache" / "x" / "f").write_text("changed in copy\n", encoding="utf-8")
        self.manager.prepare(attempt_id, str(self.repo))
        self.assertEqual((wt / ".cache" / "x" / "f").read_text(encoding="utf-8"), "changed in copy\n")


if __name__ == "__main__":
    unittest.main()
