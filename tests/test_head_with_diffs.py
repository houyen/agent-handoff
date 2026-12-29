"""Tests for the head_with_diffs worktree isolation mode (`<profile>@isolated-diff:<repo>`)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from orchestration_fake import FakeOrchestration
from support import SRC, TempDirTestCase, git, make_git_repo
from test_board_actions import ServiceCase
from test_isolated_dispatch import IsolatedBase, WorktreeApiTest as _WorktreeApiTest

import agent_handoff.store as st
from agent_handoff import board_signin
from agent_handoff import attempt_worktrees as wt_store
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import ISOLATION_SELECTORS, AgentHandoffService, profile_targets
from agent_handoff.store import SCHEMA_VERSION, Store
from agent_handoff.worktree_git import diff_between, head_commit, snapshot_tree
from agent_handoff.worktree_manager import Isolation, WorktreeManager, parse_isolated


def _make_patch(repo: Path, edits: dict[str, str]) -> bytes:
    """Create a unified git diff against `repo`'s current HEAD without modifying `repo`."""
    clone = repo.parent / f"{repo.name}-patch-{abs(hash(tuple(sorted(edits.items())))) % 100000}"
    if clone.exists():
        subprocess.run(["rm", "-rf", str(clone)], check=True)
    git(repo.parent, "clone", "-q", str(repo), str(clone))
    base_sha = head_commit(clone)
    for rel, content in edits.items():
        target = clone / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    tree = snapshot_tree(clone)
    patch = diff_between(clone, base_sha, tree)
    subprocess.run(["rm", "-rf", str(clone)], check=True)
    return patch


def _make_sequential_patches(repo: Path, steps: list[dict[str, str]]) -> list[bytes]:
    """Create a sequence of patches where each patch builds on top of the previous ones."""
    clone = repo.parent / f"{repo.name}-seq-{len(steps)}"
    if clone.exists():
        subprocess.run(["rm", "-rf", str(clone)], check=True)
    git(repo.parent, "clone", "-q", str(repo), str(clone))
    git(clone, "config", "user.email", "test@example.invalid")
    git(clone, "config", "user.name", "Test")
    patches: list[bytes] = []
    for idx, edits in enumerate(steps, start=1):
        base_sha = head_commit(clone)
        for rel, content in edits.items():
            target = clone / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        tree = snapshot_tree(clone)
        patches.append(diff_between(clone, base_sha, tree))
        git(clone, "add", "--all")
        git(clone, "commit", "-q", "-m", f"step {idx}")
    subprocess.run(["rm", "-rf", str(clone)], check=True)
    return patches


class SelectorRoundTripTest(ServiceCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))
        self.orca = FakeOrchestration()
        transport = OrcaWorkerTransport(OrcaCli(binary="/fake/orca", runner=self.orca), registry, namespace="ns")
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(board, {"orca-orchestration": transport}, worker_id="svc"),
            targets_provider=lambda: {"available": True, "note": "", "targets": profile_targets(registry)},
            agent_registry=registry,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token
        self.task = self.seed.create_task(self.repo_a, "BOOK-DIFF")["task_id"]
        self.step = self.seed.add_step(self.task, "verify", "verifier")["step_id"]
        self.checkout = self.seed.repo_checkout_path(self.task)

    def test_selector_parse_round_trip(self):
        self.assertEqual(ISOLATION_SELECTORS["head_with_diffs"], "isolated-diff:")
        selector = f"codex-main@{ISOLATION_SELECTORS['head_with_diffs']}{self.checkout}"
        self.assertEqual(parse_isolated(selector), Isolation("codex-main", self.checkout, "head_with_diffs"))
        self.assertIsNone(parse_isolated("codex-main@isolated-diff:"))

    def add_diff(self) -> None:
        patch = self.tmp / "change.diff"
        patch.write_bytes(_make_patch(self.repo_a, {"new.txt": "hello\n"}))
        self.seed.add_artifact(self.task, patch, "diff")

    def test_http_dispatch_without_a_diff_is_refused_before_anything_is_saved(self):
        body = {"text": "verify it", "step_id": self.step, "event_id": "ev-none",
                "target": {"adapter": "orca-orchestration", "session_ref": "codex-main", "isolation": "head_with_diffs"}}
        status, _, data = self.request("POST", f"/api/tasks/{self.task}/dispatch", body)
        error = json.loads(data)["error"]
        self.assertEqual((status, error["code"]), (400, "no_diff_inputs"))
        self.assertIn("--input", error["message"])
        self.assertEqual((self.counts()["attempts"], self.counts()["decisions"]), (0, 0))

    def test_http_dispatch_builds_isolated_diff_selector(self):
        self.add_diff()
        body = {
            "text": "verify it",
            "step_id": self.step,
            "event_id": "ev-hwd",
            "target": {"adapter": "orca-orchestration", "session_ref": "codex-main", "isolation": "head_with_diffs"},
        }
        self.result("POST", f"/api/tasks/{self.task}/dispatch", body)
        shown = self.result("GET", f"/api/tasks/{self.task}")
        session_ref = shown["steps"][0]["intent"]["attempts"][-1]["target"]["session_ref"]
        self.assertEqual(session_ref, f"codex-main@isolated-diff:{self.checkout}")
        self.assertEqual(parse_isolated(session_ref), Isolation("codex-main", self.checkout, "head_with_diffs"))


