import tempfile
import unittest
from pathlib import Path

from support import SRC, make_git_repo  # noqa: F401

from agent_handoff.board import Board
from agent_handoff.errors import TransportError
from agent_handoff.workspace import WorkspaceOpener


class FakeOrca:
    """Replays the few `orca` calls the opener makes."""

    def __init__(self, repos=(), fail=None):
        self.repos = [{"path": p} for p in repos]
        self.calls = []
        self.fail = fail

    def call(self, *args, timeout_s=None):
        self.calls.append(args)
        if self.fail:
            raise TransportError("orca is not running", code=self.fail)
        if args[:2] == ("repo", "list"):
            return {"repos": self.repos}
        if args[:2] == ("repo", "add"):
            self.repos.append({"path": args[args.index("--path") + 1]})
            return {"repo": {}}
        if args[:2] == ("worktree", "activate"):
            return {"activated": True}
        raise AssertionError(f"unexpected call {args}")


class WorkspaceOpenerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.board = Board(self.tmp / "home")
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "proj")
        self.repo_id = self.board.create_task(self.repo, "card")["repo_id"]

    def usage(self):
        return [dict(r) for r in self.board.store.conn.execute("SELECT * FROM usage_events WHERE event = 'workspace_opened'")]

    def test_an_unknown_repo_is_added_and_then_opened(self):
        orca = FakeOrca()
        result = WorkspaceOpener(self.board, orca).ensure(self.repo_id)
        self.assertEqual(result["status"], "opened")
        self.assertEqual([c[:2] for c in orca.calls], [("repo", "list"), ("repo", "add"), ("worktree", "activate")])
        self.assertIn(f"path:{self.repo}", orca.calls[-1])

    def test_a_repo_orca_already_knows_is_only_opened(self):
        orca = FakeOrca(repos=[str(self.repo)])
        WorkspaceOpener(self.board, orca).ensure(self.repo_id)
        self.assertEqual([c[:2] for c in orca.calls], [("repo", "list"), ("worktree", "activate")])

    def test_the_second_call_for_the_same_repo_touches_nothing(self):
        orca = FakeOrca()
        opener = WorkspaceOpener(self.board, orca)
        opener.ensure(self.repo_id)
        orca.calls.clear()
        self.assertEqual(opener.ensure(self.repo_id)["status"], "already_open")
        self.assertEqual(orca.calls, [])
        self.assertEqual(len(self.usage()), 1)

    def test_an_unavailable_orca_is_reported_not_raised_and_retried_next_time(self):
        opener = WorkspaceOpener(self.board, FakeOrca(fail="orca_not_found"))
        result = opener.ensure(self.repo_id)
        self.assertEqual((result["status"], result["code"]), ("unavailable", "orca_not_found"))
        self.assertEqual(self.usage(), [])
        self.assertEqual(WorkspaceOpener(self.board, FakeOrca()).ensure(self.repo_id)["status"], "opened")

    def test_a_plain_folder_is_registered_as_a_folder_and_not_activated(self):
        folder = self.tmp / "notes"
        folder.mkdir()
        repo_id = self.board.create_task(folder, "folder card")["repo_id"]
        orca = FakeOrca()
        result = WorkspaceOpener(self.board, orca).ensure(repo_id)
        self.assertEqual(result["status"], "registered")
        self.assertEqual([c[:2] for c in orca.calls], [("repo", "list"), ("repo", "add")])
        self.assertIn("folder", orca.calls[1])

    def test_an_unknown_repo_id_or_missing_checkout_is_skipped(self):
        self.assertEqual(WorkspaceOpener(self.board, FakeOrca()).ensure("nope")["status"], "skipped")

    def test_opening_is_recorded_once_in_the_usage_log(self):
        WorkspaceOpener(self.board, FakeOrca()).ensure(self.repo_id)
        (event,) = self.usage()
        self.assertEqual((event["repo_id"], event["outcome"]), (self.repo_id, "opened"))


if __name__ == "__main__":
    unittest.main()


from threading import Event  # noqa: E402
from test_board_actions import ServiceCase  # noqa: E402


class CardCreationOpensWorkspaceTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.opened = []
        self.open_done = Event()

        def open_workspace(repo_id):
            self.opened.append(repo_id)
            self.open_done.set()
            return {"status": "opened", "repo_id": repo_id}

        self.service.workspace_opener = open_workspace

    def create(self, **extra):
        body = {"title": "card", "repo_path": str(self.repo_a), "event_id": f"e-{len(self.opened)}-{extra}", **extra}
        return self.result("POST", "/api/tasks", body)

    def test_creating_a_card_reports_opening_and_opens_the_workspace_of_its_repo(self):
        created = self.create()
        self.assertEqual(created["workspace"], {"status": "opening", "repo_id": created["repo_id"]})
        self.assertTrue(self.open_done.wait(2))
        self.assertEqual(self.opened, [created["repo_id"]])

    def test_open_workspace_false_skips_it(self):
        created = self.create(open_workspace=False)
        self.assertEqual(self.opened, [])
        self.assertNotIn("workspace", created)

    def test_a_failing_opener_never_fails_the_card(self):
        logged = Event()
        log = self.service._log

        def capture_failure(message):
            log(message)
            if "workspace open failed" in message:
                logged.set()

        def boom(repo_id):
            raise RuntimeError("orca exploded")

        self.service._log = capture_failure
        self.service.workspace_opener = boom
        created = self.create()
        self.assertEqual(created["workspace"]["status"], "opening")
        self.assertTrue(logged.wait(2))
        self.assertTrue(self.result("GET", f'/api/tasks/{created["task_id"]}')["task"])

    def test_without_an_opener_nothing_changes(self):
        self.service.workspace_opener = None
        self.assertNotIn("workspace", self.create())
