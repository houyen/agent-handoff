import subprocess
import tempfile
import unittest
from pathlib import Path

from support import make_git_repo
from agent_handoff import worktree_git as wg


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class CommitTreeTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.repo = make_git_repo(Path(holder.name).resolve(), "r")
        (self.repo / "a.txt").write_text("edit\n")
        (self.repo / "new.txt").write_text("new\n")
        self.head = wg.head_commit(self.repo)
        self.tree = wg.snapshot_tree(self.repo)

    def test_makes_a_commit_with_that_tree_and_parent_without_moving_any_ref(self):
        refs_before = git(self.repo, "for-each-ref")
        status_before = git(self.repo, "status", "--porcelain=v2")
        sha = wg.commit_tree(self.repo, self.tree, self.head, "snapshot")
        self.assertRegex(sha, r"^[0-9a-f]{40}$")
        self.assertEqual(git(self.repo, "rev-parse", sha + "^{tree}"), self.tree)
        self.assertEqual(git(self.repo, "rev-parse", sha + "^"), self.head)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.repo, "for-each-ref"), refs_before)
        self.assertEqual(git(self.repo, "status", "--porcelain=v2"), status_before)

    def test_works_without_a_configured_identity_and_with_signing_switched_on(self):
        git(self.repo, "config", "--unset", "user.name")
        git(self.repo, "config", "--unset", "user.email")
        git(self.repo, "config", "commit.gpgsign", "true")
        git(self.repo, "config", "user.signingkey", "nonexistent")
        sha = wg.commit_tree(self.repo, self.tree, self.head, "snapshot")
        self.assertEqual(git(self.repo, "cat-file", "-t", sha), "commit")
        self.assertNotIn("gpgsig", git(self.repo, "cat-file", "-p", sha))

    def test_bad_inputs_are_git_errors(self):
        for tree, parent in (("0" * 40, self.head), (self.tree, "0" * 40), ("not-a-sha", self.head)):
            with self.assertRaises(wg.GitError):
                wg.commit_tree(self.repo, tree, parent, "x")


if __name__ == "__main__":
    unittest.main()
