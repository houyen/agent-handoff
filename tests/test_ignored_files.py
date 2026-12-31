"""Tests for blocking worktree removal while unsaved Git-ignored files remain."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from orchestration_fake import FakeOrchestration
from support import TempDirTestCase, git, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff import attempt_worktrees as store
from agent_handoff import cli, copy_rules
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService
from agent_handoff.worktree_git import ignored_files
from agent_handoff.worktree_manager import (
    LEFT_OUT_NOTE_NAMES,
    WorktreeChanged,
    WorktreeIgnoredFiles,
    WorktreeManager,
    WorktreeNotRemovable,
    _files_identical_to_main,
)

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"


def _write_rules(home: Path, payload: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / copy_rules.FILE_NAME).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


class IgnoredFilesGitTest(TempDirTestCase):
    def test_lists_sorted_posix_paths_keeping_collapsed_folder_slash_spaces_and_non_ascii(self) -> None:
        repo = make_git_repo(self.tmp, "repo")
        (repo / ".gitignore").write_text("docs/\n*.log\n", encoding="utf-8")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-qm", "ignore rules")

        (repo / "docs").mkdir()
        (repo / "docs" / "report.md").write_text("findings\n", encoding="utf-8")
        (repo / "notes caf\u00e9.log").write_text("unicode log\n", encoding="utf-8")
        (repo / "a b.log").write_text("space log\n", encoding="utf-8")
        (repo / "tracked_untracked.txt").write_text("not ignored\n", encoding="utf-8")

        self.assertEqual(ignored_files(repo), ["a b.log", "docs/", "notes caf\u00e9.log"])


class IgnoredFilesManagerBase(base.DispatchBase):
    def setUp(self) -> None:
        super().setUp()
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        self.manager = WorktreeManager(self.board, OrcaCli(binary="/fake/orca", runner=self.orca), "ns1")
        (self.repo / ".gitignore").write_text(
            "docs/\n*.log\n*.pyc\n*.egg-info/\n"
            "node_modules/\n.venv/\nvenv/\n__pycache__/\n.pytest_cache/\n"
            ".mypy_cache/\n.ruff_cache/\n.tox/\n.next/\n.turbo/\n.cache/\n"
            "dist/\nbuild/\ntarget/\ncoverage/\n.DS_Store\n"
            "vendor/\nlink_file\nlink_dir\n"
            "htmlcov/\n.hypothesis/\n.coverage\n.eslintcache\n*.tsbuildinfo\n",
            encoding="utf-8",
        )
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "gitignore")

    def prepare_finished(self, *, outcome: str = "succeeded", step_id: str | None = None) -> tuple[str, Path]:
        intent = self.board.submit_intent(task_id=self.task, step_id=step_id or self.step, target=base.TARGET)
        self.dispatcher.run_once()
        attempt_id = self.board.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        row = self.manager.prepare(attempt_id, str(self.repo))
        self.board.complete_attempt(attempt_id, outcome, {"via": "test"})
        self.manager.capture(attempt_id)
        return attempt_id, Path(row["path"])


class IgnoredFilesManagerTest(IgnoredFilesManagerBase):
    def test_ignored_report_blocks_user_removal_and_sweep_then_discard_removes(self) -> None:
        attempt_id, wt = self.prepare_finished()
        (wt / "docs").mkdir()
        (wt / "docs" / "report.md").write_text("PRIVATE-CONTENT-DO-NOT-LEAK\n", encoding="utf-8")

        # User removal uses force=True and must still be blocked.
        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True)
        self.assertEqual(raised.exception.code, "worktree_ignored_files")
        self.assertIn("Git ignores", raised.exception.message)
        self.assertIn("docs/report.md", raised.exception.message)
        self.assertNotIn("PRIVATE-CONTENT-DO-NOT-LEAK", raised.exception.message)
        self.assertTrue(wt.is_dir())

        # Sweep keeps the copy and reports the generic reason with no path.
        holds: list[tuple[str, str | None]] = []
        removed = self.manager.sweep(on_hold=lambda view, reason: holds.append((view["attempt_id"], reason)))
        self.assertEqual(removed, [])
        self.assertEqual(holds, [(attempt_id, "ignored files not saved")])
        self.assertTrue((wt / "docs" / "report.md").is_file())

        # Explicit discard_ignored=True removes the copy.
        row = self.manager.remove(attempt_id, force=True, discard_ignored=True)
        self.assertEqual(row["state"], "removed")
        self.assertFalse(wt.exists())

    def test_rebuildable_names_do_not_block(self) -> None:
        attempt_id, wt = self.prepare_finished()
        for folder in (
            "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
            ".mypy_cache", ".ruff_cache", ".tox", ".next", ".turbo", ".cache",
            "dist", "build", "target", "coverage", "pkg.egg-info",
            "htmlcov", ".hypothesis",
        ):
            d = wt / folder
            d.mkdir(parents=True, exist_ok=True)
            (d / "artifact.txt").write_text("generated\n", encoding="utf-8")
        (wt / ".DS_Store").write_bytes(b"\x00\x01")
        (wt / "module.pyc").write_bytes(b"\x00\x02")
        for name in (".coverage", ".eslintcache", "tsconfig.tsbuildinfo"):
            (wt / name).write_text("generated\n", encoding="utf-8")
        nested = wt / "sub" / "__pycache__"
        nested.mkdir(parents=True)
        (nested / "x.pyc").write_bytes(b"\x00\x03")

        removed = self.manager.sweep()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt_id])
        self.assertFalse(wt.exists())

    def test_provided_cache_and_changes_inside_it_do_not_block(self) -> None:
        repo_id = self.board.register_repo(self.repo)["repo_id"]
        cache_dir = self.repo / "vendor" / "bundle"
        cache_dir.mkdir(parents=True)
        (cache_dir / "gem.rb").write_text("v1\n", encoding="utf-8")
        _write_rules(self.home, {
            "version": 1,
            "repos": {repo_id: {"name": "book", "caches": [{"path": "vendor/bundle"}]}},
        })

        attempt_id, wt = self.prepare_finished()
        # Mutate the provided cache inside the copy so it differs from main.
        (wt / "vendor" / "bundle" / "gem.rb").write_text("v2-mutated\n", encoding="utf-8")
        (wt / "vendor" / "bundle" / "extra.rb").write_text("new-cache-file\n", encoding="utf-8")

        removed = self.manager.sweep()
        self.assertEqual([r["attempt_id"] for r in removed], [attempt_id])
        self.assertFalse(wt.exists())

    def test_identical_files_do_not_block_while_differing_file_blocks(self) -> None:
        (self.repo / "same.log").write_text("identical\n", encoding="utf-8")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "a.md").write_text("same doc\n", encoding="utf-8")
        (self.repo / "docs" / "sub").mkdir()
        (self.repo / "docs" / "sub" / "b.md").write_text("same nested\n", encoding="utf-8")

        attempt_id, wt = self.prepare_finished()
        (wt / "same.log").write_text("identical\n", encoding="utf-8")
        (wt / "docs" / "sub").mkdir(parents=True)
        (wt / "docs" / "a.md").write_text("same doc\n", encoding="utf-8")
        (wt / "docs" / "sub" / "b.md").write_text("same nested\n", encoding="utf-8")

        self.assertEqual(self.manager._unsaved_ignored(store.get(self.board.store.conn, attempt_id)), [])

        # Now alter one file inside the collapsed folder so it differs from main.
        (wt / "docs" / "sub" / "b.md").write_text("edited in copy\n", encoding="utf-8")
        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True)
        self.assertIn("docs/sub/b.md", raised.exception.message)
        self.assertNotIn("docs/a.md", raised.exception.message)

        # Restore identical contents: now removal succeeds.
        (wt / "docs" / "sub" / "b.md").write_text("same nested\n", encoding="utf-8")
        row = self.manager.remove(attempt_id, force=True)
        self.assertEqual(row["state"], "removed")

    def test_symlinks_are_not_followed_and_count_as_unsaved(self) -> None:
        outside_dir = self.tmp / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "data.txt"
        outside_file.write_text("identical\n", encoding="utf-8")
        # Even if main has a regular file with the exact same bytes, a symlink must not be followed.
        (self.repo / "link_file").write_text("identical\n", encoding="utf-8")

        attempt_id, wt = self.prepare_finished()
        (wt / "link_file").symlink_to(outside_file)
        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True)
        self.assertIn("link_file", raised.exception.message)
        (wt / "link_file").unlink()

        # Symlink inside a collapsed folder pointing to an outside directory (and a cycle) must not be followed.
        (wt / "docs").mkdir()
        (wt / "docs" / "loop").symlink_to(wt / "docs")
        (wt / "docs" / "escape").symlink_to(outside_dir)
        with self.assertRaises(WorktreeIgnoredFiles) as raised2:
            self.manager.remove(attempt_id, force=True)
        self.assertIn("docs/escape", raised2.exception.message)
        self.assertIn("docs/loop", raised2.exception.message)

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "POSIX non-root permission check")
    def test_unreadable_file_counts_as_unsaved(self) -> None:
        (self.repo / "locked.log").write_text("same\n", encoding="utf-8")
        attempt_id, wt = self.prepare_finished()
        locked = wt / "locked.log"
        locked.write_text("same\n", encoding="utf-8")
        os.chmod(locked, 0)
        try:
            with self.assertRaises(WorktreeIgnoredFiles) as raised:
                self.manager.remove(attempt_id, force=True)
            self.assertIn("locked.log", raised.exception.message)
        finally:
            os.chmod(locked, stat.S_IRUSR | stat.S_IWUSR)

    def test_file_written_after_first_check_blocks_before_host_remove(self) -> None:
        attempt_id, wt = self.prepare_finished()

        def write_late_file(_latest: dict, _fresh: dict) -> bool:
            (wt / "late.log").write_text("written mid-remove\n", encoding="utf-8")
            return True

        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True, eligible=write_late_file)
        self.assertIn("late.log", raised.exception.message)
        self.assertTrue((wt / "late.log").is_file())
        self.assertEqual(store.get(self.board.store.conn, attempt_id)["state"], "captured")

    def test_spaces_non_ascii_and_message_truncation(self) -> None:
        attempt_id, wt = self.prepare_finished()
        count = LEFT_OUT_NOTE_NAMES + 3
        names = [f"report {i} caf\u00e9.log" for i in range(1, count + 1)]
        for name in names:
            (wt / name).write_text("body\n", encoding="utf-8")

        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True)
        msg = raised.exception.message
        for name in sorted(names)[:LEFT_OUT_NOTE_NAMES]:
            self.assertIn(name, msg)
        for name in sorted(names)[LEFT_OUT_NOTE_NAMES:]:
            self.assertNotIn(name, msg)
        self.assertIn("and 3 more", msg)

    def test_file_in_a_new_untracked_folder_is_listed_once(self) -> None:
        attempt_id, wt = self.prepare_finished()
        (wt / "newdir").mkdir()
        (wt / "newdir" / "only.log").write_text("body\n", encoding="utf-8")

        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True)
        self.assertEqual(raised.exception.message.count("newdir/only.log"), 1)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_named_pipe_counts_as_unsaved_without_waiting_for_a_writer(self) -> None:
        pipe = self.tmp / "pipe"
        os.mkfifo(pipe)
        answers: list[bool] = []
        check = threading.Thread(
            target=lambda: answers.append(_files_identical_to_main(self.tmp, self.repo, "pipe")), daemon=True)
        check.start()
        check.join(5)
        if check.is_alive():  # let the blocked open finish, so no thread outlives the test
            os.close(os.open(pipe, os.O_RDWR | os.O_NONBLOCK))
            check.join(5)
            self.fail("the check waited for a writer")
        self.assertEqual(answers, [False])

    def test_worktree_changed_is_reported_before_ignored_files(self) -> None:
        attempt_id, wt = self.prepare_finished()
        (wt / "tracked_change.txt").write_text("new tracked work\n", encoding="utf-8")
        (wt / "notes.log").write_text("ignored note\n", encoding="utf-8")

        with self.assertRaises(WorktreeChanged):
            self.manager.remove(attempt_id, force=True)
        # Second call sees the tracked work saved, and now blocks on the ignored file.
        with self.assertRaises(WorktreeIgnoredFiles) as raised:
            self.manager.remove(attempt_id, force=True)
        self.assertIn("notes.log", raised.exception.message)

    def test_needs_attention_kept_and_missing_folder_behave_as_before(self) -> None:
        # needs_attention stays WorktreeNotRemovable even if ignored files exist.
        attempt_id, wt = self.prepare_finished()
        (wt / "notes.log").write_text("ignored\n", encoding="utf-8")
        with self.board.store.transaction() as txn:
            store.mark_needs_attention(txn, attempt_id, "too big")
        with self.assertRaises(WorktreeNotRemovable):
            self.manager.remove(attempt_id, force=True)

        # Missing folder removes cleanly without raising WorktreeIgnoredFiles.
        step2 = self.board.add_step(self.task, "second", "implementer")["step_id"]
        attempt2, wt2 = self.prepare_finished(step_id=step2)
        git(self.repo, "worktree", "remove", "--force", str(wt2))
        row = self.manager.remove(attempt2, force=True)
        self.assertEqual(row["state"], "removed")

        # Kept copy is untouched by sweep and reports the kept reason.
        step3 = self.board.add_step(self.task, "third", "implementer")["step_id"]
        attempt3, wt3 = self.prepare_finished(step_id=step3)
        self.manager.keep(attempt3)
        (wt3 / "notes.log").write_text("ignored\n", encoding="utf-8")
        holds: list[str | None] = []
        self.assertEqual(self.manager.sweep(on_hold=lambda _v, r: holds.append(r)), [])
        self.assertIn("working copy kept for the user", holds)


class IgnoredFilesApiAndCliTest(ServiceCase):
    def setUp(self) -> None:
        super().setUp()
        (self.repo_a / ".gitignore").write_text("docs/\n*.log\n", encoding="utf-8")
        git(self.repo_a, "add", ".gitignore")
        git(self.repo_a, "commit", "-qm", "ignore docs")
        self.orca = FakeOrchestration()
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))

        def make_dispatcher(board):
            cli_obj = OrcaCli(binary="/fake/orca", runner=self.orca)
            return Dispatcher(
                board,
                {"orca-orchestration": OrcaWorkerTransport(cli_obj, registry, namespace="ns")},
                worker_id="svc",
                worktrees=WorktreeManager(board, cli_obj, "ns"),
            )

        self.service.stop()
        self.service = AgentHandoffService(
            self.home, port=0, dispatcher_factory=make_dispatcher, persistent_token=True, log=lambda _msg: None,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.token = self.service.user_token

    def _attempt_with_ignored(self, rel_path: str = "docs/report.md") -> tuple[str, Path]:
        task = self.seed.create_task(self.repo_a, "ignored api test")["task_id"]
        step = self.seed.add_step(task, "work", "implementer")["step_id"]
        self.seed.add_step(task, "keep open", "implementer")
        self.seed.submit_intent(
            task_id=task,
            step_id=step,
            target={"adapter": "orca-orchestration", "session_ref": f"codex-main@isolated:{self.repo_a}"},
        )
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["attempt_id"]
        self.seed.complete_attempt(attempt, "succeeded", {"via": "test"})
        self.service.collect_now()
        wt = Path(store.get(self.seed.store.conn, attempt)["path"])
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("report body\n", encoding="utf-8")
        return attempt, wt

    def test_api_type_check_and_discard_ignored_flag(self) -> None:
        attempt, wt = self._attempt_with_ignored()

        # Non-boolean discard_ignored values are rejected with 400 invalid_input.
        for bad in ("true", 1, 0, None, [], {}):
            self.assertEqual(
                self.error_code("POST", f"/api/attempts/{attempt}/worktree/remove", {"discard_ignored": bad}, status=400),
                "invalid_input",
                repr(bad),
            )

        # Default (false) and explicit false both return 400 worktree_ignored_files.
        self.assertEqual(
            self.error_code("POST", f"/api/attempts/{attempt}/worktree/remove", {}, status=400),
            "worktree_ignored_files",
        )
        self.assertEqual(
            self.error_code("POST", f"/api/attempts/{attempt}/worktree/remove", {"discard_ignored": False}, status=400),
            "worktree_ignored_files",
        )
        self.assertTrue(wt.is_dir())

        # Explicit true removes the copy.
        res = self.result("POST", f"/api/attempts/{attempt}/worktree/remove", {"discard_ignored": True})
        self.assertEqual(res["state"], "removed")
        self.assertFalse(wt.exists())

    def test_board_cli_discard_ignored_flag(self) -> None:
        attempt, wt = self._attempt_with_ignored("notes.log")
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}

        blocked = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home),
             "board", "worktree", "remove", "--url", self.service.origin, "--attempt", attempt],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertEqual(json.loads(blocked.stderr)["error"]["code"], "worktree_ignored_files")
        self.assertTrue(wt.is_dir())

        removed = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home),
             "board", "worktree", "remove", "--url", self.service.origin, "--attempt", attempt, "--discard-ignored"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(removed.stdout)["result"]["state"], "removed")
        self.assertFalse(wt.exists())

    def test_legacy_worktree_remove_cli_accepts_discard_ignored(self) -> None:
        attempt, wt = self._attempt_with_ignored("legacy.log")

        cli_obj = OrcaCli(binary="/fake/orca", runner=self.orca)
        fake_dispatcher = lambda board, home: Dispatcher(
            board, {}, worker_id="cli", worktrees=WorktreeManager(board, cli_obj, "ns"),
        )
        with patch.object(cli, "_make_dispatcher", side_effect=fake_dispatcher):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_blocked = cli.main(["--home", str(self.home), "worktree", "remove", "--attempt", attempt])
            self.assertEqual(rc_blocked, 2)
            self.assertEqual(json.loads(err_buf.getvalue())["error"]["code"], "worktree_ignored_files")
            self.assertTrue(wt.is_dir())

            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc_removed = cli.main(
                    ["--home", str(self.home), "worktree", "remove", "--attempt", attempt, "--discard-ignored"]
                )
            self.assertEqual(rc_removed, 0)
            self.assertEqual(json.loads(out_buf.getvalue())["result"]["state"], "removed")
        self.assertFalse(wt.exists())


WEB_HARNESS = r"""
'use strict';
class Node {
  constructor() { this.parentNode = null; }
}
class Element extends Node {
  constructor(tag) {
    super();
    this.tagName = tag;
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.className = '';
    this.type = '';
    this.disabled = false;
    this._text = '';
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); }
  append(...nodes) {
    for (const node of nodes) {
      node.parentNode = this;
      this.children.push(node);
    }
  }
  removeChild(node) {
    const idx = this.children.indexOf(node);
    if (idx >= 0) {
      this.children.splice(idx, 1);
      node.parentNode = null;
    }
    return node;
  }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}
