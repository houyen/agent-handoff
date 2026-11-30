import shutil

from support import TempDirTestCase, add_worktree, git, make_git_repo

from agent_handoff import repos
from agent_handoff.store import Store


class RepoIdentityTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.home)
        self.addCleanup(self.store.close)

    def test_two_repos_with_the_same_folder_name_get_different_ids(self):
        first = make_git_repo(self.tmp / "one", "book")
        second = make_git_repo(self.tmp / "two", "book")
        a = repos.resolve_repo(self.store, first)
        b = repos.resolve_repo(self.store, second)
        self.assertNotEqual(a.repo_id, b.repo_id)
        self.assertEqual(a.display_name, b.display_name)

    def test_linked_worktrees_share_one_repo_id_but_have_their_own_checkout(self):
        repo = make_git_repo(self.tmp, "book")
        worktree = add_worktree(repo, self.tmp / "book-chapter3", "chapter-3")
        main_ref = repos.resolve_repo(self.store, repo)
        linked_ref = repos.resolve_repo(self.store, worktree)
        self.assertEqual(main_ref.repo_id, linked_ref.repo_id)
        self.assertNotEqual(main_ref.checkout_path, linked_ref.checkout_path)
        count = self.store.conn.execute("SELECT COUNT(*) FROM checkouts").fetchone()[0]
        self.assertEqual(count, 2)

    def test_repo_without_any_commit_still_gets_an_id(self):
        repo = make_git_repo(self.tmp, "fresh", commit=False)
        ref = repos.resolve_repo(self.store, repo)
        self.assertEqual(ref.kind, "git")
        self.assertTrue(ref.repo_id)

    def test_resolving_twice_returns_the_same_id(self):
        repo = make_git_repo(self.tmp, "book")
        self.assertEqual(
            repos.resolve_repo(self.store, repo).repo_id,
            repos.resolve_repo(self.store, repo / "README.md").repo_id,
        )

    def test_marker_lives_inside_git_and_never_shows_up_in_status(self):
        repo = make_git_repo(self.tmp, "book")
        repos.resolve_repo(self.store, repo)
        self.assertTrue((repo / ".git" / repos.MARKER_NAME).is_file())
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_deleted_marker_is_restored_from_the_database(self):
        repo = make_git_repo(self.tmp, "book")
        before = repos.resolve_repo(self.store, repo)
        (repo / ".git" / repos.MARKER_NAME).unlink()
        after = repos.resolve_repo(self.store, repo)
        self.assertEqual(before.repo_id, after.repo_id)
        self.assertTrue((repo / ".git" / repos.MARKER_NAME).is_file())

    def test_conflicting_marker_is_reported_not_silently_accepted(self):
        repo = make_git_repo(self.tmp, "book")
        repos.resolve_repo(self.store, repo)
        (repo / ".git" / repos.MARKER_NAME).write_text("some-other-id\n", encoding="utf-8")
        with self.assertRaises(repos.RepoIdentityConflict):
            repos.resolve_repo(self.store, repo)

    def test_plain_folder_gets_a_stable_id_distinct_from_git_repos(self):
        folder = self.tmp / "loose-data"
        folder.mkdir()
        repo = make_git_repo(self.tmp, "book")
        first = repos.resolve_repo(self.store, folder)
        again = repos.resolve_repo(self.store, folder)
        self.assertEqual(first.kind, "folder")
        self.assertEqual(first.repo_id, again.repo_id)
        self.assertNotEqual(first.repo_id, repos.resolve_repo(self.store, repo).repo_id)

    def test_finding_the_checkout_that_contains_a_file_uses_the_longest_match(self):
        repo = make_git_repo(self.tmp, "book")
        worktree = add_worktree(repo, repo / "nested-worktree", "nested")
        repos.resolve_repo(self.store, repo)
        linked = repos.resolve_repo(self.store, worktree)
        target = worktree / "data.csv"
        target.write_text("a,b\n", encoding="utf-8")
        repo_id, relpath = repos.find_checkout_containing(self.store, target)
        self.assertEqual(repo_id, linked.repo_id)
        self.assertEqual(relpath, "data.csv")
        shutil.rmtree(worktree, ignore_errors=True)