class HeadWithDiffsManagerTest(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        self.manager = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1")

    def new_attempt(self) -> str:
        intent = self.board.submit_intent(task_id=self.task, step_id=self.step, target=base.TARGET)
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]

    def test_single_diff_applies_and_base_snapshot_excludes_it_from_captured_diff(self):
        patch = _make_patch(self.repo, {"feature.py": "x = 1\n", "README.md": "fixture\nimplemented\n"})
        head_before = head_commit(self.repo)
        attempt = self.new_attempt()

        row = self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[patch])
        wt_path = Path(row["path"])
        self.assertEqual(row["base_mode"], "head_with_diffs")
        self.assertNotEqual(row["base_commit"], head_before)
        self.assertEqual((wt_path / "feature.py").read_text(), "x = 1\n")
        self.assertEqual((wt_path / "README.md").read_text(), "fixture\nimplemented\n")
        # Main repo is untouched.
        self.assertFalse((self.repo / "feature.py").exists())
        self.assertEqual((self.repo / "README.md").read_text(), "fixture\n")

        # Capturing with no further edits saves no diff artifact.
        saved_clean = self.manager.capture(attempt)
        self.assertIsNone(saved_clean["diff_artifact_id"])

        # Only the agent's further edit appears in the captured diff.
        (wt_path / "feature.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        (wt_path / "verify_note.txt").write_text("checked\n", encoding="utf-8")
        saved = self.manager.capture(attempt)
        self.assertIsNotNone(saved["diff_artifact_id"])
        captured = Path(self.board.open_artifact(saved["diff_artifact_id"])["path"]).read_bytes()
        self.assertIn(b"+y = 2", captured)
        self.assertIn(b"verify_note.txt", captured)
        self.assertNotIn(b"+implemented", captured)

        # Removing the worktree also deletes its unmerged base snapshot branch.
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.manager.remove(attempt)
        self.assertEqual(self.orca.worktrees, [])
        self.assertNotIn(wt_path.name, git(self.repo, "branch", "--list"))

    def test_two_diffs_apply_in_order(self):
        p1, p2 = _make_sequential_patches(
            self.repo,
            [
                {"app.py": "line1\n"},
                {"app.py": "line1\nline2\n", "extra.txt": "second\n"},
            ],
        )
        p1_file = self.tmp / "first.diff"
        p2_file = self.tmp / "second.diff"
        p1_file.write_bytes(p1)
        p2_file.write_bytes(p2)

        attempt = self.new_attempt()
        row = self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[p1_file, p2_file])
        wt_path = Path(row["path"])
        self.assertEqual((wt_path / "app.py").read_text(), "line1\nline2\n")
        self.assertEqual((wt_path / "extra.txt").read_text(), "second\n")

        # Capturing before edits yields empty diff.
        saved = self.manager.capture(attempt)
        self.assertIsNone(saved["diff_artifact_id"])

    def test_diff_that_does_not_apply_raises_and_removes_half_made_worktree(self):
        bad_patch = (
            b"diff --git a/README.md b/README.md\n"
            b"--- a/README.md\n"
            b"+++ b/README.md\n"
            b"@@ -1 +1 @@\n"
            b"-does not match anything\n"
            b"+replacement\n"
        )
        attempt = self.new_attempt()
        with self.assertRaises(TransportError) as raised:
            self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[bad_patch])
        self.assertEqual(raised.exception.code, "diff_does_not_apply")
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(list(self.orca.workspaces.iterdir()), [])
        self.assertIsNone(wt_store.get(self.board.store.conn, attempt))
        self.assertNotIn("fake/", git(self.repo, "branch", "--list"))

    def test_second_diff_failing_cleans_up_worktree_and_branch(self):
        good_patch = _make_patch(self.repo, {"added.txt": "hello\n"})
        bad_patch = (
            b"diff --git a/README.md b/README.md\n"
            b"--- a/README.md\n"
            b"+++ b/README.md\n"
            b"@@ -1 +1 @@\n"
            b"-wrong context\n"
            b"+new\n"
        )
        attempt = self.new_attempt()
        with self.assertRaises(TransportError) as raised:
            self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[good_patch, bad_patch])
        self.assertEqual(raised.exception.code, "diff_does_not_apply")
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(list(self.orca.workspaces.iterdir()), [])
        self.assertIsNone(wt_store.get(self.board.store.conn, attempt))
        self.assertNotIn("fake/", git(self.repo, "branch", "--list"))

    def test_crash_recovery_after_diff_commit_reuses_snapshot_commit(self):
        patch = _make_patch(self.repo, {"feature.py": "v = 1\n"})
        attempt = self.new_attempt()
        first = self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[patch])
        self.board.store.conn.execute("DELETE FROM attempt_worktrees")
        recovered = self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[patch])
        self.assertEqual(len(self.orca.worktrees), 1)
        self.assertEqual((recovered["base_mode"], recovered["base_commit"]), ("head_with_diffs", first["base_commit"]))

    def test_no_diff_inputs_raises_before_creating_worktree(self):
        attempt = self.new_attempt()
        with self.assertRaises(TransportError) as raised:
            self.manager.prepare(attempt, str(self.repo), "head_with_diffs", diffs=[])
        self.assertEqual(raised.exception.code, "no_diff_inputs")
        self.assertEqual(self.orca.worktrees, [])
        self.assertIsNone(wt_store.get(self.board.store.conn, attempt))


