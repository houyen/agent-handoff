import os
import subprocess
import tempfile
from unittest.mock import patch

from support import TempDirTestCase, add_worktree, git, make_git_repo
from agent_handoff.worktree_git import GitError, PatchTooLarge, diff_between, head_commit, snapshot_tree


def files(repo):
    return {
        path.relative_to(repo): (path.read_bytes(), bool(path.stat().st_mode & 0o100))
        for path in repo.rglob("*")
        if ".git" not in path.relative_to(repo).parts and path.is_file()
    }


class WorktreeGitTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {
            "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = make_git_repo(self.tmp, "main checkout")
        self.base = head_commit(self.repo)

    def test_clean_tree_matches_head_and_produces_empty_patch(self):
        self.assertRegex(self.base, r"^[0-9a-f]{40}$")
        self.assertEqual(self.base, git(self.repo, "rev-parse", "HEAD"))
        tree = snapshot_tree(self.repo)
        self.assertEqual(tree, git(self.repo, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(diff_between(self.repo, self.base, tree, 0), b"")

    def test_tree_changes_with_working_bytes_and_excludes_ignored_files(self):
        (self.repo / ".gitignore").write_text("*.log\n")
        original = snapshot_tree(self.repo)
        (self.repo / "ignored.log").write_text("noise")
        self.assertEqual(original, snapshot_tree(self.repo))
        path = self.repo / "tracked.log"
        path.write_bytes(b"staged")
        git(self.repo, "add", "-f", "tracked.log")
        staged = snapshot_tree(self.repo)
        path.write_bytes(b"edited")
        edited = snapshot_tree(self.repo)
        self.assertEqual(len({original, staged, edited}), 3)
        self.assertEqual(git(self.repo, "show", f"{edited}:tracked.log"), "edited")
        path.write_bytes(b"staged")
        self.assertEqual(staged, snapshot_tree(self.repo))

    def test_linked_worktree_patch_recreates_files_bytes_and_modes(self):
        repo = add_worktree(self.repo, self.tmp / "linked checkout", "draft")
        for name in ("delete me", "stage delete", "mode", "image"):
            (repo / name).write_bytes(b"base\0data")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base files")
        base = head_commit(repo)
        (repo / "later").write_text("later commit")
        git(repo, "add", "later")
        git(repo, "commit", "-qm", "later")
        (repo / "delete me").unlink()
        git(repo, "rm", "stage delete")
        (repo / "mode").chmod(0o755)
        (repo / "image").write_bytes(b"new\0image")
        (repo / "README.md").write_text("staged")
        git(repo, "add", "README.md")
        (repo / "README.md").write_text("working")
        (repo / "new dir").mkdir()
        (repo / "new dir" / "new image").write_bytes(b"new\0file")
        (repo / "staged only").write_text("staged addition")
        git(repo, "add", "staged only")

        status = git(repo, "status", "--porcelain")
        index = repo / git(repo, "rev-parse", "--git-path", "index")
        before_index = index.read_bytes()
        before_files = files(repo)
        tree = snapshot_tree(repo)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertEqual(git(repo, "status", "--porcelain"), status)
        self.assertEqual(files(repo), before_files)
        self.assertEqual(snapshot_tree(repo / "new dir"), tree)
        self.assertEqual(head_commit(self.repo), self.base)

        checkout = self.tmp / "apply here"
        git(self.repo, "worktree", "add", "--detach", str(checkout), base)
        delta = diff_between(repo, base, tree)
        subprocess.run(["git", "apply", "-"], cwd=checkout, input=delta, check=True)
        self.assertEqual(files(checkout), before_files)

    def test_size_limit_counts_bytes_and_accepts_exact_limit(self):
        (self.repo / "new").write_bytes(b"fixture\0bytes")
        tree = snapshot_tree(self.repo)
        delta = diff_between(self.repo, self.base, tree)
        self.assertEqual(diff_between(self.repo, self.base, tree, len(delta)), delta)
        with self.assertRaises(PatchTooLarge):
            diff_between(self.repo, self.base, tree, len(delta) - 1)

    def test_temporary_index_stays_outside_checkout_and_is_cleaned_up(self):
        with patch.object(tempfile, "tempdir", str(self.repo)):
            before = set(self.tmp.iterdir())
            self.assertEqual(snapshot_tree(self.repo), git(self.repo, "rev-parse", "HEAD^{tree}"))
            self.assertEqual(set(self.tmp.iterdir()), before)

    def test_invalid_paths_and_revisions_report_git_errors(self):
        calls = [
            (diff_between, self.repo, "unknown-base", self.base),
            (diff_between, self.repo, self.base, "unknown-tree"),
        ]
        for directory in (self.tmp, self.tmp / "absent"):
            calls.extend([(head_commit, directory), (snapshot_tree, directory),
                          (diff_between, directory, self.base, self.base)])
        with patch.dict(os.environ, {"FAKE_ENV_MARKER": "private-fixture-value"}):
            for function, *args in calls:
                with self.subTest(function=function.__name__, args=args):
                    with self.assertRaisesRegex(GitError, r"\S") as error:
                        function(*args)
                    self.assertNotIn("private-fixture-value", str(error.exception))
