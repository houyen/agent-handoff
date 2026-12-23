"""Orchestration commands always name the terminal they come from, and never go out without one. Fake data only."""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from support import TempDirTestCase

from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli, RunResult
from agent_handoff.sender_terminal import SenderTerminal


class Recorder:
    """A fake orca: records argv and answers from a table keyed by the first two words."""

    def __init__(self, answers: dict | None = None):
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, argv: list[str], timeout_s: float) -> RunResult:
        self.calls.append(argv)
        key = " ".join(argv[1:3])
        result = self.answers.get(key, {})
        if callable(result):
            result = result(argv)
        return RunResult(0, json.dumps({"ok": True, "result": result}), "")


class OrcaCliSenderTest(unittest.TestCase):
    def test_sender_handle_is_added_to_commands_that_take_from(self):
        runner = Recorder()
        cli = OrcaCli(binary="/fake/orca", runner=runner, sender=lambda: "term_board")
        for command in ("run-create", "task-list", "worker-start", "dispatch-show", "reply", "send"):
            cli.call("orchestration", command, "--run", "run_1")
            argv = runner.calls[-1]
            self.assertEqual(argv[argv.index("--from") + 1], "term_board", command)

    def test_commands_without_from_are_left_alone(self):
        runner = Recorder()
        cli = OrcaCli(binary="/fake/orca", runner=runner, sender=lambda: "term_board")
        for args in (("orchestration", "worker-show", "--dispatch", "d1"), ("orchestration", "worker-release"),
                     ("orchestration", "inbox", "--run", "run_1", "--full"), ("terminal", "list")):
            cli.call(*args)
            self.assertNotIn("--from", runner.calls[-1])

    def test_an_explicit_from_is_kept(self):
        runner = Recorder()
        cli = OrcaCli(binary="/fake/orca", runner=runner, sender=lambda: "term_board")
        cli.call("orchestration", "task-list", "--from", "term_mine")
        argv = runner.calls[-1]
        self.assertEqual(argv.count("--from"), 1)
        self.assertEqual(argv[argv.index("--from") + 1], "term_mine")

    def test_the_board_terminal_wins_over_the_calling_terminal(self):
        runner = Recorder()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_user_session"}):
            cli = OrcaCli(binary="/fake/orca", runner=runner, sender=lambda: "term_board", require_sender=True)
            cli.call("orchestration", "run-create", "--objective", "x")
        argv = runner.calls[-1]
        self.assertEqual(argv[argv.index("--from") + 1], "term_board")

    def test_without_a_board_terminal_the_calling_terminal_is_used(self):
        runner = Recorder()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_here"}):
            OrcaCli(binary="/fake/orca", runner=runner, require_sender=True).call("orchestration", "task-list")
        argv = runner.calls[-1]
        self.assertEqual(argv[argv.index("--from") + 1], "term_here")

    def test_no_known_sender_refuses_before_calling_orca(self):
        runner = Recorder()
        env = {k: v for k, v in os.environ.items() if k != "ORCA_TERMINAL_HANDLE"}
        with mock.patch.dict(os.environ, env, clear=True):
            for sender in (None, lambda: None):
                cli = OrcaCli(binary="/fake/orca", runner=runner, sender=sender, require_sender=True)
                with self.assertRaises(TransportError) as caught:
                    cli.call("orchestration", "worker-start", "--run", "run_1")
                self.assertEqual(caught.exception.code, "no_sender_terminal")
        self.assertEqual(runner.calls, [])

    def test_the_real_host_requires_a_sender_by_default(self):
        self.assertTrue(OrcaCli(binary="/fake/orca")._require_sender)
        self.assertFalse(OrcaCli(binary="/fake/orca", runner=Recorder())._require_sender)


class SenderTerminalTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True)
        # The suite itself may run inside an Orca terminal; these cases are about a service that does not.
        outside = mock.patch.dict(os.environ)
        outside.start()
        self.addCleanup(outside.stop)
        os.environ.pop("ORCA_TERMINAL_HANDLE", None)
        self.live: list[dict] = []
        self.created = 0

        def create(argv):
            self.created += 1
            handle = f"term_new{self.created}"
            self.live.append({"handle": handle, "connected": True, "title": argv[argv.index("--title") + 1]})
            return {"terminal": {"handle": handle}}

        self.runner = Recorder({"terminal list": lambda argv: {"terminals": list(self.live)},
                                "terminal create": create})
        self.cli = OrcaCli(binary="/fake/orca", runner=self.runner)
        self.worktree = "/work/repo"

    def make(self) -> SenderTerminal:
        return SenderTerminal(self.cli, self.home / "sender.json", default_worktree=lambda: self.worktree)

    def test_creates_one_terminal_and_reuses_it(self):
        first = self.make().handle()
        second = self.make().handle()  # a new process reads the stored handle
        self.assertEqual(first, "term_new1")
        self.assertEqual(second, "term_new1")
        self.assertEqual(self.created, 1)
        create = next(argv for argv in self.runner.calls if argv[1:3] == ["terminal", "create"])
        self.assertEqual(create[create.index("--worktree") + 1], "path:/work/repo")
        command = create[create.index("--command") + 1]
        self.assertIn("cat >/dev/null", command)  # messages Orca types into the terminal are swallowed
        self.assertNotIn("--from", create)

    def test_a_closed_terminal_is_replaced(self):
        sender = self.make()
        self.assertEqual(sender.handle(), "term_new1")
        self.live.clear()  # the user closed it, or Orca restarted
        self.assertEqual(sender.handle(), "term_new2")

    def test_a_disconnected_terminal_is_replaced(self):
        sender = self.make()
        sender.handle()
        self.live[0]["connected"] = False
        self.assertEqual(sender.handle(), "term_new2")

    def test_no_worktree_means_no_terminal(self):
        self.worktree = None
        self.assertIsNone(self.make().handle())
        self.assertEqual(self.created, 0)

    def test_orca_errors_mean_no_terminal(self):
        def broken(argv, timeout_s):
            return RunResult(1, json.dumps({"ok": False, "error": {"code": "orca_down", "message": "x"}}), "")

        sender = SenderTerminal(OrcaCli(binary="/fake/orca", runner=broken), self.home / "sender.json",
                                default_worktree=lambda: self.worktree)
        self.assertIsNone(sender.handle())

    def test_inside_an_orca_terminal_that_terminal_is_the_sender(self):
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_here"}):
            sender = self.make()
            cli = OrcaCli(binary="/fake/orca", runner=self.runner, sender=sender.handle, require_sender=True)
            cli.call("orchestration", "run-create", "--objective", "x")
        self.assertEqual(len(self.runner.calls), 1)  # nothing listed, nothing opened
        argv = self.runner.calls[0]
        self.assertEqual(argv[argv.index("--from") + 1], "term_here")
        self.assertFalse((self.home / "sender.json").exists())

    def test_inside_an_orca_terminal_the_remembered_handle_is_kept_for_the_other_service(self):
        self.assertEqual(self.make().handle(), "term_new1")
        before = (self.home / "sender.json").read_bytes()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_here"}):
            self.assertEqual(self.make().handle(), "term_here")
        self.assertEqual((self.home / "sender.json").read_bytes(), before)
        self.assertEqual(self.make().handle(), "term_new1")
        self.assertEqual(self.created, 1)

    def test_a_blank_terminal_variable_counts_as_outside_orca(self):
        for blank in ("", "  "):
            with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": blank}):
                self.assertEqual(self.make().handle(), "term_new1")

    def test_wired_into_the_cli_it_names_the_board_terminal(self):
        sender = self.make()
        cli = OrcaCli(binary="/fake/orca", runner=self.runner, sender=sender.handle, require_sender=True)
        cli.call("orchestration", "run-create", "--objective", "x")
        argv = self.runner.calls[-1]
        self.assertEqual(argv[argv.index("--from") + 1], "term_new1")


class KnownCheckoutTest(TempDirTestCase):
    def test_first_existing_checkout_is_used(self):
        from support import make_git_repo

        from agent_handoff.board import Board
        from agent_handoff.cli import _known_checkout

        gone = make_git_repo(self.tmp, "gone")
        kept = make_git_repo(self.tmp, "kept")
        board = Board(self.home)
        self.addCleanup(board.close)
        self.assertIsNone(_known_checkout(board.store.db_path))
        board.create_task(gone, "first")
        board.create_task(kept, "second")
        import shutil
        shutil.rmtree(gone)
        self.assertEqual(_known_checkout(board.store.db_path), str(kept))


if __name__ == "__main__":
    unittest.main()