class HeadWithDiffsDispatchTest(IsolatedBase):
    def _add_artifact(self, name: str, kind: str, content: bytes) -> dict:
        src = self.tmp / name
        src.write_bytes(content)
        res = self.board.add_artifact(self.task, src, kind, name=name, created_by="board")
        return {"artifact_id": res["artifact_id"], "version": res["version"]}

    def _capture(self, mode):
        self.target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@{mode}:{self.repo}"}
        attempt = self.send()["attempt_id"]
        row = wt_store.get(self.board.store.conn, attempt)
        Path(row["path"], "README.md").write_text("implemented\n")
        self.board.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        saved = self.manager.capture(attempt)
        ref = {"artifact_id": saved["diff_artifact_id"], "version": 1}
        return attempt, row["base_commit"], ref

    def _verify(self, refs):
        step = self.board.add_step(self.task, "check result", "verifier")["step_id"]
        intent = self.board.submit_intent(
            task_id=self.task, step_id=step, inputs=refs,
            target={"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated-diff:{self.repo}"},
        )
        self.dispatcher.run_once()
        return self.board.get_intent(intent["intent_key"])["attempts"][-1]

    def test_head_moved_in_same_lines_uses_captured_base(self):
        _, base, ref = self._capture("isolated")
        self.repo.joinpath("README.md").write_text("HEAD moved\n")
        git(self.repo, "commit", "-qam", "move HEAD")
        branches = git(self.repo, "branch", "--list").splitlines()
        attempt = self._verify([ref])
        self.assertEqual(attempt["state"], "accepted")
        self.assertEqual(attempt["worktree"]["diff_base_commit"], base)
        self.assertEqual(len(git(self.repo, "branch", "--list").splitlines()), len(branches) + 1)
        row = wt_store.get(self.board.store.conn, attempt["attempt_id"])
        self.assertEqual(git(Path(row["path"]), "rev-parse", "HEAD^"), base)
        self.assertIn(f"Diff inputs were applied on top of commit {base}.", "\n".join(self.orca.start_calls()[-1]))

    def test_gone_base_reports_first_failing_diff_and_leaves_no_branch(self):
        self.repo.joinpath("README.md").write_text("working snapshot\n")
        source, base, ref = self._capture("isolated-wt")
        self.manager.remove(source)
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "prune", "--expire=now")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "cat-file", "-e", base)
        try_first = self._add_artifact("first.diff", "diff", _make_patch(self.repo, {"new": "first\n"}))
        branches = git(self.repo, "branch", "--list")
        attempt = self._verify([try_first, ref])
        self.assertEqual(attempt["state"], "failed")
        self.assertIn("diff 2 does not apply", attempt["events"][-1]["evidence"]["reason"])
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(list(self.orca.workspaces.iterdir()), [])
        self.assertEqual(git(self.repo, "branch", "--list"), branches)

    def test_gone_base_of_the_only_captured_input_is_not_used(self):
        self.repo.joinpath("README.md").write_text("working snapshot\n")
        source, base, ref = self._capture("isolated-wt")
        self.manager.remove(source)
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "prune", "--expire=now")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "cat-file", "-e", base)
        attempt = self._verify([ref])
        self.assertEqual(attempt["state"], "failed")
        self.assertIn("diff 1 does not apply", attempt["events"][-1]["evidence"]["reason"])
        self.assertEqual(self.orca.worktrees, [])
        self.assertNotIn("fake/", git(self.repo, "branch", "--list"))

    def test_uploaded_version_of_captured_artifact_cannot_supply_a_fallback(self):
        self.repo.joinpath("README.md").write_text("working snapshot\n")
        source, _, ref = self._capture("isolated-wt")
        uploaded = self._add_artifact(
            f"{source}.diff", "diff",
            b"--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-working snapshot\n+uploaded\n",
        )
        self.assertEqual(uploaded, {"artifact_id": ref["artifact_id"], "version": 2})
        attempt = self._verify([uploaded])
        self.assertEqual(attempt["state"], "failed")

    def test_dispatcher_passes_pinned_diff_inputs_in_order(self):
        p1, p2 = _make_sequential_patches(
            self.repo,
            [
                {"calc.py": "def f(): return 1\n"},
                {"calc.py": "def f(): return 2\n"},
            ],
        )
        plan_ref = self._add_artifact("plan.md", "plan", b"# Plan\n")
        d1_ref = self._add_artifact("first.diff", "diff", p1)
        d2_ref = self._add_artifact("second.diff", "diff", p2)

        verifier_step = self.board.add_step(self.task, "verify", "verifier")["step_id"]
        target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated-diff:{self.repo}"}
        intent = self.board.submit_intent(
            task_id=self.task,
            step_id=verifier_step,
            target=target,
            inputs=[plan_ref, d1_ref, d2_ref],
        )
        self.dispatcher.run_once()
        attempt = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        self.assertEqual(attempt["state"], "accepted")
        row = wt_store.get(self.board.store.conn, attempt["attempt_id"])
        self.assertEqual(row["base_mode"], "head_with_diffs")
        self.assertEqual((Path(row["path"]) / "calc.py").read_text(), "def f(): return 2\n")
        self.assertEqual(len(self.orca.start_calls()), 1)

    def test_dispatcher_fails_with_no_diff_inputs_and_sends_nothing(self):
        plan_ref = self._add_artifact("plan.md", "plan", b"# Plan\n")
        verifier_step = self.board.add_step(self.task, "verify", "verifier")["step_id"]
        target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated-diff:{self.repo}"}
        intent = self.board.submit_intent(
            task_id=self.task,
            step_id=verifier_step,
            target=target,
            inputs=[plan_ref],
        )
        self.dispatcher.run_once()
        attempt = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["events"][-1]["evidence"]["code"], "no_diff_inputs")
        self.assertEqual(self.orca.start_calls(), [])
        self.assertEqual(self.orca.worktrees, [])

    def test_dispatcher_fails_with_diff_does_not_apply_and_removes_worktree(self):
        bad_ref = self._add_artifact(
            "bad.diff",
            "diff",
            b"diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-nope\n+yes\n",
        )
        verifier_step = self.board.add_step(self.task, "verify", "verifier")["step_id"]
        target = {"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated-diff:{self.repo}"}
        intent = self.board.submit_intent(
            task_id=self.task,
            step_id=verifier_step,
            target=target,
            inputs=[bad_ref],
        )
        self.dispatcher.run_once()
        attempt = self.board.get_intent(intent["intent_key"])["attempts"][-1]
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["events"][-1]["evidence"]["code"], "diff_does_not_apply")
        self.assertEqual(self.orca.start_calls(), [])
        self.assertEqual(self.orca.worktrees, [])


