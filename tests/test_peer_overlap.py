"""A card with paired steps lists the files both captured diffs changed, and never fails because of a bad diff."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_peer_steps import OTHER_TARGET, PeerBase

from agent_handoff import attempt_worktrees as aw
from agent_handoff import peers, views
from agent_handoff.blobs import blob_path


def block(path: str, new: str | None = None, *, old: str | None = None, body: str = "@@ -1 +1 @@\n-a\n+b\n") -> str:
    """One `git diff` file block. `old`/`new` of None mean /dev/null (added or deleted file)."""
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{body}"


class OverlapBase(PeerBase):
    def setUp(self):
        super().setUp()
        self.pair()
        self.attempt_one = self.submit(step_id=self.step)["attempt_ids"][0]
        self.attempt_two = self.submit(step_id=self.other, target=OTHER_TARGET)["attempt_ids"][0]

    def capture(self, attempt: str, text: str, name: str | None = None) -> str:
        path = self.tmp / (name or f"{attempt}.diff")
        path.write_text(text, encoding="utf-8")
        artifact = self.board.add_artifact(
            self.task, path, "diff", name=f"{attempt}.diff", created_by="board", attempt_id=attempt)
        with self.board.store.transaction() as txn:
            aw.register(txn, attempt, f"copy-{attempt}", str(self.tmp / f"wt-{attempt}"), None, str(self.repo), "base")
            aw.mark_captured(txn, attempt, f"tree-{attempt}", artifact["artifact_id"])
        return artifact["artifact_id"]

    def overlaps(self) -> list:
        return views.card_detail(self.board, self.task)["peer_overlaps"]

    def files(self, one: str, two: str) -> list:
        self.capture(self.attempt_one, one)
        self.capture(self.attempt_two, two)
        found = self.overlaps()
        self.assertEqual(len(found), 1)
        return found[0]["files"]


class SharedFilesTest(OverlapBase):
    def test_a_shared_file_is_listed_with_both_steps(self):
        self.capture(self.attempt_one, block("src/a.py") + block("only_one.py"))
        self.capture(self.attempt_two, block("src/a.py") + block("only_two.py"))
        self.assertEqual(self.overlaps(), [{
            "step_ids": [self.step, self.other], "positions": [1, 2], "files": ["src/a.py"], "unreadable": False}])

    def test_no_shared_file_gives_no_entry(self):
        self.capture(self.attempt_one, block("one.py"))
        self.capture(self.attempt_two, block("two.py"))
        self.assertEqual(self.overlaps(), [])

    def test_a_pair_with_only_one_captured_diff_gives_no_entry(self):
        self.capture(self.attempt_one, block("a.py"))
        self.assertEqual(self.overlaps(), [])

    def test_added_and_deleted_files_count(self):
        added = "diff --git a/n.txt b/n.txt\nnew file mode 100644\n--- /dev/null\n+++ b/n.txt\n@@ -0,0 +1 @@\n+x\n"
        deleted = "diff --git a/n.txt b/n.txt\ndeleted file mode 100644\n--- a/n.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
        self.assertEqual(self.files(added, deleted), ["n.txt"])

    def test_both_names_of_a_rename_count(self):
        rename = "diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\nrename to new.py\n"
        self.assertEqual(self.files(rename, block("old.py")), ["old.py"])

    def test_the_new_name_of_a_rename_matches_too(self):
        rename = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"
        self.assertEqual(self.files(rename, block("new.py")), ["new.py"])

    def test_paths_with_spaces_plain_and_quoted(self):
        plain = block("my docs/a b.md")
        quoted = ('diff --git "a/caf\\303\\251 x.md" "b/caf\\303\\251 x.md"\n'
                  '--- "a/caf\\303\\251 x.md"\n+++ "b/caf\\303\\251 x.md"\n@@ -1 +1 @@\n-a\n+b\n')
        self.assertEqual(self.files(plain + quoted, block("my docs/a b.md") + block("caf\u00e9 x.md")),
                         ["caf\u00e9 x.md", "my docs/a b.md"])

    def test_binary_and_mode_only_blocks_use_the_header_names(self):
        binary = "diff --git a/img/logo.png b/img/logo.png\nGIT binary patch\nliteral 1\nIcmZ\n\n"
        mode = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
        self.assertEqual(self.files(binary + mode, block("img/logo.png") + block("run.sh")), ["img/logo.png", "run.sh"])

    def test_a_removed_line_that_looks_like_a_header_is_not_a_file(self):
        tricky = block("a.py", body="@@ -1,2 +1 @@\n--- a/ghost.py\n-x\n+++ b/ghost2.py\n")
        self.assertEqual(self.files(tricky, block("ghost.py") + block("a.py")), ["a.py"])

    def test_the_latest_attempt_of_each_step_is_used(self):
        self.capture(self.attempt_one, block("old_idea.py"))
        newer = self.submit(step_id=self.step, target={"adapter": "fake", "session_ref": "third"})["attempt_ids"][0]
        self.capture(newer, block("shared.py"))
        self.capture(self.attempt_two, block("old_idea.py") + block("shared.py"))
        self.assertEqual(self.overlaps()[0]["files"], ["shared.py"])


class BadDiffTest(OverlapBase):
    def assert_unreadable(self):
        self.assertEqual(self.overlaps(), [{
            "step_ids": [self.step, self.other], "positions": [1, 2], "files": [], "unreadable": True}])

    def test_a_missing_blob_does_not_break_the_card(self):
        self.capture(self.attempt_one, block("a.py"))
        artifact = self.capture(self.attempt_two, block("a.py"))
        sha = self.board.store.conn.execute(
            "SELECT sha256 FROM artifact_versions WHERE artifact_id = ?", (artifact,)).fetchone()["sha256"]
        blob = blob_path(self.board.store, sha)
        blob.chmod(0o644)
        blob.unlink()
        self.assert_unreadable()

    def test_a_changed_blob_does_not_break_the_card(self):
        self.capture(self.attempt_one, block("a.py"))
        artifact = self.capture(self.attempt_two, block("a.py"))
        sha = self.board.store.conn.execute(
            "SELECT sha256 FROM artifact_versions WHERE artifact_id = ?", (artifact,)).fetchone()["sha256"]
        blob = blob_path(self.board.store, sha)
        blob.chmod(0o644)
        blob.write_text(block("a.py") + "tampered\n", encoding="utf-8")
        self.assert_unreadable()

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs file permissions that apply")
    def test_a_diff_the_system_refuses_to_open_does_not_break_the_card(self):
        self.capture(self.attempt_one, block("a.py"))
        artifact = self.capture(self.attempt_two, block("a.py"))
        sha = self.board.store.conn.execute(
            "SELECT sha256 FROM artifact_versions WHERE artifact_id = ?", (artifact,)).fetchone()["sha256"]
        blob = blob_path(self.board.store, sha)
        blob.chmod(0)
        self.addCleanup(blob.chmod, 0o644)
        self.assert_unreadable()

    def test_a_very_large_diff_is_not_read(self):
        self.capture(self.attempt_one, block("a.py"))
        self.capture(self.attempt_two, block("a.py"))
        with patch.object(peers, "MAX_DIFF_BYTES", 10), patch.object(peers.Path, "read_bytes", side_effect=AssertionError):
            self.assert_unreadable()

    def test_text_that_is_not_a_diff_is_unreadable(self):
        self.capture(self.attempt_one, block("a.py"))
        self.capture(self.attempt_two, "this is a note, not a patch\n")
        self.assert_unreadable()

    def test_a_malformed_quoted_name_does_not_break_the_card(self):
        self.capture(self.attempt_one, block("a.py") + 'diff --git "a/x\\\u20ac" "b/x\\\u20ac"\n')
        self.capture(self.attempt_two, block("a.py"))
        self.assertEqual(self.overlaps()[0]["files"], ["a.py"])

    def test_a_quoted_name_ending_in_a_backslash_is_read_whole(self):
        mode = 'diff --git "a/q\\\\" "b/q\\\\"\nold mode 100644\nnew mode 100755\n'
        self.assertEqual(peers.diff_paths(mode), {"q\\"})

    def test_an_empty_diff_has_no_files_and_no_warning(self):
        self.capture(self.attempt_one, block("a.py"))
        self.capture(self.attempt_two, "")
        self.assertEqual(self.overlaps(), [])


class NoPairTest(PeerBase):
    def test_a_card_without_a_pair_has_an_empty_list_and_reads_no_diff(self):
        with patch.object(peers, "step_diff_files", side_effect=AssertionError("read a diff")):
            detail = views.card_detail(self.board, self.task)
        self.assertEqual(detail["peer_overlaps"], [])


if __name__ == "__main__":
    unittest.main()
