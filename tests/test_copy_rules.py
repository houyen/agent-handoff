"""Tests for F4: copy-rules.json loader, generated-file diff filtering, doctor, CLI, and backup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from orchestration_fake import FakeOrchestration
from support import SRC, TempDirTestCase, git, make_git_repo
import test_dispatch_recovery as base
from test_isolated_dispatch import IsolatedBase

from agent_handoff import attempt_worktrees as store
from agent_handoff import backup, cli, copy_rules, doctor
from agent_handoff.board import Board
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.worktree_git import changed_paths, head_commit, snapshot_tree
from agent_handoff.worktree_manager import WorktreeManager, WorktreeNotRemovable


def _run_cli(home: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(SRC))
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "agent_handoff", "--home", str(home), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _write_rules(home: Path, payload: object) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / copy_rules.FILE_NAME
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


class CopyRulesLoaderAndGlobTest(TempDirTestCase):
    def test_missing_file_returns_empty_rules(self) -> None:
        loaded = copy_rules.load_copy_rules(self.home)
        self.assertFalse(loaded.exists)
        self.assertEqual(loaded.version, 1)
        self.assertEqual(loaded.repos, {})
        self.assertIsNone(loaded.for_repo("any-repo"))

    def test_valid_file_loads_generated_and_caches(self) -> None:
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    "repo-1": {
                        "name": "sample-repo",
                        "generated": [
                            "docs/reports/quality/*-latest.json",
                            "dist/**/*.js",
                        ],
                        "caches": [
                            {"path": ".cache/book"},
                            {"path": ".cache/crawl/"},
                        ],
                    },
                    "repo-2": {},
                },
            },
        )
        loaded = copy_rules.load_copy_rules(self.home)
        self.assertTrue(loaded.exists)
        self.assertEqual(loaded.version, 1)
        r1 = loaded.for_repo("repo-1")
        self.assertIsNotNone(r1)
        self.assertEqual(r1.name, "sample-repo")
        self.assertEqual(r1.generated, ("docs/reports/quality/*-latest.json", "dist/**/*.js"))
        self.assertEqual([c.path for c in r1.caches], [".cache/book", ".cache/crawl"])
        r2 = loaded.for_repo("repo-2")
        self.assertIsNotNone(r2)
        self.assertEqual(r2.generated, ())
        self.assertEqual(r2.caches, ())

    def test_malformed_files_raise_copy_rules_error(self) -> None:
        bad_payloads: list[tuple[str, object]] = [
            ("invalid json", "{not valid json"),
            ("top-level list", []),
            ("missing version", {"repos": {}}),
            ("wrong version", {"version": 2, "repos": {}}),
            ("bool version", {"version": True, "repos": {}}),
            ("string version", {"version": "1", "repos": {}}),
            ("missing repos", {"version": 1}),
            ("repos not object", {"version": 1, "repos": []}),
            ("unknown top key", {"version": 1, "repos": {}, "extra": 1}),
            ("blank repo id", {"version": 1, "repos": {"  ": {}}}),
            ("repo entry not object", {"version": 1, "repos": {"r1": []}}),
            ("unknown repo key", {"version": 1, "repos": {"r1": {"foo": 1}}}),
            ("name not string", {"version": 1, "repos": {"r1": {"name": 123}}}),
            ("generated not list", {"version": 1, "repos": {"r1": {"generated": "*.json"}}}),
            ("generated blank", {"version": 1, "repos": {"r1": {"generated": [""]}}}),
            ("generated leading slash", {"version": 1, "repos": {"r1": {"generated": ["/abs/*.json"]}}}),
            ("generated parent ref", {"version": 1, "repos": {"r1": {"generated": ["../outside.json"]}}}),
            ("generated mid parent ref", {"version": 1, "repos": {"r1": {"generated": ["a/../b.json"]}}}),
            ("generated dot segment", {"version": 1, "repos": {"r1": {"generated": ["./a.json"]}}}),
            ("generated git dir", {"version": 1, "repos": {"r1": {"generated": [".git/config"]}}}),
            ("generated backslash", {"version": 1, "repos": {"r1": {"generated": ["a\\b.json"]}}}),
            ("generated trailing slash", {"version": 1, "repos": {"r1": {"generated": ["dist/"]}}}),
            ("generated double slash", {"version": 1, "repos": {"r1": {"generated": ["a//b.json"]}}}),
            ("caches not list", {"version": 1, "repos": {"r1": {"caches": ".cache"}}}),
            ("cache not object", {"version": 1, "repos": {"r1": {"caches": [".cache"]}}}),
            ("cache missing path", {"version": 1, "repos": {"r1": {"caches": [{}]}}}),
            ("cache unknown key", {"version": 1, "repos": {"r1": {"caches": [{"path": ".cache", "x": 1}]}}}),
            ("cache leading slash", {"version": 1, "repos": {"r1": {"caches": [{"path": "/tmp/cache"}]}}}),
            ("cache parent ref", {"version": 1, "repos": {"r1": {"caches": [{"path": "../cache"}]}}}),
            ("cache dot", {"version": 1, "repos": {"r1": {"caches": [{"path": "."}]}}}),
            ("cache git dir", {"version": 1, "repos": {"r1": {"caches": [{"path": ".git/cache"}]}}}),
            ("cache backslash", {"version": 1, "repos": {"r1": {"caches": [{"path": ".cache\\book"}]}}}),
            ("cache glob star", {"version": 1, "repos": {"r1": {"caches": [{"path": ".cache/*"}]}}}),
        ]
        for label, payload in bad_payloads:
            with self.subTest(label=label):
                _write_rules(self.home, payload)
                with self.assertRaises(copy_rules.CopyRulesError):
                    copy_rules.load_copy_rules(self.home)

    def test_directory_at_rules_path_raises_error(self) -> None:
        (self.home / copy_rules.FILE_NAME).mkdir(parents=True)
        with self.assertRaises(copy_rules.CopyRulesError):
            copy_rules.load_copy_rules(self.home)

    def test_glob_star_stays_inside_segment_and_double_star_crosses_segments(self) -> None:
        cases = [
            # Single star stays inside one segment.
            ("docs/reports/quality/*-latest.json", "docs/reports/quality/coverage-latest.json", True),
            ("docs/reports/quality/*-latest.json", "docs/reports/quality/sub/coverage-latest.json", False),
            ("docs/reports/quality/*-latest.json", "docs/reports/coverage-latest.json", False),
            ("*.json", "root.json", True),
            ("*.json", "sub/root.json", False),
            # Double star crosses segments (including zero intermediate segments).
            ("docs/reports/**/*.json", "docs/reports/a.json", True),
            ("docs/reports/**/*.json", "docs/reports/quality/coverage-latest.json", True),
            ("docs/reports/**/*.json", "docs/reports/a/b/c.json", True),
            ("docs/reports/**/*.json", "docs/reports2/a.json", False),
            ("**/coverage-latest.json", "coverage-latest.json", True),
            ("**/coverage-latest.json", "docs/reports/quality/coverage-latest.json", True),
            ("**/coverage-latest.json", "my-coverage-latest.json", False),
            ("dist/**", "dist/app.js", True),
            ("dist/**", "dist/assets/app.js", True),
            ("dist/**", "dist", False),
            ("dist/**", "dist2/app.js", False),
            ("**", "anything.txt", True),
            ("**", "a/b/c.txt", True),
            # Single-char and character classes stay inside one segment.
            ("report-?.json", "report-1.json", True),
            ("report-?.json", "report-/.json", False),
            ("report-[!0-9].json", "report-a.json", True),
            ("report-[!0-9].json", "report-/.json", False),
        ]
        for pattern, path, expected in cases:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(copy_rules.match_glob(pattern, path), expected)


class CacheIgnoreCheckTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = make_git_repo(self.tmp, "repo")
        (self.repo / ".gitignore").write_text(".cache/\n.dir-only/\n.exact-cache\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "gitignore")
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo_id = self.board.register_repo(self.repo)["repo_id"]

    def test_ignored_cache_paths_pass_check(self) -> None:
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "name": "repo",
                        "caches": [
                            {"path": ".cache/book"},
                            {"path": ".dir-only"},
                            {"path": ".exact-cache"},
                        ],
                    }
                },
            },
        )
        result = copy_rules.validate_copy_rules(self.home)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["problems"], [])

    def test_unignored_cache_path_fails_check(self) -> None:
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "caches": [{"path": "not-ignored/cache"}],
                    }
                },
            },
        )
        result = copy_rules.validate_copy_rules(self.home)
        self.assertFalse(result["ok"])
        self.assertEqual([p["code"] for p in result["problems"]], ["cache_not_ignored"])
        self.assertIn("not-ignored/cache", result["problems"][0]["detail"])

    def test_tracked_cache_path_is_refused_even_when_matching_gitignore(self) -> None:
        tracked = self.repo / ".cache" / "tracked"
        tracked.mkdir(parents=True)
        (tracked / "seed.txt").write_text("tracked\n", encoding="utf-8")
        git(self.repo, "add", "-f", ".cache/tracked/seed.txt")
        git(self.repo, "commit", "-qm", "track cache file")

        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "caches": [{"path": ".cache/tracked"}],
                    }
                },
            },
        )
        result = copy_rules.validate_copy_rules(self.home)
        self.assertFalse(result["ok"])
        self.assertEqual([p["code"] for p in result["problems"]], ["cache_not_ignored"])


class ChangedPathsGitTest(TempDirTestCase):
    def test_changed_paths_reports_added_modified_and_deleted_files(self) -> None:
        repo = make_git_repo(self.tmp, "repo")
        (repo / "keep.txt").write_text("v1\n", encoding="utf-8")
        (repo / "drop.txt").write_text("bye\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "seed")
        base_sha = head_commit(repo)

        (repo / "keep.txt").write_text("v2\n", encoding="utf-8")
        (repo / "drop.txt").unlink()
        (repo / "docs" / "reports").mkdir(parents=True)
        (repo / "docs" / "reports" / "a.json").write_text("{}\n", encoding="utf-8")
        tree = snapshot_tree(repo)
        self.assertEqual(
            changed_paths(repo, base_sha, tree),
            ["docs/reports/a.json", "drop.txt", "keep.txt"],
        )


class GeneratedFilesCaptureTest(base.DispatchBase):
    def setUp(self) -> None:
        super().setUp()
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        self.manager = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1")
        self.repo_id = self.board.register_repo(self.repo)["repo_id"]
        # Seed a tracked generated file and a tracked source file so modifications & deletions are tested.
        report_dir = self.repo / "docs" / "reports" / "quality"
        report_dir.mkdir(parents=True)
        (report_dir / "coverage-latest.json").write_text('{"coverage": 80}\n', encoding="utf-8")
        (report_dir / "unchanged-latest.json").write_text('{"unchanged": true}\n', encoding="utf-8")
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "seed tracked files")

    def _prepare_attempt(self) -> tuple[str, Path]:
        intent = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)
        self.dispatcher.run_once()
        attempt_id = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        row = self.manager.prepare(attempt_id, str(self.repo))
        return attempt_id, Path(row["path"])

    def _set_generated_rules(self, patterns: list[str]) -> None:
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "name": "repo",
                        "generated": patterns,
                        "caches": [],
                    }
                },
            },
        )

    def test_acceptance_generated_file_left_out_of_diff_and_listed_in_note(self) -> None:
        self._set_generated_rules(["docs/reports/quality/*-latest.json"])
        attempt_id, wt = self._prepare_attempt()
        (wt / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").write_text(
            '{"coverage": 95}\n', encoding="utf-8"
        )
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        row = self.manager.capture(attempt_id)
        self.assertEqual(row["state"], "captured")
        self.assertEqual(row["tree_sha"], snapshot_tree(wt))
        self.assertIsNotNone(row["diff_artifact_id"])
        self.assertEqual(
            row["note"],
            "left out of the diff (generated): docs/reports/quality/coverage-latest.json",
        )
        # Unchanged generated file is not mentioned.
        self.assertNotIn("unchanged-latest.json", row["note"])

        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"src/a.py", patch)
        self.assertIn(b"+x = 2", patch)
        self.assertNotIn(b"coverage-latest.json", patch)

        # Patch applies cleanly to a fresh checkout and updates only src/a.py.
        clone = self.tmp / "clone"
        git(self.tmp, "clone", "-q", str(self.repo), str(clone))
        subprocess.run(["git", "-C", str(clone), "apply", "-"], input=patch, check=True, capture_output=True)
        self.assertEqual((clone / "src" / "a.py").read_text(encoding="utf-8"), "x = 2\n")
        self.assertEqual(
            (clone / "docs" / "reports" / "quality" / "coverage-latest.json").read_text(encoding="utf-8"),
            '{"coverage": 80}\n',
        )

        # Plain remove (without force) works because generated files do not hold the copy open.
        removed = self.manager.remove(attempt_id)
        self.assertEqual(removed["state"], "removed")

    def test_repo_without_rules_captures_as_before(self) -> None:
        attempt_id, wt = self._prepare_attempt()
        (wt / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").write_text(
            '{"coverage": 95}\n', encoding="utf-8"
        )
        row = self.manager.capture(attempt_id)
        self.assertIsNone(row["note"])
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"src/a.py", patch)
        self.assertIn(b"coverage-latest.json", patch)

    def test_added_and_deleted_generated_files_are_also_filtered_out(self) -> None:
        self._set_generated_rules(["docs/reports/quality/*-latest.json"])
        attempt_id, wt = self._prepare_attempt()
        (wt / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").unlink()
        (wt / "docs" / "reports" / "quality" / "new-latest.json").write_text("{}\n", encoding="utf-8")

        row = self.manager.capture(attempt_id)
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"src/a.py", patch)
        self.assertNotIn(b"coverage-latest.json", patch)
        self.assertNotIn(b"new-latest.json", patch)
        self.assertIn("docs/reports/quality/coverage-latest.json", row["note"])
        self.assertIn("docs/reports/quality/new-latest.json", row["note"])

    def test_many_generated_files_truncate_note(self) -> None:
        self._set_generated_rules(["docs/reports/quality/*.json"])
        attempt_id, wt = self._prepare_attempt()
        for idx in range(7):
            (wt / "docs" / "reports" / "quality" / f"gen-{idx}.json").write_text("{}\n", encoding="utf-8")
        row = self.manager.capture(attempt_id)
        self.assertIsNone(row["diff_artifact_id"])
        self.assertTrue(row["note"].startswith("left out of the diff (generated): "))
        self.assertIn("and 2 more", row["note"])

    def test_oversize_generated_file_filtered_before_size_limit(self) -> None:
        self._set_generated_rules(["docs/reports/quality/*-latest.json"])
        small = WorktreeManager(
            self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1",
            max_patch_bytes=300, max_file_bytes=100,
        )
        attempt_id, wt = self._prepare_attempt()
        (wt / "src" / "a.py").write_text("x = 9\n", encoding="utf-8")
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").write_bytes(b"z" * 2000)
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        row = small.capture(attempt_id)
        self.assertEqual(row["state"], "captured")
        self.assertEqual(
            row["note"],
            "left out of the diff (generated): docs/reports/quality/coverage-latest.json",
        )
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"src/a.py", patch)
        self.assertNotIn(b"coverage-latest.json", patch)
        # Sweep removes it normally (not held as oversize).
        self.assertEqual([r["attempt_id"] for r in small.sweep()], [attempt_id])

    def test_oversize_non_generated_and_generated_both_noted_and_copy_held(self) -> None:
        self._set_generated_rules(["docs/reports/quality/*-latest.json"])
        small = WorktreeManager(
            self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1",
            max_patch_bytes=300, max_file_bytes=100,
        )
        attempt_id, wt = self._prepare_attempt()
        (wt / "src" / "a.py").write_text("x = 9\n", encoding="utf-8")
        (wt / "big.bin").write_bytes(b"b" * 1000)
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").write_text('{"x": 1}\n', encoding="utf-8")
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        row = small.capture(attempt_id)
        self.assertEqual(row["state"], "captured")
        self.assertTrue(row["note"].startswith("left out of the diff (kept in the working copy): "))
        self.assertIn("big.bin", row["note"])
        self.assertIn("left out of the diff (generated): docs/reports/quality/coverage-latest.json", row["note"])
        self.assertEqual(small.sweep(), [])
        with self.assertRaises(WorktreeNotRemovable):
            small.remove(attempt_id)

    def test_malformed_copy_rules_captures_unfiltered_with_note(self) -> None:
        _write_rules(self.home, "{broken json")
        attempt_id, wt = self._prepare_attempt()
        (wt / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").write_text(
            '{"coverage": 95}\n', encoding="utf-8"
        )
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        row = self.manager.capture(attempt_id)
        self.assertEqual(row["state"], "captured")
        self.assertIsNotNone(row["note"])
        self.assertIn("copy-rules.json", row["note"])
        self.assertIn("without filtering", row["note"])
        patch = Path(self.board.open_artifact(row["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"src/a.py", patch)
        self.assertIn(b"coverage-latest.json", patch)


class GeneratedOnlyEmptyCopyTest(IsolatedBase):
    """F4 point 4: if only generated paths changed, treat the copy as having no changes (the existing F2 path)."""

    def setUp(self) -> None:
        super().setUp()
        self.task = self.board.create_task(self.repo, "verify repo")["task_id"]
        self.step = self.board.add_step(self.task, "verify", "researcher")["step_id"]
        self.follow_up = self.board.add_step(self.task, "implement", "implementer")["step_id"]
        self.repo_id = self.board.register_repo(self.repo)["repo_id"]
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "name": "repo",
                        "generated": ["docs/reports/quality/*-latest.json"],
                        "caches": [],
                    }
                },
            },
        )

    def test_only_generated_paths_changed_uses_existing_empty_copy_cleanup_path(self) -> None:
        attempt = self.send()
        attempt_id = attempt["attempt_id"]
        dispatch_id = list(self.orca.dispatches)[-1]
        row = store.get(self.board.store.conn, attempt_id)
        wt = Path(row["path"])
        (wt / "docs" / "reports" / "quality").mkdir(parents=True)
        (wt / "docs" / "reports" / "quality" / "coverage-latest.json").write_text("{}\n", encoding="utf-8")

        self.orca.set_state(dispatch_id, "succeeded")
        self.orca.set_activity(dispatch_id, "idle")
        self.board.complete_attempt(attempt_id, "succeeded", {"via": "cli"})

        captured = self.manager.capture(attempt_id)
        self.assertEqual(captured["state"], "captured")
        self.assertIsNone(captured["diff_artifact_id"])
        self.assertEqual(
            captured["note"],
            "left out of the diff (generated): docs/reports/quality/coverage-latest.json",
        )
        view = self.board.get_attempt(attempt_id)
        self.assertTrue(self.manager.is_empty_copy(view))

        self.dispatcher.manage_sessions()
        removed = self.dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt_id])
        self.assertFalse(wt.exists())
        self.assertEqual(store.get(self.board.store.conn, attempt_id)["state"], "removed")


class DoctorAndCliCopyRulesTest(TempDirTestCase):
    def _fake_orca_script(self) -> Path:
        script = self.tmp / "fake-orca"
        script.write_text("#!/bin/sh\necho '1.4.0-test'\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    def setUp(self) -> None:
        super().setUp()
        self.repo = make_git_repo(self.tmp, "repo")
        (self.repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "gitignore")
        self.board = Board(self.home)
        self.repo_id = self.board.register_repo(self.repo)["repo_id"]
        self.board.close()

    def test_doctor_fails_on_broken_copy_rules_and_passes_on_valid(self) -> None:
        fake_orca = self._fake_orca_script()
        _write_rules(self.home, "{broken")
        bad = _run_cli(self.home, "doctor", extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)})
        self.assertEqual(bad.returncode, 1)
        payload = json.loads(bad.stdout)
        self.assertFalse(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["copy_rules"]["status"], "fail")

        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "name": "repo",
                        "generated": ["docs/reports/quality/*-latest.json"],
                        "caches": [{"path": ".cache/book"}],
                    }
                },
            },
        )
        good = _run_cli(self.home, "doctor", extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)})
        self.assertEqual(good.returncode, 0, good.stderr + good.stdout)
        payload = json.loads(good.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["copy_rules"]["status"], "ok")

    def test_doctor_fails_when_cache_is_not_git_ignored(self) -> None:
        fake_orca = self._fake_orca_script()
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "caches": [{"path": "plain-dir"}],
                    }
                },
            },
        )
        res = _run_cli(self.home, "doctor", extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)})
        self.assertEqual(res.returncode, 1)
        payload = json.loads(res.stdout)
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["copy_rules"]["status"], "fail")
        self.assertIn("plain-dir", checks["copy_rules"]["detail"])

    def test_cli_repo_copy_rules_show_and_check(self) -> None:
        # Absent file: show & check succeed.
        show_empty = _run_cli(self.home, "repo", "copy-rules", "show")
        self.assertEqual(show_empty.returncode, 0, show_empty.stderr)
        show_data = json.loads(show_empty.stdout)["result"]
        self.assertFalse(show_data["exists"])
        self.assertEqual(show_data["repos"], {})

        check_empty = _run_cli(self.home, "repo", "copy-rules", "check")
        self.assertEqual(check_empty.returncode, 0, check_empty.stderr)
        self.assertTrue(json.loads(check_empty.stdout)["ok"])

        # Valid rules: show & check succeed, including --repo filter by path and id.
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "name": "repo",
                        "generated": ["docs/reports/quality/*-latest.json"],
                        "caches": [{"path": ".cache/book"}],
                    }
                },
            },
        )
        show_valid = _run_cli(self.home, "repo", "copy-rules", "show", "--repo", str(self.repo))
        self.assertEqual(show_valid.returncode, 0, show_valid.stderr)
        shown = json.loads(show_valid.stdout)["result"]
        self.assertEqual(shown["repo_id"], self.repo_id)
        self.assertEqual(shown["rules"]["generated"], ["docs/reports/quality/*-latest.json"])

        check_valid = _run_cli(self.home, "repo", "copy-rules", "check")
        self.assertEqual(check_valid.returncode, 0, check_valid.stderr)
        self.assertTrue(json.loads(check_valid.stdout)["ok"])

        # Unignored cache fails check with exit code 1.
        _write_rules(
            self.home,
            {
                "version": 1,
                "repos": {
                    self.repo_id: {
                        "caches": [{"path": "unignored"}],
                    }
                },
            },
        )
        check_bad_cache = _run_cli(self.home, "repo", "copy-rules", "check")
        self.assertEqual(check_bad_cache.returncode, 1)
        bad_payload = json.loads(check_bad_cache.stdout)
        self.assertFalse(bad_payload["ok"])
        self.assertEqual(bad_payload["result"]["problems"][0]["code"], "cache_not_ignored")

        # Malformed file fails show (exit 2) and check (exit 1).
        _write_rules(self.home, "{broken")
        show_bad = _run_cli(self.home, "repo", "copy-rules", "show")
        self.assertEqual(show_bad.returncode, 2)
        check_bad = _run_cli(self.home, "repo", "copy-rules", "check")
        self.assertEqual(check_bad.returncode, 1)
        self.assertFalse(json.loads(check_bad.stdout)["ok"])


class BackupCopyRulesTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = make_git_repo(self.tmp / "src-repo", "repo")
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo_id = self.board.register_repo(self.repo)["repo_id"]
        self.board.create_task(self.repo, "card")
        self.board.set_dispatch_enabled(False)
        self.dest = self.tmp / "backup"
        self.new_home = self.tmp / "restored-home"

    def test_backup_includes_verifies_and_restores_copy_rules(self) -> None:
        rules_payload = {
            "version": 1,
            "repos": {
                self.repo_id: {
                    "name": "repo",
                    "generated": ["docs/reports/quality/*-latest.json"],
                    "caches": [{"path": ".cache/book"}],
                }
            },
        }
        _write_rules(self.home, rules_payload)

        manifest = backup.create_backup(self.board, self.dest)
        self.assertTrue(manifest.get("copy_rules_sha256"))
        self.assertTrue((self.dest / copy_rules.FILE_NAME).is_file())
        verified = backup.verify_backup(self.dest)
        self.assertTrue(verified["ok"], verified["problems"])

        clone = make_git_repo(self.tmp / "clone-repo", "repo")
        result = backup.restore_backup(self.dest, self.new_home, {self.repo_id: clone})
        restored_file = self.new_home / copy_rules.FILE_NAME
        self.assertTrue(restored_file.is_file())
        self.assertEqual(json.loads(restored_file.read_text(encoding="utf-8")), rules_payload)
        self.assertNotIn("missing_copy_rules", [p["code"] for p in result["problems"]])
        self.assertNotIn("copy_rules_checksum_mismatch", [p["code"] for p in result["problems"]])

    def test_verify_flags_tampered_or_missing_copy_rules(self) -> None:
        _write_rules(self.home, {"version": 1, "repos": {}})
        backup.create_backup(self.board, self.dest)

        # Tamper with copy-rules.json inside the backup.
        (self.dest / copy_rules.FILE_NAME).write_text('{"version": 1, "repos": {"x": {}}}\n', encoding="utf-8")
        tampered = backup.verify_backup(self.dest)
        self.assertFalse(tampered["ok"])
        self.assertIn("copy_rules_checksum_mismatch", [p["code"] for p in tampered["problems"]])

        # Delete copy-rules.json from the backup.
        (self.dest / copy_rules.FILE_NAME).unlink()
        missing = backup.verify_backup(self.dest)
        self.assertFalse(missing["ok"])
        self.assertIn("missing_copy_rules", [p["code"] for p in missing["problems"]])

    def test_backup_without_copy_rules_does_not_import_stray_file(self) -> None:
        manifest = backup.create_backup(self.board, self.dest)
        self.assertIsNone(manifest.get("copy_rules_sha256"))
        # Drop an unmanifested stray copy-rules.json into the backup folder.
        (self.dest / copy_rules.FILE_NAME).write_text('{"version": 1, "repos": {}}\n', encoding="utf-8")
        self.assertTrue(backup.verify_backup(self.dest)["ok"])
        clone = make_git_repo(self.tmp / "clone-repo", "repo")
        backup.restore_backup(self.dest, self.new_home, {self.repo_id: clone})
        self.assertFalse((self.new_home / copy_rules.FILE_NAME).exists())


if __name__ == "__main__":
    unittest.main()