class ApplyCapturedResultHttpTest(ServiceCase):
    setUp = _WorktreeApiTest.setUp

    def test_working_snapshot_result_reaches_verifier_and_dirty_checkout_through_http_and_cli(self):
        # Reuse the simulated Orca host and HTTP service, with a private temporary home.
        repo = self.repo_a
        board_signin._write_private(self.home / board_signin.FILE_NAME, {board_signin.KEY: self.token})
        repo.joinpath("README.md").write_text("working baseline\n")
        task = self.seed.create_task(repo, "Pass the result on")["task_id"]
        implementer = self.seed.add_step(task, "implement", "implementer")["step_id"]
        verifier = self.seed.add_step(task, "verify", "verifier")["step_id"]

        def dispatch(step, isolation, inputs):
            result = self.result("POST", f"/api/tasks/{task}/dispatch", {
                "text": "Apply the decision", "step_id": step, "event_id": f"dispatch-{step}", "inputs": inputs,
                "target": {"adapter": "orca-orchestration", "session_ref": "codex-main", "isolation": isolation},
            })
            self.result("POST", "/api/dispatch/run", {})
            return result["attempt_ids"][0]

        def cli(*args):
            proc = subprocess.run(
                [sys.executable, "-m", "agent_handoff", "--home", str(self.home), *args],
                env=dict(os.environ, PYTHONPATH=str(SRC), AGENT_HANDOFF_URL=self.service.origin,
                         AGENT_HANDOFF_TOKEN=self.token),
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)["result"]

        attempt = dispatch(implementer, "working_tree", [])
        row = wt_store.get(self.seed.store.conn, attempt)
        Path(row["path"], "README.md").write_text("implementer result\n")
        cli("remote", "attempt", "complete", "--attempt", attempt, "--outcome", "succeeded", "--note", "done")
        self.orca.set_state(next(iter(self.orca.dispatches)), "succeeded")
        self.service.collect_now()
        captured = wt_store.get(self.seed.store.conn, attempt)
        artifact = captured["diff_artifact_id"]
        verify = dispatch(verifier, "head_with_diffs", [{"artifact_id": artifact, "version": 1}])
        shown = self.result("GET", f"/api/attempts/{verify}")
        self.assertEqual(shown["state"], "accepted")
        self.assertEqual(shown["worktree"]["diff_base_commit"], row["base_commit"])
        verifier_row = wt_store.get(self.seed.store.conn, verify)
        self.assertEqual(Path(verifier_row["path"], "README.md").read_text(), "implementer result\n")

        git(repo, "commit", "-qam", "record working baseline")
        repo.joinpath("other").write_text("leave this file staged\n")
        git(repo, "add", "other")
        result = cli("board", "artifact", "apply", "--url", self.service.origin, "--artifact", artifact, "--version", "1")
        self.assertEqual(result["files"], ["README.md"])
        self.assertEqual(repo.joinpath("README.md").read_text(), "implementer result\n")
        self.assertEqual(git(repo, "show", ":other"), "leave this file staged")


