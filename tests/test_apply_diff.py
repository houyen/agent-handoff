"""Tests for POST /api/artifacts/<id>/versions/<n>/apply and `board artifact apply`."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch as mock_patch

from support import SRC, TempDirTestCase, git, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff import apply_diff
from agent_handoff.service import AgentHandoffService
from agent_handoff.views import card_detail
from agent_handoff.worktree_git import diff_between, head_commit, snapshot_tree


def _make_patch(repo: Path, edits: dict[str, str | None]) -> bytes:
    """Create a real git patch against `repo`'s HEAD and restore `repo` to clean HEAD."""
    base = head_commit(repo)
    for rel, content in edits.items():
        target = repo / rel
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    tree = snapshot_tree(repo)
    patch = diff_between(repo, base, tree)
    git(repo, "checkout", "--", ".")
    git(repo, "clean", "-fd")
    return patch


class ApplyDiffEndpointTest(ServiceCase):
    def _add_diff(self, task: str, patch: bytes, name: str = "changes.diff") -> dict:
        path = self.tmp / name
        path.write_bytes(patch)
        return self.seed.add_artifact(task, path, "diff", name=name, created_by="implementer")

    def test_clean_checkout_applies_diff_records_system_comment_and_leaves_index_untouched(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "updated fixture\n", "notes/new.txt": "hello\n"})
        art = self._add_diff(task, patch, name="fix.diff")
        head_before = git(self.repo_a, "rev-parse", "HEAD")
        index_before = (self.repo_a / ".git" / "index").read_bytes()

        res = self.result(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/{art['version']}/apply",
            {"event_id": "apply-clean-1"},
        )
        self.assertEqual(res["files"], ["README.md", "notes/new.txt"])
        self.assertTrue(res["applied"])
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "updated fixture\n")
        self.assertEqual((self.repo_a / "notes" / "new.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertEqual(git(self.repo_a, "rev-parse", "HEAD"), head_before)
        self.assertEqual((self.repo_a / ".git" / "index").read_bytes(), index_before)
        self.assertEqual(git(self.repo_a, "diff", "--cached"), "")

        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(len(detail["comments"]), 1)
        comment = detail["comments"][0]
        self.assertEqual(comment["author"], "system")
        self.assertEqual(comment["author_kind"], "system")
        self.assertEqual(comment["body"], "Applied fix.diff v1 to the checkout. Files: README.md, notes/new.txt. "
                         "Other uncommitted changes were left alone.")

    def test_untracked_non_clashing_file_is_allowed_while_clashing_untracked_file_fails_check(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"added.txt": "from patch\n"})
        art = self._add_diff(task, patch, name="add.diff")

        # Non-clashing untracked file is allowed.
        (self.repo_a / "scratch.tmp").write_text("keep me\n", encoding="utf-8")
        # Clashing untracked files are reported alongside other path conflicts.
        (self.repo_a / "added.txt").write_text("existing untracked\n", encoding="utf-8")
        status, _, raw = self.request(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-clash-1"},
        )
        self.assertEqual(status, 409, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["error"]["code"], "checkout_not_clean")
        self.assertIn("added.txt", payload["error"]["message"])
        self.assertEqual((self.repo_a / "added.txt").read_text(encoding="utf-8"), "existing untracked\n")

        # Remove the clashing file; non-clashing untracked file stays and patch applies cleanly.
        (self.repo_a / "added.txt").unlink()
        res = self.result(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-after-remove-clash"},
        )
        self.assertTrue(res["applied"])
        self.assertEqual(res["files"], ["added.txt"])
        self.assertEqual((self.repo_a / "scratch.tmp").read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual((self.repo_a / "added.txt").read_text(encoding="utf-8"), "from patch\n")

    def test_overlapping_tracked_change_is_refused_and_nothing_changes(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "patched\n", "other.txt": "new file\n"})
        art = self._add_diff(task, patch)

        (self.repo_a / "README.md").write_text("local edit\n", encoding="utf-8")
        code = self.error_code(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-dirty-1"},
            status=409,
        )
        self.assertEqual(code, "checkout_not_clean")
        self.assertFalse((self.repo_a / "other.txt").exists())
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "local edit\n")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["comments"], [])

    def test_unrelated_changes_remain_byte_identical_and_staged_changes_stay_staged(self):
        task, _ = self.make_card(self.repo_a)
        self.repo_a.joinpath("local.txt").write_text("original\n")
        git(self.repo_a, "add", "local.txt")
        git(self.repo_a, "commit", "-qm", "add local file")
        art = self._add_diff(task, _make_patch(self.repo_a, {"README.md": "applied\n"}))
        self.repo_a.joinpath("local.txt").write_text("modified\n")
        self.repo_a.joinpath("staged.txt").write_text("staged\n")
        git(self.repo_a, "add", "staged.txt")
        self.repo_a.joinpath("staged.txt").write_text("further edit\n")
        self.repo_a.joinpath("scratch.tmp").write_bytes(b"\x00untracked")
        index = self.repo_a / ".git" / "index"
        before = index.read_bytes()
        result = self.result("POST", f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
                             {"event_id": "dirty-replay"})
        self.assertEqual(result["files"], ["README.md"])
        self.assertIn("left alone", result["message"])
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.repo_a.joinpath("local.txt").read_text(), "modified\n")
        self.assertEqual(self.repo_a.joinpath("staged.txt").read_text(), "further edit\n")
        self.assertEqual(self.repo_a.joinpath("scratch.tmp").read_bytes(), b"\x00untracked")
        self.assertEqual(git(self.repo_a, "show", ":staged.txt"), "staged")
        self.assertEqual(self.result("POST", f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
                                     {"event_id": "dirty-replay"}), result)

    def test_both_rename_paths_and_untracked_ancestors_are_reported(self):
        rename = (b"diff --git a/README.md b/renamed.txt\n"
                  b"similarity index 100%\nrename from README.md\nrename to renamed.txt\n")
        nested = _make_patch(self.repo_a, {"new/path.txt": "nested\n"})
        self.repo_a.joinpath("README.md").unlink()
        self.repo_a.joinpath("renamed.txt").write_text("local target\n")
        self.repo_a.joinpath("new").symlink_to(self.tmp, target_is_directory=True)
        checked = apply_diff.check_patch(self.repo_a, rename + nested)
        self.assertEqual(checked["files"], ["README.md", "new/path.txt", "renamed.txt"])
        self.assertEqual(checked["conflicts"], {"count": 3, "paths": ["README.md", "new", "renamed.txt"]})
        self.assertFalse(self.tmp.joinpath("path.txt").exists())

    def test_untracked_descendants_of_a_patch_path_are_reported(self):
        patch = _make_patch(self.repo_a, {"new": "a file\n"})
        self.repo_a.joinpath("new").mkdir()
        self.repo_a.joinpath("new/local").write_text("local file\n")
        checked = apply_diff.check_patch(self.repo_a, patch)
        self.assertEqual(checked["conflicts"], {"count": 1, "paths": ["new/local"]})

    def test_local_staged_rename_overlaps_original_name_of_patch_deletion(self):
        patch = _make_patch(self.repo_a, {"README.md": None})
        git(self.repo_a, "mv", "README.md", "elsewhere")
        checked = apply_diff.check_patch(self.repo_a, patch)
        self.assertEqual(checked["conflicts"], {"count": 1, "paths": ["README.md"]})

    def test_mode_only_diff_refuses_an_edit_hidden_by_assume_unchanged(self):
        patch = b"diff --git a/README.md b/README.md\nold mode 100644\nnew mode 100755\n"
        git(self.repo_a, "update-index", "--assume-unchanged", "README.md")
        self.repo_a.joinpath("README.md").write_text("hidden edit\n")
        self.assertEqual(apply_diff.check_patch(self.repo_a, patch)["conflicts"]["paths"], ["README.md"])

    def test_rolls_back_if_board_cannot_record_the_event(self):
        task, _ = self.make_card(self.repo_a)
        art = self._add_diff(task, _make_patch(self.repo_a, {"README.md": "new version\n"}))
        before = self.repo_a.joinpath(".git/index").read_bytes()
        with mock_patch.object(self.seed.store, "run_idempotent", side_effect=RuntimeError("database unavailable")):
            with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                self.seed.apply_diff_artifact(art["artifact_id"], 1, "failed-record")
        self.assertEqual(self.repo_a.joinpath("README.md").read_text(), "fixture\n")
        self.assertEqual(self.repo_a.joinpath(".git/index").read_bytes(), before)

    def test_apply_binary_mode_symlink_and_unusual_names(self):
        name = "-caf\N{LATIN SMALL LETTER E WITH ACUTE} with spaces"
        new = self.repo_a / name
        new.write_bytes(b"\0\xffbinary\n")
        new.chmod(0o755)
        link = self.repo_a / "link"
        link.symlink_to(name)
        patch = diff_between(self.repo_a, head_commit(self.repo_a), snapshot_tree(self.repo_a))
        new.unlink()
        link.unlink()
        index = self.repo_a.joinpath(".git/index")
        before = index.read_bytes()
        self.assertEqual(apply_diff.check_patch(self.repo_a, patch)["files"], [name, "link"])
        self.assertEqual(apply_diff.apply_patch(self.repo_a, patch), [name, "link"])
        self.assertEqual(new.read_bytes(), b"\0\xffbinary\n")
        self.assertTrue(new.stat().st_mode & 0o100)
        self.assertEqual(link.readlink(), Path(name))
        self.assertEqual(index.read_bytes(), before)

    def test_edit_during_git_check_is_preserved(self):
        patch = _make_patch(self.repo_a, {"README.md": "patched\n"})
        readme = self.repo_a / "README.md"
        run_git = apply_diff._run_git

        def edit_after_check(root, args, **kwargs):
            result = run_git(root, args, **kwargs)
            if args == ["apply", "--check", "-"]:
                self.assertEqual(result.returncode, 0)
                readme.write_text("new local edit\n")
            return result

        with mock_patch.object(apply_diff, "_run_git", side_effect=edit_after_check):
            with self.assertRaisesRegex(apply_diff.CheckoutNotClean, "README.md"):
                apply_diff.apply_patch(self.repo_a, patch)
        self.assertEqual(readme.read_text(), "new local edit\n")

    def test_late_write_failure_rolls_back_files_and_new_directories(self):
        patch = _make_patch(self.repo_a, {"README.md": "patched\n", "new/added": "new\n"})
        index = self.repo_a / ".git" / "index"
        before = index.read_bytes()
        run_git = apply_diff._run_git

        def fail_after_write(root, args, **kwargs):
            result = run_git(root, args, **kwargs)
            if args == ["apply", "-"]:
                self.assertEqual(result.returncode, 0)
                return subprocess.CompletedProcess(args, 1, b"", b"injected write failure")
            return result

        with mock_patch.object(apply_diff, "_run_git", side_effect=fail_after_write):
            with self.assertRaisesRegex(apply_diff.DiffDoesNotApply, "injected write failure"):
                apply_diff.apply_patch(self.repo_a, patch)
        self.assertEqual(self.repo_a.joinpath("README.md").read_bytes(), b"fixture\n")
        self.assertFalse(self.repo_a.joinpath("new").exists())
        self.assertEqual(index.read_bytes(), before)

    def test_diff_that_does_not_apply_returns_409_with_git_first_error_line(self) -> None:
        task, _ = self.make_card(self.repo_a)
        bad_patch = (
            b"--- a/README.md\n"
            b"+++ b/README.md\n"
            b"@@ -1 +1 @@\n"
            b"-line that is not in the file\n"
            b"+replacement\n"
        )
        art = self._add_diff(task, bad_patch, name="stale.diff")

        status, _, raw = self.request(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-bad-1"},
        )
        self.assertEqual(status, 409, raw)
        err = json.loads(raw)["error"]
        self.assertEqual(err["code"], "diff_does_not_apply")
        self.assertTrue(err["message"].strip())
        self.assertNotIn("\n", err["message"])
        self.assertIn("README.md", err["message"])
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "fixture\n")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["comments"], [])

    def test_non_diff_artifact_is_refused(self) -> None:
        task, _ = self.make_card(self.repo_a)
        csv_art = self.add_csv(task)
        code = self.error_code(
            "POST",
            f"/api/artifacts/{csv_art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-nondiff-1"},
            status=400,
        )
        self.assertEqual(code, "invalid_input")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["comments"], [])

    def test_agent_token_is_refused(self) -> None:
        task, (step,) = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "agent edit\n"})
        art = self._add_diff(task, patch)
        submitted = self.seed.submit_intent(task, step, {"adapter": "fake", "session_ref": "agent-1"})
        agent_token = self.seed.write_capability(task, submitted["attempt_ids"][0], "agent")

        code = self.error_code(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-agent-1"},
            token=agent_token,
            status=403,
        )
        self.assertEqual(code, "forbidden")
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "fixture\n")

    def test_replayed_event_id_returns_first_result_and_does_not_apply_twice(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "applied once\n"})
        art = self._add_diff(task, patch, name="once.diff")

        first = self.result(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-replay-1"},
        )
        second = self.result(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-replay-1"},
        )
        self.assertTrue(first["applied"])
        self.assertEqual(first["files"], ["README.md"])
        self.assertEqual(second, first)
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "applied once\n")
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(len(detail["comments"]), 1)

    def test_missing_event_id_and_unknown_artifact_or_version_fail_cleanly(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "v1\n"})
        art = self._add_diff(task, patch)

        self.assertEqual(
            self.error_code("POST", f"/api/artifacts/{art['artifact_id']}/versions/1/apply", {}, status=400),
            "invalid_input",
        )
        self.assertEqual(
            self.error_code("POST", "/api/artifacts/A-9999/versions/1/apply", {"event_id": "e1"}, status=404),
            "not_found",
        )
        self.assertEqual(
            self.error_code("POST", f"/api/artifacts/{art['artifact_id']}/versions/9/apply", {"event_id": "e2"}, status=404),
            "not_found",
        )

    def test_corrupt_blob_fails_with_checksum_mismatch_before_touching_checkout(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "changed\n"})
        art = self._add_diff(task, patch)
        blob = self.seed.store.blob_dir / art["sha256"][:2] / art["sha256"]
        blob.chmod(0o644)
        blob.write_bytes(b"corrupted content")

        code = self.error_code(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-corrupt-1"},
            status=409,
        )
        self.assertEqual(code, "checksum_mismatch")
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "fixture\n")

    def test_overlapping_staged_change_is_refused(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"extra.txt": "new\n", "staged.txt": "from patch\n"})
        art = self._add_diff(task, patch)

        (self.repo_a / "staged.txt").write_text("staged\n", encoding="utf-8")
        git(self.repo_a, "add", "staged.txt")
        code = self.error_code(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-staged-1"},
            status=409,
        )
        self.assertEqual(code, "checkout_not_clean")
        self.assertFalse((self.repo_a / "extra.txt").exists())

    def test_event_id_reused_from_different_operation_raises_event_conflict(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": "conflict\n"})
        art = self._add_diff(task, patch)
        self.seed.add_comment(task, "first comment", "user", "user", event_id="shared-ev")

        code = self.error_code(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "shared-ev"},
            status=400,
        )
        self.assertEqual(code, "event_conflict")
        self.assertEqual((self.repo_a / "README.md").read_text(encoding="utf-8"), "fixture\n")

    def test_deletion_diff_removes_file_and_reports_path(self) -> None:
        task, _ = self.make_card(self.repo_a)
        patch = _make_patch(self.repo_a, {"README.md": None})
        art = self._add_diff(task, patch, name="delete.diff")

        res = self.result(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-del-1"},
        )
        self.assertTrue(res["applied"])
        self.assertEqual(res["files"], ["README.md"])
        self.assertFalse((self.repo_a / "README.md").exists())
        self.assertEqual(git(self.repo_a, "diff", "--cached"), "")

    def test_plain_non_git_folder_checkout_is_refused(self) -> None:
        plain = self.tmp / "plain-folder"
        plain.mkdir()
        task, _ = self.make_card(plain)
        patch = b"--- /dev/null\n+++ b/a.txt\n@@ -0,0 +1 @@\n+hi\n"
        art = self._add_diff(task, patch)

        code = self.error_code(
            "POST",
            f"/api/artifacts/{art['artifact_id']}/versions/1/apply",
            {"event_id": "apply-plain-1"},
            status=400,
        )
        self.assertEqual(code, "invalid_input")
        self.assertFalse((plain / "a.txt").exists())


class BoardArtifactApplyCliTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = make_git_repo(self.tmp, "project")
        self.service = AgentHandoffService(self.home, port=0, persistent_token=True, log=lambda _: None)
        self.service.start()
        self.addCleanup(self.service.stop)
        self.url = self.service.origin

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
        return subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_check_reports_success_and_conflicts_without_comments_events_or_disk_writes(self):
        task = self.service.board.create_task(self.repo, "CLI check")["task_id"]
        patch_file = self.tmp / "check.diff"
        patch_file.write_bytes(_make_patch(self.repo, {"README.md": "patch\n"}))
        art = self.service.board.add_artifact(task, patch_file, "diff")
        args = ("board", "artifact", "apply", "--check", "--url", self.url,
                "--artifact", art["artifact_id"], "--version", "1", "--event-id", "check-only")
        index = self.repo / ".git" / "index"
        before = index.read_bytes()
        for content, expected in (("fixture\n", True), ("local edit\n", False)):
            self.repo.joinpath("README.md").write_text(content)
            checked = self._run_cli(*args)
            self.assertEqual(checked.returncode, 0 if expected else 2, checked.stderr)
            result = json.loads(checked.stdout)["result"]
            self.assertEqual(result["would_apply"], expected)
            self.assertEqual(result["files"], ["README.md"])
            self.assertEqual(result["conflicts"]["paths"], [] if expected else ["README.md"])
            self.assertEqual(self.repo.joinpath("README.md").read_text(), content)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(card_detail(self.service.board, task)["comments"], [])
        self.assertIsNone(self.service.board.store.conn.execute(
            "SELECT 1 FROM events WHERE event_id = 'check-only'").fetchone())

    def test_board_artifact_apply_cli_applies_and_replays_idempotently(self) -> None:
        task = self.service.board.create_task(self.repo, "CLI apply")["task_id"]
        patch = _make_patch(self.repo, {"README.md": "cli updated\n"})
        patch_file = self.tmp / "cli.diff"
        patch_file.write_bytes(patch)
        art = self.service.board.add_artifact(task, patch_file, "diff", name="cli.diff", created_by="implementer")

        first = self._run_cli(
            "board", "artifact", "apply",
            "--url", self.url,
            "--artifact", art["artifact_id"],
            "--version", "1",
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        data1 = json.loads(first.stdout)
        self.assertTrue(data1["ok"])
        self.assertTrue(data1["result"]["applied"])
        self.assertEqual(data1["result"]["files"], ["README.md"])
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "cli updated\n")

        # Re-running the same CLI command uses the same deterministic event_id and succeeds without applying twice.
        second = self._run_cli(
            "board", "artifact", "apply",
            "--url", self.url,
            "--artifact", art["artifact_id"],
            "--version", "1",
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        data2 = json.loads(second.stdout)
        self.assertEqual(data2["result"], data1["result"])

        # Using a fresh --event-id on the now-dirty checkout returns checkout_not_clean (exit 2).
        dirty = self._run_cli(
            "board", "artifact", "apply",
            "--url", self.url,
            "--artifact", art["artifact_id"],
            "--version", "1",
            "--event-id", "fresh-event-id",
        )
        self.assertEqual(dirty.returncode, 2)
        err = json.loads(dirty.stderr)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "checkout_not_clean")


if __name__ == "__main__":
    unittest.main()
