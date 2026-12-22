from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from orchestration_fake import FakeOrchestration
from test_board_actions import ServiceCase
from support import TempDirTestCase, make_git_repo

from agent_handoff import attempt_worktrees as store
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService
from agent_handoff.worktree_manager import WorktreeManager


class IsolatedBase(base.DispatchBase):
    def setUp(self):
        super().setUp()
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        cli = OrcaCli(binary="/fake/orca", runner=self.orca)
        self.transport = OrcaWorkerTransport(cli, registry, namespace="ns")
        self.manager = WorktreeManager(self.board, cli, "ns")
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": self.transport}, worker_id="w1",
                                     worktrees=self.manager)
        self.target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated:{self.repo}"}

    def send(self) -> dict:
        intent = self.board.submit_intent(task_id=self.task, step_id=self.step, target=self.target)
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]


class IsolatedDispatchTest(IsolatedBase):
    def test_the_worker_is_started_inside_a_fresh_worktree_of_the_repo(self):
        attempt = self.send()
        self.assertEqual(attempt["state"], "accepted")
        row = store.get(self.board.store.conn, attempt["attempt_id"])
        argv = self.orca.start_calls()[0]
        self.assertEqual(argv[argv.index("--worktree") + 1], f"path:{row['path']}")
        self.assertNotEqual(row["path"], str(self.repo))

    def test_the_view_shows_the_working_copy_without_its_absolute_path(self):
        attempt = self.send()
        shown = self.board.get_attempt(attempt["attempt_id"])["worktree"]
        self.assertEqual(shown["state"], "created")
        self.assertFalse(shown["can_remove"])
        self.assertNotIn("path", shown)
        self.assertNotIn(str(self.tmp), str(shown))

    def test_without_a_manager_the_attempt_fails_cleanly_and_nothing_is_started(self):
        plain = Dispatcher(self.board, {"orca-orchestration": self.transport}, worker_id="w2")
        intent = self.board.submit_intent(task_id=self.task, step_id=self.step, target=self.target)
        plain.run_once()
        attempt = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["events"][-1]["evidence"]["code"], "isolation_unavailable")
        self.assertEqual(self.orca.start_calls(), [])
        self.assertEqual(self.orca.worktrees, [])

    def test_a_missing_repository_fails_the_attempt_and_starts_nothing(self):
        self.target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated:{self.tmp / 'nope'}"}
        attempt = self.send()
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["events"][-1]["evidence"]["code"], "worktree_repo_missing")
        self.assertEqual(self.orca.start_calls(), [])

    def test_two_attempts_on_two_steps_get_separate_worktrees(self):
        second = self.board.add_step(self.task, "other part", "implementer")["step_id"]
        one = self.send()
        intent = self.board.submit_intent(task_id=self.task, step_id=second, target=self.target)
        self.dispatcher.run_once()
        two = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        paths = {store.get(self.board.store.conn, a["attempt_id"])["path"] for a in (one, two)}
        self.assertEqual(len(paths), 2)
        self.assertEqual(len(self.orca.worktrees), 2)

    def test_the_whole_life_of_a_working_copy(self):
        attempt = self.send()
        row = store.get(self.board.store.conn, attempt["attempt_id"])
        (Path(row["path"]) / "feature.py").write_text("print('hi')\n", encoding="utf-8")
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.dispatcher.collect_completions()
        self.assertEqual(self.board.get_attempt(attempt["attempt_id"])["state"], "succeeded")
        removed = self.dispatcher.manage_worktrees()  # single-step card is done: saved, then removed
        self.assertEqual([r["attempt_id"] for r in removed], [attempt["attempt_id"]])
        self.assertFalse(Path(row["path"]).exists())
        shown = self.board.get_attempt(attempt["attempt_id"])["worktree"]
        self.assertEqual((shown["state"], shown["can_remove"]), ("removed", False))
        patch = Path(self.board.open_artifact(shown["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"feature.py", patch)  # what the agent wrote survives the removal, on the card


class QuietHostTest(IsolatedBase):
    """The board does not pull the terminal out from under a worker that is still finishing."""

    def test_the_worktree_is_removed_only_once_the_host_shows_the_worker_quiet(self):
        attempt = self.send()
        dispatch_id = next(iter(self.orca.dispatches))
        self.board.complete_attempt(attempt["attempt_id"], "succeeded", {"via": "cli"})  # agent reported to the board
        self.orca.set_state(dispatch_id, "ready")
        self.orca.set_activity(dispatch_id, "working")  # ...but the worker is still wrapping up
        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertEqual(store.get(self.board.store.conn, attempt["attempt_id"])["state"], "captured")  # saved already
        self.orca.set_activity(dispatch_id, "idle")
        self.assertEqual(len(self.dispatcher.manage_worktrees()), 1)
        self.assertEqual(self.orca.worktrees, [])

    def test_a_settled_worker_does_not_need_to_be_idle(self):
        attempt = self.send()
        dispatch_id = next(iter(self.orca.dispatches))
        self.board.complete_attempt(attempt["attempt_id"], "succeeded", {"via": "cli"})
        self.orca.set_state(dispatch_id, "succeeded")
        self.assertEqual(len(self.dispatcher.manage_worktrees()), 1)


class WorkingTreeDispatchTest(IsolatedBase):
    def test_the_wt_form_gives_the_agent_the_uncommitted_files_and_the_plain_form_does_not(self):
        (self.repo / "draft.txt").write_text("uncommitted\n", encoding="utf-8")
        second = self.board.add_step(self.task, "other part", "implementer")["step_id"]
        self.target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated-wt:{self.repo}"}
        with_wt = self.send()
        self.target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated:{self.repo}"}
        intent = self.board.submit_intent(task_id=self.task, step_id=second, target=self.target)
        self.dispatcher.run_once()
        plain = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        rows = {a["attempt_id"]: store.get(self.board.store.conn, a["attempt_id"]) for a in (with_wt, plain)}
        self.assertTrue((Path(rows[with_wt["attempt_id"]]["path"]) / "draft.txt").exists())
        self.assertFalse((Path(rows[plain["attempt_id"]]["path"]) / "draft.txt").exists())
        self.assertEqual(rows[with_wt["attempt_id"]]["base_mode"], "working_tree")


class WorktreeApiTest(ServiceCase):
    """The user's button: HTTP in, the same guarded removal out."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        cli = OrcaCli(binary="/fake/orca", runner=self.orca)
        transport = OrcaWorkerTransport(cli, registry, namespace="ns")
        self.logs = []
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(
                board, {"orca-orchestration": transport}, worker_id="svc",
                worktrees=WorktreeManager(board, cli, "ns")),
            log=self.logs.append,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token

    def attempt_in_a_worktree(self, outcome=None):
        task = self.seed.create_task(self.repo_a, "BOOK-9")["task_id"]
        step = self.seed.add_step(task, "write it", "implementer")["step_id"]
        self.seed.add_step(task, "second step keeps the card open", "implementer")
        self.seed.submit_intent(task_id=task, step_id=step,
                                target={"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated:{self.repo_a}"})
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["attempt_id"]
        if outcome:
            self.seed.complete_attempt(attempt, outcome, {"via": "test"})
            self.service.collect_now()
        return task, attempt

    def shown(self, task):
        return self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["worktree"]

    def test_the_card_offers_removal_only_after_the_changes_are_saved(self):
        task, attempt = self.attempt_in_a_worktree()
        self.assertEqual(self.shown(task)["can_remove"], False)
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/worktree/remove", {}, status=400), "worktree_not_removable")
        self.seed.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.service.collect_now()
        self.assertEqual((self.shown(task)["state"], self.shown(task)["can_remove"]), ("captured", True))

    def test_pressing_remove_removes_it_and_a_second_press_is_harmless(self):
        task, attempt = self.attempt_in_a_worktree("succeeded")
        path = Path(self.orca.worktrees[0]["path"])
        self.assertEqual(self.result("POST", f"/api/attempts/{attempt}/worktree/remove", {})["state"], "removed")
        self.assertFalse(path.exists())
        self.assertEqual(self.result("POST", f"/api/attempts/{attempt}/worktree/remove", {})["state"], "removed")
        self.assertEqual(self.shown(task)["state"], "removed")

    def test_work_added_after_the_save_is_saved_again_and_the_press_is_refused_once(self):
        task, attempt = self.attempt_in_a_worktree("succeeded")
        path = Path(self.orca.worktrees[0]["path"])
        (path / "late.txt").write_text("late\n", encoding="utf-8")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/worktree/remove", {}, status=400), "worktree_changed")
        self.assertTrue(path.exists())
        self.assertEqual(self.result("POST", f"/api/attempts/{attempt}/worktree/remove", {})["state"], "removed")

    def test_unknown_attempts_and_non_user_tokens_are_refused(self):
        task, attempt = self.attempt_in_a_worktree("succeeded")
        self.assertEqual(self.error_code("POST", "/api/attempts/AT-999/worktree/remove", {}, status=404), "not_found")
        token = self.seed.issue_capability(task, "comment", label="codex-worker")
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/worktree/remove", {}, token=token, status=403), "forbidden")


class StepDoneRemovalTest(IsolatedBase):
    """A working copy stays while its card is open (F12) and goes once the card is done."""

    def setUp(self):
        super().setUp()
        # keeps the card open after the first step
        self.review = self.board.add_step(self.task, "look at it", "user")["step_id"]

    def finish(self, attempt):
        dispatch_id = next(iter(self.orca.dispatches))
        self.board.complete_attempt(attempt["attempt_id"], "succeeded", {"via": "cli"})
        self.orca.set_state(dispatch_id, "succeeded")

    def test_the_copy_stays_while_the_card_is_open_and_leaves_once_it_is_done(self):
        # F12: the coordinator and the verifier still work in the copy after its own step is done.
        attempt = self.send()
        row = store.get(self.board.store.conn, attempt["attempt_id"])
        (Path(row["path"]) / "feature.py").write_text("print('hi')\n", encoding="utf-8")
        self.finish(attempt)
        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        self.assertTrue(Path(row["path"]).is_dir())
        self.assertEqual(store.get(self.board.store.conn, attempt["attempt_id"])["state"], "captured")
        self.board.complete_user_step(self.task, self.review)
        removed = self.dispatcher.manage_worktrees()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt["attempt_id"]])
        self.assertFalse(Path(row["path"]).exists())
        shown = self.board.get_attempt(attempt["attempt_id"])["worktree"]
        self.assertIn(b"feature.py", Path(self.board.open_artifact(shown["diff_artifact_id"])["path"]).read_bytes())

    def test_a_copy_the_user_asked_to_keep_is_never_removed(self):
        attempt = self.send()
        self.board.request_keep_open(attempt["attempt_id"])
        self.finish(attempt)
        self.assertEqual(self.dispatcher.manage_worktrees(), [])
        self.assertEqual(len(self.orca.worktrees), 1)

    def test_a_step_that_failed_keeps_its_copy(self):
        attempt = self.send()
        self.board.complete_attempt(attempt["attempt_id"], "failed", {"via": "cli"})
        self.assertEqual(self.dispatcher.manage_worktrees(), [])