class MigrationV8Test(TempDirTestCase):
    def test_version_7_database_upgrades_to_8_and_accepts_head_with_diffs(self):
        old_home = self.tmp / "v7"
        old_home.mkdir()
        conn = sqlite3.connect(old_home / "board.sqlite3")
        conn.executescript(st.SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA user_version=1")
        for path in sorted(st.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name[:3])
            if version <= 7:
                conn.executescript(f"BEGIN;\n{path.read_text(encoding='utf-8')}\nPRAGMA user_version={version};\nCOMMIT;")
        conn.close()

        store = Store(old_home)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        note_cols = [r[1] for r in store.conn.execute("PRAGMA table_info(repo_notes)")]
        self.assertIn("command_json", note_cols)

        store.conn.execute("PRAGMA foreign_keys=OFF")
        store.conn.execute(
            "INSERT INTO attempt_worktrees (attempt_id,name,path,repo_path,base_commit,state,created_at,updated_at,base_mode)"
            " VALUES ('AT-1','n','p','r','b','created','t','t','head_with_diffs')"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            store.conn.execute(
                "INSERT INTO attempt_worktrees (attempt_id,name,path,repo_path,base_commit,state,created_at,updated_at,base_mode)"
                " VALUES ('AT-2','n','p','r','b','created','t','t','invalid_mode')"
            )
