"""Tests for terminal targets carrying their resolved repository id (never a path)."""

from __future__ import annotations

import json
from pathlib import Path

from support import TempDirTestCase, add_worktree, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff.board import Board
from agent_handoff.orca_cli import OrcaCli, RunResult
from agent_handoff.service import AgentHandoffService, orca_targets_provider


def _terminal_row(handle: str, worktree_path: str, *, identity: str = "claude", title: str = "work") -> dict:
    return {
        "handle": handle,
        "agentIdentity": identity,
        "writable": True,
        "title": title,
        "worktreePath": worktree_path,
        "worktreeId": f"wt-{handle}",
        "executionHostId": "host-1",
        "incarnationId": "inc-1",
    }


def _fake_cli(rows: list[dict]) -> OrcaCli:
    payload = json.dumps({"ok": True, "result": {"terminals": rows}})

    def runner(_argv, _timeout):
        return RunResult(0, payload, "")

    return OrcaCli(binary="/fake/orca", runner=runner)


class TerminalTargetRepoTest(ServiceCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        self.repo_a = make_git_repo(self.tmp, "repo-a")
        self.repo_b = make_git_repo(self.tmp, "repo-b")
        self.outside = self.tmp / "unregistered-folder"
        self.outside.mkdir()
        self.sub_a = self.repo_a / "pkg" / "sub"
        self.sub_a.mkdir(parents=True)
        self.linked_a = add_worktree(self.repo_a, self.tmp / "wt-a", "feat-a")

        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a_id = self.seed.register_repo(self.repo_a)["repo_id"]
        # repo_b is deliberately not registered on the board

        self.rows = [
            _terminal_row("term-root", str(self.repo_a), identity="claude", title="Root session"),
            _terminal_row("term-sub", str(self.sub_a), identity="codex", title="Subdir session"),
            _terminal_row("term-wt", str(self.linked_a), identity="claude", title="Linked worktree"),
            _terminal_row("term-unreg-git", str(self.repo_b), identity="codex", title="Other repo"),
            _terminal_row("term-outside", str(self.outside), identity="claude", title="Outside folder"),
            _terminal_row("term-nopath", "", identity="codex", title="No path"),
        ]

        service_ref: list[AgentHandoffService] = []
        self.service = AgentHandoffService(
            self.home,
            targets_provider=orca_targets_provider(
                repo_for_path=lambda p: service_ref[0].repo_id_for_path(p),
                cli=_fake_cli(self.rows),
            ),
        )
        service_ref.append(self.service)
        self.service.start()
        self.addCleanup(self.service.stop)
        self.token = self.service.user_token

    def test_terminal_inside_registered_checkout_carries_repo_id(self):
        data = self.result("GET", "/api/targets")
        by_ref = {item["session_ref"]: item for item in data["targets"]}
        self.assertEqual(by_ref["term-root"]["repo_id"], self.repo_a_id)
        self.assertEqual(by_ref["term-sub"]["repo_id"], self.repo_a_id)
        self.assertEqual(by_ref["term-wt"]["repo_id"], self.repo_a_id)

    def test_terminal_outside_registered_checkouts_leaves_repo_id_out(self):
        data = self.result("GET", "/api/targets")
        by_ref = {item["session_ref"]: item for item in data["targets"]}
        for handle in ("term-unreg-git", "term-outside", "term-nopath"):
            self.assertNotIn("repo_id", by_ref[handle])

    def test_no_filesystem_path_appears_in_targets_payload(self):
        data = self.result("GET", "/api/targets")
        raw = json.dumps(data)
        for forbidden in (
            str(self.tmp),
            str(self.repo_a),
            str(self.sub_a),
            str(self.linked_a),
            str(self.repo_b),
            str(self.outside),
            "worktreePath",
        ):
            self.assertNotIn(forbidden, raw)