class Text extends Node { constructor(text) { super(); this.textContent = text; } }
const document = { createElement: (tag) => new Element(tag), createTextNode: (text) => new Text(text) };
const calls = [];
let currentId = 'T-9';
let nextError = null;
let confirmCalled = false;
function confirm() { confirmCalled = true; return true; }
async function api(path, options) {
  calls.push(['api', path, options.method, options.body]);
  if (nextError) {
    const error = new Error(nextError.message);
    error.code = nextError.code;
    if (!options.quiet) live(`Could not save: ${error.message}`);
    throw error;
  }
  return { state: 'removed' };
}
async function loadDetail(id, banner) { calls.push(['loadDetail', id, banner ?? null]); }
const live = (message) => { calls.push(['live', message]); };
__H__
__FUNCS__
function findAll(node, pred, out = []) {
  if (pred(node)) out.push(node);
  for (const child of node.children || []) findAll(child, pred, out);
  return out;
}
(async () => {
  const block = renderWorktree({
    attempt_id: 'AT-7',
    worktree: { state: 'captured', name: 'wt', can_remove: true, diff_artifact_id: 'AR-1', note: null },
  });
  const removeBtn = findAll(block, (n) => n.tagName === 'button' && n.textContent === 'Remove working copy')[0];
  nextError = { code: 'worktree_ignored_files', message: 'Git ignores <b>docs/report.md</b>' };
  await removeBtn.listeners.click();
  const afterFirst = {
    calls: calls.splice(0),
    removeDisabled: removeBtn.disabled,
    discardButtons: findAll(block, (n) => n.tagName === 'button' && n.textContent === 'Remove and discard these files').length,
    alerts: findAll(block, (n) => n.tagName === 'p' && n.attributes.role === 'alert').map((n) => n.textContent),
  };

  // Clicking the original button a second time replaces the notice instead of duplicating it.
  nextError = { code: 'worktree_ignored_files', message: 'Git ignores docs/report.md, notes.log' };
  await removeBtn.listeners.click();
  const afterSecond = {
    discardButtons: findAll(block, (n) => n.tagName === 'button' && n.textContent === 'Remove and discard these files').length,
    alerts: findAll(block, (n) => n.tagName === 'p' && n.attributes.role === 'alert').map((n) => n.textContent),
  };
  calls.splice(0);

  // Any other error has no notice beside the button, so the page message must carry it.
  nextError = { code: 'boom', message: 'disk is full' };
  await removeBtn.listeners.click();
  const afterOther = { calls: calls.splice(0), removeDisabled: removeBtn.disabled };

  // Clicking the discard button sends discard_ignored: true and removes the copy.
  const discardBtn = findAll(block, (n) => n.tagName === 'button' && n.textContent === 'Remove and discard these files')[0];
  nextError = null;
  await discardBtn.listeners.click();
  const afterDiscard = {
    calls: calls.splice(0),
    discardDisabled: discardBtn.disabled,
    confirmCalled,
  };

  process.stdout.write(JSON.stringify({ afterFirst, afterSecond, afterOther, afterDiscard }));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _extract(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class IgnoredFilesWebFlowTest(unittest.TestCase):
    def test_web_shows_message_and_discard_button_without_confirm(self) -> None:
        source = APP_JS.read_text(encoding="utf-8")
        helper = _extract(source, "function h(tag", "// Reading window.localStorage")
        funcs = _extract(source, "function renderWorktree(attempt)", "async function resend(")
        script = WEB_HARNESS.replace("__H__", helper).replace("__FUNCS__", funcs)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "web_flow.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads(done.stdout)

        self.assertEqual(data["afterFirst"]["calls"], [
            ["api", "/api/attempts/AT-7/worktree/remove", "POST", "{}"],
        ])
        self.assertFalse(data["afterFirst"]["removeDisabled"])
        self.assertEqual(data["afterFirst"]["discardButtons"], 1)
        self.assertEqual(data["afterFirst"]["alerts"], ["Git ignores <b>docs/report.md</b>"])

        self.assertEqual(data["afterSecond"]["discardButtons"], 1)
        self.assertEqual(data["afterSecond"]["alerts"], ["Git ignores docs/report.md, notes.log"])

        self.assertEqual(data["afterOther"]["calls"][1:], [
            ["live", "Could not remove the working copy: disk is full"],
        ])
        self.assertFalse(data["afterOther"]["removeDisabled"])

        self.assertEqual(data["afterDiscard"]["calls"], [
            ["api", "/api/attempts/AT-7/worktree/remove", "POST", '{"discard_ignored":true}'],
            ["loadDetail", "T-9", None],
            ["live", "Working copy removed"],
        ])
        self.assertTrue(data["afterDiscard"]["discardDisabled"])
        self.assertFalse(data["afterDiscard"]["confirmCalled"])


if __name__ == "__main__":
    unittest.main()
