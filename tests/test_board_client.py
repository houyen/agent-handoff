"""Tests for GET /api/attempts/<id> and `agent-handoff board` HTTP client commands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from orchestration_fake import FakeOrchestration
from support import SRC, TempDirTestCase, git, make_git_repo
from test_account_pool import ByCommand, POOL, USAGE_AGY, USAGE_AGY2
from test_board_actions import ServiceCase
from test_model_routing import ROLE_TIERS, TIERS

from agent_handoff import attempt_worktrees as worktree_store
from agent_handoff import board_client, board_signin, cli
from agent_handoff.agent_quota import QuotaReader
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService, profile_targets
from agent_handoff.worktree_manager import WorktreeManager


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class AttemptEndpointTest(ServiceCase):
    """Server route GET /api/attempts/<attempt_id>."""

    def _create_attempt(self) -> tuple[str, str, str]:
        task, (step,) = self.make_card()
        submitted = self.seed.submit_intent(
            task, step, {"adapter": "fake", "session_ref": "agent-1"}
        )
        attempt_id = submitted["attempt_ids"][0]
        return task, step, attempt_id

    def test_user_token_reads_attempt_view_with_last_event_messages_and_worktree(self):
        task, step, attempt_id = self._create_attempt()
        Dispatcher(self.seed, {"fake": self.fake}).run_once()
        # Attach an open agent question via the same inbox setting that card_detail reads.
        inbox_payload = {
            "messages": [
                {
                    "message_id": "msg-q1",
                    "type": "question",
                    "subject": "Clarify format",
                    "body": "Should headers be lowercase?",
                }
            ],
            "replied_ids": [],
        }
        diff_file = self.tmp / "patch.diff"
        diff_file.write_text("--- a/f\n+++ b/f\n", encoding="utf-8")
        diff_art = self.seed.add_artifact(task, diff_file, "diff", name="patch.diff")
        with self.seed.store.transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, '2026-12-01T00:00:00Z')",
                (f"inbox:{attempt_id}", json.dumps(inbox_payload)),
            )
            worktree_store.register(
                conn, attempt_id, "wt-1", str(self.tmp / "wt-1"), "refs/heads/ah/wt-1",
                str(self.repo_a), "0" * 40, "head",
            )
            worktree_store.mark_captured(conn, attempt_id, "1" * 40, diff_artifact_id=diff_art["artifact_id"])

        view = self.result("GET", f"/api/attempts/{attempt_id}")
        self.assertEqual(view["attempt_id"], attempt_id)
        self.assertEqual(view["task_id"], task)
        self.assertEqual(view["step_id"], step)
        self.assertEqual(view["state"], "running")
        self.assertEqual(view["number"], 1)
        self.assertEqual(set(view["last_event"].keys()), {"to", "evidence", "at"})
        self.assertEqual(view["last_event"]["to"], "running")
        self.assertEqual(len(view["messages"]), 1)
        self.assertEqual(view["messages"][0]["message_id"], "msg-q1")
        self.assertEqual(
            view["worktree"],
            {"state": "captured", "name": "wt-1", "diff_artifact_id": diff_art["artifact_id"]},
        )

    def test_attempt_without_worktree_returns_none_worktree(self):
        _, _, attempt_id = self._create_attempt()
        view = self.result("GET", f"/api/attempts/{attempt_id}")
        self.assertIsNone(view["worktree"])
        self.assertEqual(view["messages"], [])
        self.assertEqual(view["last_event"]["to"], "queued")

    def test_per_attempt_agent_token_is_refused(self):
        task, _, attempt_id = self._create_attempt()
        agent_token = self.seed.write_capability(task, attempt_id, "agent")
        code = self.error_code("GET", f"/api/attempts/{attempt_id}", token=agent_token, status=403)
        self.assertEqual(code, "forbidden")

    def test_unknown_attempt_id_returns_404_not_found(self):
        code = self.error_code("GET", "/api/attempts/AT-99999", status=404)
        self.assertEqual(code, "not_found")


class BoardClientCliTest(TempDirTestCase):
    """End-to-end tests of `agent-handoff board ...` against a real AgentHandoffService."""

    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.home / "agents.json")
        self.registry.add(
            AgentProfile(
                name="agy",
                agent_cli="antigravity",
                model="gemini-3.8-flash-high",
                pool="antigravity",
                model_tiers=TIERS,
                role_tiers=ROLE_TIERS,
            )
        )
        self.registry.add(
            AgentProfile(
                name="agy2",
                agent_cli="antigravity",
                launch="terminal",
                terminal_title="agy2",
                launch_command="agy2",
                pool="antigravity",
                model_tiers=TIERS,
                role_tiers=ROLE_TIERS,
            )
        )
        self.orca = FakeOrchestration()
        self.orca.rewrite_titles_to = "agy2"
        self.orca.workspaces = self.tmp / "workspaces"
        self.orca.workspaces.mkdir()
        self.reader = QuotaReader(
            ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2}),
            clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
        )
        orca_cli = OrcaCli(binary="/fake/orca", runner=self.orca)
        self.transport = OrcaWorkerTransport(
            orca_cli,
            self.registry,
            namespace="ns",
            quota=self.reader,
            clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
        )
        self.service = AgentHandoffService(
            self.home,
            port=0,
            dispatcher_factory=lambda board: Dispatcher(
                board,
                {"orca-orchestration": self.transport},
                worker_id="svc",
                worktrees=WorktreeManager(board, orca_cli, namespace="ns"),
            ),
            targets_provider=lambda: {
                "available": True,
                "note": "",
                "targets": profile_targets(self.registry, quota=self.reader),
            },
            agent_registry=self.registry,
            auto_dispatch=False,
            persistent_token=True,
            log=lambda _line: None,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo = make_git_repo(self.tmp, "project-a")
        self.token = board_signin.load_or_create(self.home)
        self.assertEqual(self.token, self.service.user_token)

    def run_cli(
        self,
        *args: str,
        env_extra: dict[str, str] | None = None,
        cwd: Path | None = None,
        pass_home: bool = True,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AGENT_HANDOFF_URL", "AGENT_HANDOFF_HOME", "AGENT_HANDOFF_TOKEN")
        }
        env["PYTHONPATH"] = str(SRC)
        if env_extra:
            env.update(env_extra)
        cmd = [sys.executable, "-m", "agent_handoff"]
        if pass_home:
            cmd += ["--home", str(self.home)]
        cmd += list(args)
        completed = subprocess.run(cmd, capture_output=True, text=text, env=env, cwd=cwd)
        # The user token must never appear in stdout or stderr.
        token = self.token if text else self.token.encode()
        self.assertNotIn(token, completed.stdout)
        self.assertNotIn(token, completed.stderr)
        return completed

    def ok(self, *args: str, env_extra: dict[str, str] | None = None, cwd: Path | None = None, pass_home: bool = True) -> dict:
        completed = self.run_cli(*args, env_extra=env_extra, cwd=cwd, pass_home=pass_home)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        return payload["result"]

    def test_board_withdraw_cancels_a_queued_attempt_through_the_service(self):
        task = self.seed.create_task(self.repo, "Withdraw from the CLI")["task_id"]
        step = self.seed.add_step(task, "write it", "implementer")["step_id"]
        queued = self.seed.submit_intent(task, step, {"adapter": "orca-orchestration", "session_ref": "agy"})
        attempt, = queued["attempt_ids"]
        self.assertEqual(self.ok("board", "withdraw", "--url", self.service.origin, "--attempt", attempt),
                         {"attempt_id": attempt, "state": "cancelled"})
        self.assertEqual(self.seed.get_attempt(attempt)["events"][-1]["evidence"]["reason"], "withdrawn")

    def send_args(self, isolation="none"):
        task = self.seed.create_task(self.repo, "Send from the CLI")["task_id"]
        step = self.seed.add_step(task, "Implement", "implementer")["step_id"]
        return ("board", "send", "--url", self.service.origin, "--task", task, "--step", step,
                "--target", "agy", "--isolation", isolation, "--text", "Ship it")

    def test_board_resend_starts_one_new_attempt_after_withdrawal(self):
        send = self.send_args()
        initial = self.ok(*send)
        first, = initial["attempt_ids"]
        self.ok("board", "withdraw", "--url", self.service.origin, "--attempt", first)
        rejected = self.run_cli(*send)
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(rejected.stdout, "")
        self.assertEqual(json.loads(rejected.stderr)["error"]["code"], "resend_required")
        resend = ("board", "resend", "--url", self.service.origin, "--attempt", first)
        result = self.ok(*resend)
        second = result["attempt_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(result["intent_key"], initial["intent_key"])
        self.assertEqual(self.ok(*resend), result)
        self.service._run_dispatcher()
        self.assertEqual(self.ok(*send)["attempt_ids"], [second])
        self.assertEqual(self.seed.get_attempt(second)["state"], "accepted")
        self.assertEqual(len(self.orca.start_calls()), 1)
        self.assertEqual(len(self.seed.get_intent(initial["intent_key"])["attempts"]), 2)

    def test_board_resend_can_explicitly_replace_a_withdrawn_attempt(self):
        initial = self.ok(*self.send_args())
        first, = initial["attempt_ids"]
        self.seed.withdraw_attempt(first)
        result = self.ok("board", "resend", "--url", self.service.origin, "--attempt", first)
        self.assertNotEqual(result["attempt_id"], first)
        self.assertEqual(self.seed.get_attempt(result["attempt_id"])["number"], 2)

    def test_working_tree_send_caps_names_and_reports_the_full_count(self):
        names = [f"draft-{number:02}.md" for number in range(55)]
        for name in names:
            (self.repo / name).touch()
        sent = self.ok(*self.send_args("working_tree"))
        self.assertEqual(sent["untracked"], {"paths": names[:50], "count": 55, "source": "preview"})
        self.service._run_dispatcher()
        worktree = self.seed.get_attempt(sent["attempt_ids"][0])["worktree"]
        self.assertEqual(worktree["untracked"], {"paths": names[:50], "count": 55})

    def test_working_tree_send_lists_untracked_files_and_omits_exclusions_from_the_diff(self):
        for name in ("draft.md", "omit.md", "[literal].md"):
            (self.repo / name).write_text("local draft\n", encoding="utf-8")
        (self.repo / "README.md").write_text("local edit\n", encoding="utf-8")
        (self.repo / "scratch").mkdir()
        (self.repo / "scratch" / "note.md").write_text("local scratch\n", encoding="utf-8")
        git(self.repo, "add", "README.md", "omit.md")
        send = (*self.send_args("working_tree"), "--exclude", "omit.md",
                "--exclude", "[literal].md", "--exclude", "README.md", "--exclude", "scratch")
        sent = self.ok(*send)
        self.assertEqual(sent["untracked"], {"paths": ["draft.md"], "count": 1, "source": "preview"})
        attempt, = sent["attempt_ids"]
        self.service._run_dispatcher()
        row = worktree_store.get(self.seed.store.conn, attempt)
        copy = Path(row["path"])
        self.assertTrue((copy / "draft.md").exists())
        self.assertFalse((copy / "omit.md").exists())
        self.assertFalse((copy / "[literal].md").exists())
        self.assertFalse((copy / "scratch").exists())
        self.assertEqual((copy / "README.md").read_text(), "fixture\n")
        self.assertEqual((self.repo / "README.md").read_text(), "local edit\n")
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", "omit.md"), "A  omit.md")
        self.assertEqual(self.ok(*send)["untracked"], {"paths": ["draft.md"], "count": 1, "source": "snapshot"})
        self.assertIn("draft.md", str(self.orca.start_calls() + self.orca.terminal_sends))
        self.assertIn("untracked in the source checkout", str(self.orca.start_calls() + self.orca.terminal_sends))
        (copy / "agent.md").write_text("agent change\n", encoding="utf-8")
        self.seed.complete_attempt(attempt, "succeeded", {"via": "test"})
        view = self.ok("board", "wait", "--url", self.service.origin, "--attempt", attempt, "--timeout", "0")
        self.assertEqual(view["worktree"]["untracked"], {"paths": ["draft.md"], "count": 1})
        with self.service._operation_board() as board:
            saved = self.service._worktree_manager(board).capture(attempt)
        patch = Path(self.seed.open_artifact(saved["diff_artifact_id"])["path"]).read_bytes()
        self.assertEqual([line for line in patch.splitlines() if line.startswith(b"diff --git")],
                         [b"diff --git a/agent.md b/agent.md"])

    def test_working_tree_send_refuses_exclusions_that_escape_the_checkout(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.repo / "link").symlink_to(outside, target_is_directory=True)
        send = self.send_args("working_tree")
        for path in ("../outside", "x/../../outside", str(outside), "link/note.md"):
            with self.subTest(path=path):
                rejected = self.run_cli(*send, "--exclude", path)
                self.assertEqual(rejected.returncode, 2)
                self.assertTrue(rejected.stderr.startswith("{"), rejected.stderr)
                self.assertEqual(json.loads(rejected.stderr)["error"]["code"], "invalid_input")
        self.assertIsNone(self.seed.store.conn.execute("SELECT 1 FROM attempts").fetchone())

    def test_board_artifact_get_downloads_latest_or_explicit_version(self):
        task = self.seed.create_task(self.repo, "Read an artifact from the CLI")["task_id"]
        source = self.tmp / "source.bin"
        source.write_bytes(b"first version")
        artifact = self.seed.add_artifact(task, source, "data_file")["artifact_id"]
        binary = b"latest\x00\xff\r\nversion"
        source.write_bytes(binary)
        self.seed.add_artifact(task, source, "data_file")

        get = ("board", "artifact", "get", "--url", self.service.origin, "--artifact")
        latest = self.run_cli(*get, artifact, text=False)
        self.assertEqual(latest.returncode, 0, latest.stderr)
        self.assertEqual(latest.stdout, binary)
        self.assertEqual(latest.stderr, b"")
        explicit = self.run_cli(*get, artifact, "--version", "1")
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(explicit.stdout, "first version")

        output = self.tmp / "download.bin"
        saved = self.ok(*get, artifact, "--output", str(output))
        self.assertEqual(saved["path"], str(output))
        self.assertEqual(saved["size_bytes"], len(binary))
        self.assertEqual(output.read_bytes(), binary)
        collision = self.run_cli(*get, artifact, "--version", "1", "--output", str(output))
        self.assertEqual(collision.returncode, 2)
        self.assertEqual(collision.stdout, "")
        self.assertIn("exists", json.loads(collision.stderr)["error"]["message"])
        self.assertEqual(output.read_bytes(), binary)

        missing = self.run_cli(*get, "A-99999")
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(missing.stdout, "")
        self.assertEqual(json.loads(missing.stderr)["error"]["code"], "not_found")
        self.assertEqual(self.orca.start_calls(), [])
        self.assertEqual(self.orca.stops, [])

    def test_a_coordinator_can_fix_steps_and_rename_a_card_over_http(self):
        url = self.service.origin
        task_id = self.ok("board", "card", "create", "--url", url, "--repo", str(self.repo), "--title", "Typo titel")["task_id"]
        ids = [
            self.ok("board", "step", "add", "--url", url, "--task", task_id, "--title", name, "--role", "implementer")["step_id"]
            for name in ("one", "two", "three")
        ]
        self.ok("board", "card", "rename", "--url", url, "--task", task_id, "--title", "Fixed title")
        self.ok("board", "step", "edit", "--url", url, "--task", task_id, "--step", ids[1], "--title", "second", "--role", "verifier")
        self.ok("board", "step", "move", "--url", url, "--task", task_id, "--step", ids[2], "--direction", "up")
        self.ok("board", "step", "move", "--url", url, "--task", task_id, "--step", ids[2], "--direction", "up")
        removed = self.ok("board", "step", "remove", "--url", url, "--task", task_id, "--step", ids[0])
        self.assertEqual(removed["mode"], "deleted")
        shown = self.ok("board", "card", "show", "--url", url, "--task", task_id)
        self.assertEqual(shown["task"]["title"], "Fixed title")
        self.assertEqual([(s["step_id"], s["title"], s["role"]) for s in shown["steps"]],
                         [(ids[2], "three", "implementer"), (ids[1], "second", "verifier")])

    def test_full_coordinator_flow_over_http(self):
        url = self.service.origin

        # 1. Create card using a relative path (resolved to absolute before sending).
        created = self.ok(
            "board", "card", "create",
            "--url", url,
            "--repo", "project-a",
            "--title", "Build feature X",
            cwd=self.tmp,
        )
        task_id = created["task_id"]

        # 2. Show card.
        shown = self.ok("board", "card", "show", "--url", url, "--task", task_id)
        self.assertEqual(shown["task"]["title"], "Build feature X")

        # 3. Add implementer step with human acceptance criterion and a user step.
        step1 = self.ok(
            "board", "step", "add",
            "--url", url,
            "--task", task_id,
            "--title", "Implement X",
            "--role", "implementer",
            "--accept", "diff is clean:human",
        )
        step1_id = step1["step_id"]

        step2 = self.ok(
            "board", "step", "add",
            "--url", url,
            "--task", task_id,
            "--title", "Approve X",
            "--role", "user",
        )
        step2_id = step2["step_id"]

        # 4. Send step 1 to pool with --text-file, omitting inputs so server applies defaults.
        prompt_file = self.tmp / "decision.txt"
        prompt_file.write_text("Follow spec exactly.", encoding="utf-8")
        sent = self.ok(
            "board", "send",
            "--url", url,
            "--task", task_id,
            "--step", step1_id,
            "--target", POOL,
            "--isolation", "none",
            "--tier", "auto",
            "--text-file", str(prompt_file),
        )
        self.assertIn("intent_key", sent)
        self.assertEqual(len(sent["attempt_ids"]), 1)
        attempt_id = sent["attempt_ids"][0]

        # Run dispatcher and complete the attempt so wait returns immediately as finished.
        self.service._run_dispatcher()
        self.seed.complete_attempt(attempt_id, "succeeded", {"via": "test"})

        # 5. Wait until finished (reads AGENT_HANDOFF_URL and AGENT_HANDOFF_HOME from env too).
        waited = self.ok(
            "board", "wait",
            "--attempt", attempt_id,
            "--interval", "0.01",
            "--timeout", "5",
            env_extra={"AGENT_HANDOFF_URL": url, "AGENT_HANDOFF_HOME": str(self.home)},
            pass_home=False,
        )
        self.assertEqual(waited["reason"], "finished")
        self.assertEqual(waited["state"], "succeeded")
        self.assertEqual(waited["attempt_id"], attempt_id)

        # 6. Reply error path (no open message / finished attempt).
        reply_err = self.run_cli(
            "board", "reply",
            "--url", url,
            "--attempt", attempt_id,
            "--message", "msg-missing",
            "--text", "Here is my answer",
        )
        self.assertNotEqual(reply_err.returncode, 0)
        self.assertEqual(reply_err.stdout, "")
        err_payload = json.loads(reply_err.stderr)
        self.assertFalse(err_payload["ok"])
        self.assertIn("code", err_payload["error"])

        # 7. Mark user step done.
        done = self.ok(
            "board", "step", "done",
            "--url", url,
            "--task", task_id,
            "--step", step2_id,
            "--note", "Looks good",
        )
        self.assertEqual(done["step_id"], step2_id)
        self.assertEqual(done["done"]["note"], "Looks good")

        # 8. Worktree remove error path (attempt ran with isolation=none, so no worktree exists).
        wt_err = self.run_cli(
            "board", "worktree", "remove",
            "--url", url,
            "--attempt", attempt_id,
        )
        self.assertNotEqual(wt_err.returncode, 0)
        self.assertEqual(wt_err.stdout, "")
        wt_payload = json.loads(wt_err.stderr)
        self.assertFalse(wt_payload["ok"])
        self.assertEqual(wt_payload["error"]["code"], "not_found")

    def test_send_inputs_omit_vs_no_inputs_vs_explicit(self):
        url = self.service.origin
        task_id = self.ok("board", "card", "create", "--url", url, "--repo", str(self.repo), "--title", "Inputs test")["task_id"]
        art_file = self.tmp / "plan.md"
        art_file.write_text("# Plan\n", encoding="utf-8")
        art = self.seed.add_artifact(task_id, art_file, "plan", name="plan.md")
        step1 = self.ok("board", "step", "add", "--url", url, "--task", task_id, "--title", "S1", "--role", "implementer")["step_id"]
        step2 = self.ok("board", "step", "add", "--url", url, "--task", task_id, "--title", "S2", "--role", "implementer")["step_id"]
        step3 = self.ok("board", "step", "add", "--url", url, "--task", task_id, "--title", "S3", "--role", "implementer")["step_id"]

        # Default (omit inputs): server attaches default inputs (plan.md).
        s1 = self.ok("board", "send", "--url", url, "--task", task_id, "--step", step1,
                     "--target", "agy", "--isolation", "none", "--text", "default inputs")
        # --no-inputs: sends empty list.
        s2 = self.ok("board", "send", "--url", url, "--task", task_id, "--step", step2,
                     "--target", "agy", "--isolation", "none", "--text", "no inputs", "--no-inputs")
        # Explicit --input A-n:VERSION.
        s3 = self.ok("board", "send", "--url", url, "--task", task_id, "--step", step3,
                     "--target", "agy", "--isolation", "none", "--text", "explicit input",
                     "--input", f"{art['artifact_id']}:{art['version']}")

        a1 = self.seed.get_attempt(s1["attempt_ids"][0])
        a2 = self.seed.get_attempt(s2["attempt_ids"][0])
        a3 = self.seed.get_attempt(s3["attempt_ids"][0])
        self.assertEqual(a1["resolved_inputs"], [{"artifact_id": art["artifact_id"], "version": 1}])
        self.assertEqual(a2["resolved_inputs"], [])
        self.assertEqual(a3["resolved_inputs"], [{"artifact_id": art["artifact_id"], "version": 1}])

        # Combining --input and --no-inputs fails cleanly.
        bad = self.run_cli("board", "send", "--url", url, "--task", task_id, "--step", step3,
                           "--target", "agy", "--isolation", "none", "--text", "bad",
                           "--no-inputs", "--input", f"{art['artifact_id']}:1")
        self.assertEqual(bad.returncode, 2)

    def test_running_same_write_twice_is_idempotent_and_event_id_overrides(self):
        url = self.service.origin
        t1 = self.ok("board", "card", "create", "--url", url, "--repo", str(self.repo), "--title", "Same Card")
        t1_again = self.ok("board", "card", "create", "--url", url, "--repo", str(self.repo), "--title", "Same Card")
        self.assertEqual(t1, t1_again)

        # Adding the same step twice sends the same deterministic event_id and creates only one step.
        s1 = self.ok("board", "step", "add", "--url", url, "--task", t1["task_id"], "--title", "Do work", "--role", "implementer")
        s1_again = self.ok("board", "step", "add", "--url", url, "--task", t1["task_id"], "--title", "Do work", "--role", "implementer")
        self.assertEqual(s1, s1_again)

        card = self.ok("board", "card", "show", "--url", url, "--task", t1["task_id"])
        self.assertEqual(len(card["steps"]), 1)

        # Sending twice does not create a second intent or attempt.
        d1 = self.ok("board", "send", "--url", url, "--task", t1["task_id"], "--step", s1["step_id"],
                     "--target", "agy", "--isolation", "none", "--text", "Ship it")
        d1_again = self.ok("board", "send", "--url", url, "--task", t1["task_id"], "--step", s1["step_id"],
                           "--target", "agy", "--isolation", "none", "--text", "Ship it")
        self.assertEqual(d1, d1_again)

        # --event-id overrides the deterministic id so an intentional second step can be added.
        s2 = self.ok("board", "step", "add", "--url", url, "--task", t1["task_id"],
                     "--title", "Do work", "--role", "implementer", "--event-id", "custom-ev-2")
        self.assertNotEqual(s2["step_id"], s1["step_id"])

        # Same step title on a second card gets a distinct deterministic event_id (includes path/task).
        t2 = self.ok("board", "card", "create", "--url", url, "--repo", str(self.repo), "--title", "Other Card")
        s_other = self.ok("board", "step", "add", "--url", url, "--task", t2["task_id"], "--title", "Do work", "--role", "implementer")
        self.assertTrue(s_other["step_id"].startswith(t2["task_id"]))

    def test_token_is_never_accepted_on_cli_and_missing_service_json_is_clear_error(self):
        # --token must be refused by argparse.
        bad = self.run_cli("board", "card", "show", "--url", self.service.origin, "--task", "T-1", "--token", "abc")
        self.assertNotEqual(bad.returncode, 0)

        # Missing service.json in an empty home gives a clean JSON error and never creates the file.
        empty_home = self.tmp / "empty-home"
        completed = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(empty_home),
             "board", "card", "show", "--url", self.service.origin, "--task", "T-1"],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)),
        )
        self.assertEqual(completed.returncode, 2)
        err = json.loads(completed.stderr)["error"]
        self.assertEqual(err["code"], "missing_token")
        self.assertFalse((empty_home / "service.json").exists())

    def test_step_add_help_mentions_machine_criteria_cli_only(self):
        completed = self.run_cli("board", "step", "add", "--help")
        self.assertEqual(completed.returncode, 0)
        self.assertIn("--accept-run", completed.stdout)


class BoardQuotaTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.token = board_signin.load_or_create(self.home)
        self.url = "http://127.0.0.1:8765"
        self.five_reset = "2026-12-13T08:00:00+00:00"
        self.weekly_reset = "2026-12-15T08:00:00+00:00"

    def _group(self, five=20, weekly=10):
        return {
            "five_hour": None if five is None else {"remaining": five, "resets_at": self.five_reset},
            "weekly": None if weekly is None else {"remaining": weekly, "resets_at": self.weekly_reset},
        }

    def _account(self, *groups, **extra):
        return {"name": "Codex", "enabled": True, "error": None, "groups": list(groups), **extra}

    def _response(self, *accounts):
        view = {"available": True, "accounts": list(accounts)}
        return json.dumps({"ok": True, "result": view}).encode(), "application/json"

    def _cli(self, *args):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["--home", str(self.home), "board", "quota", "--url", self.url, *args])
        return code, json.loads(stdout.getvalue() or stderr.getvalue())

    def _wait(self, *accounts, **kwargs):
        clock = FakeClock()
        with mock.patch.object(board_client, "_call", side_effect=[self._response(a) for a in accounts]) as call:
            result = board_client.quota(
                self.url, self.home, account="codex", wait=True,
                clock=clock.monotonic, sleep=clock.sleep, **kwargs,
            )
        self.assertEqual(call.call_count, len(accounts))
        return result, clock.sleeps

    def test_reads_quota_and_filters_by_name_ignoring_case(self):
        codex, other = self._account(self._group()), self._account(name="Other")
        with mock.patch.object(board_client, "_call", return_value=self._response(codex, other)) as call:
            self.assertEqual(self._cli(), (0, {"ok": True, "result": {"available": True, "accounts": [codex, other]}}))
            call.assert_called_once_with("GET", self.url, self.token, "/api/quota", client="cli")
            self.assertEqual(self._cli("--account", "cOdEx"), (0, {"ok": True, "result": {"available": True, "accounts": [codex]}}))

    def test_unknown_name_lists_known_names(self):
        with mock.patch.object(board_client, "_call", return_value=self._response(self._account(), self._account(name="Other"))):
            code, payload = self._cli("--account", "missing")
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "invalid_input")
        for name in ("missing", "Codex", "Other"):
            self.assertIn(name, payload["error"]["message"])

    def test_wait_returns_ready_immediately_at_threshold_or_with_one_window(self):
        for group in (self._group(), self._group(None, 10), self._group(20, None)):
            with self.subTest(group=group):
                account = self._account(group)
                result, sleeps = self._wait(account, timeout=0)
                self.assertEqual(result, {**account, "reason": "ready"})
                self.assertEqual(sleeps, [])

    def test_wait_polls_until_ready(self):
        ready = self._account(self._group())
        result, sleeps = self._wait(self._account(self._group(19)), ready)
        self.assertEqual(result, {**ready, "reason": "ready"})
        self.assertEqual(sleeps, [300])

    def test_weekly_below_minimum_prevents_readiness_even_with_full_five_hour(self):
        account = self._account(self._group(100, 9))
        result, _ = self._wait(account, timeout=0)
        self.assertEqual(result, {**account, "reason": "timeout", "ready_at": self.weekly_reset})

    def test_groups_cannot_combine_windows(self):
        account = self._account(self._group(100, 9), self._group(19, 100))
        result, _ = self._wait(account, timeout=0)
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(result["ready_at"], self.five_reset)

    def test_failed_or_empty_readings_keep_polling(self):
        ready = self._account(self._group())
        result, sleeps = self._wait(
            self._account(self._group(), error="failed"), self._account(),
            self._account(self._group(None, None)), ready, interval=2,
        )
        self.assertEqual(result, {**ready, "reason": "ready"})
        self.assertEqual(sleeps, [2, 2, 2])

    def test_disabled_and_unusable_accounts_are_not_ready(self):
        for status in ({"enabled": False}, {"usable": False}):
            with self.subTest(status=status):
                result, _ = self._wait(self._account(self._group(), **status), timeout=0)
                self.assertEqual(result["reason"], "timeout")
                self.assertIsNone(result["ready_at"])

    def test_timeout_uses_latest_reset_in_each_group_and_clips_sleep(self):
        account = self._account(self._group(19, 9))
        result, sleeps = self._wait(account, account, account, timeout=5, interval=3)
        self.assertEqual(sleeps, [3, 2])
        self.assertEqual(result, {**account, "reason": "timeout", "ready_at": self.weekly_reset})
        with mock.patch.object(board_client, "_call", return_value=self._response(account)):
            self.assertEqual(self._cli("--wait", "--account", "Codex", "--timeout", "0"),
                             (3, {"ok": False, "result": result}))

    def test_timeout_estimate_is_unknown_if_a_required_reset_is_missing(self):
        group = self._group(19, 9)
        group["weekly"]["resets_at"] = None
        account = self._account(group)
        result, _ = self._wait(account, timeout=0)
        self.assertEqual(result["reason"], "timeout")
        self.assertIsNone(result["ready_at"])

    def test_wait_respects_custom_thresholds_at_range_limits(self):
        account = self._account(self._group(99, 0))
        ready = self._account(self._group(100, 0))
        result, sleeps = self._wait(account, ready, min_five_hour=100, min_weekly=0)
        self.assertEqual(result, {**ready, "reason": "ready"})
        self.assertEqual(sleeps, [300])

    def test_invalid_arguments_fail_before_request(self):
        with mock.patch.object(board_client, "_call") as call:
            for flag, value in (("--timeout", "-1"), ("--timeout", "nan"),
                                ("--interval", "0"), ("--interval", "inf"),
                                ("--min-five-hour", "101"), ("--min-weekly", "-1")):
                with self.subTest(flag=flag):
                    code, payload = self._cli("--account", "Codex", "--wait", flag, value)
                    self.assertEqual(code, 2)
                    self.assertEqual(payload["error"]["code"], "invalid_input")
                    self.assertIn(flag, payload["error"]["message"])
            call.assert_not_called()

    def test_wait_requires_an_account(self):
        with mock.patch.object(board_client, "_call") as call:
            code, payload = self._cli("--wait")
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "invalid_input")
        self.assertIn("--account", payload["error"]["message"])
        call.assert_not_called()


class BoardWaitClockTest(TempDirTestCase):
    """Unit tests for board_client.wait_attempt with an injectable fake clock/sleep."""

    def setUp(self):
        super().setUp()
        self.token = board_signin.load_or_create(self.home)

    def _run_wait(self, responses: list[dict], *, timeout: float = 30.0, interval: float = 10.0, **options):
        from agent_handoff import board_client

        clock = FakeClock()
        it = iter(responses)
        calls: list[tuple[str, str, str, str]] = []

        def fake_call(method, url, token, path, body=None, client=None):
            calls.append((method, url, token, path))
            payload = {"ok": True, "result": next(it)}
            return json.dumps(payload).encode("utf-8"), "application/json"

        with mock.patch.object(board_client, "_call", side_effect=fake_call):
            result = board_client.wait_attempt(
                "http://127.0.0.1:8765",
                self.home,
                "AT-7",
                timeout=timeout,
                interval=interval,
                clock=clock.monotonic,
                sleep=clock.sleep,
                **options,
            )
        return result, clock, calls

    def test_wait_returns_finished_for_all_terminal_states(self):
        for state in ("succeeded", "failed", "cancelled", "unknown_sent"):
            result, clock, calls = self._run_wait(
                [
                    {"attempt_id": "AT-7", "state": "running", "messages": []},
                    {"attempt_id": "AT-7", "state": state, "messages": []},
                ],
                timeout=100,
                interval=10,
            )
            self.assertEqual(result["reason"], "finished")
            self.assertEqual(result["state"], state)
            self.assertEqual(clock.sleeps, [10])
            self.assertEqual(len(calls), 2)

    def test_wait_returns_needs_reply_on_open_question_or_escalation(self):
        for msg_type in ("question", "escalation"):
            msg = {"message_id": "m-1", "type": msg_type, "body": "Need input"}
            result, clock, _ = self._run_wait(
                [
                    {"attempt_id": "AT-7", "state": "running", "messages": []},
                    {"attempt_id": "AT-7", "state": "running", "messages": [msg]},
                ],
                timeout=100,
                interval=10,
            )
            self.assertEqual(result["reason"], "needs_reply")
            self.assertEqual(result["messages"], [msg])
            self.assertEqual(clock.sleeps, [10])

    def test_wait_reports_an_open_message_before_an_unsure_send(self):
        msg = {"message_id": "m-1", "type": "escalation", "body": "answer the trust prompt"}
        result, clock, _ = self._run_wait([{"attempt_id": "AT-7", "state": "unknown_sent", "messages": [msg]}])
        self.assertEqual((result["reason"], clock.sleeps), ("needs_reply", []))

    def test_wait_passes_over_seen_messages_and_the_unsure_send_they_explain(self):
        seen = {"message_id": "m-1", "type": "escalation", "body": "answer the trust prompt"}
        new = {"message_id": "m-2", "type": "question", "body": "Which branch?"}
        waiting = {"attempt_id": "AT-7", "state": "unknown_sent", "messages": [seen]}
        cleared = {"attempt_id": "AT-7", "state": "unknown_sent", "messages": []}  # inbox and state update apart
        running = {"attempt_id": "AT-7", "state": "running", "messages": [seen]}

        done = {"attempt_id": "AT-7", "state": "succeeded", "messages": []}
        result, clock, _ = self._run_wait([waiting, cleared, running, done], timeout=100, seen=["m-1"])
        self.assertEqual((result["reason"], result["state"], len(clock.sleeps)), ("finished", "succeeded", 3))

        asked = {**running, "messages": [seen, new]}
        result, clock, _ = self._run_wait([running, asked], timeout=100, seen=["m-1"])
        self.assertEqual((result["reason"], len(clock.sleeps)), ("needs_reply", 1))
        self.assertEqual(result["new_messages"], ["m-2"])

    def test_wait_with_a_seen_message_still_times_out(self):
        seen = {"message_id": "m-1", "type": "question", "body": "?"}
        result, _, _ = self._run_wait(
            [{"attempt_id": "AT-7", "state": "running", "messages": [seen]}] * 3, timeout=20, seen=["m-1"])
        self.assertEqual(result["reason"], "timeout")

    def test_the_command_line_passes_every_seen_message(self):
        from agent_handoff import board_client

        with mock.patch.object(board_client, "wait_attempt", return_value={"reason": "finished"}) as wait:
            with mock.patch("builtins.print"):
                cli.main(["--home", str(self.home), "board", "wait", "--attempt", "AT-7", "--seen", "m-1", "--seen", "m-2"])
        self.assertEqual(wait.call_args.kwargs["seen"], ["m-1", "m-2"])

    def test_wait_returns_timeout_and_cli_exits_3(self):
        running = {"attempt_id": "AT-7", "state": "running", "messages": []}
        result, clock, calls = self._run_wait([running] * 4, timeout=25, interval=10)
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(result["state"], "running")
        self.assertEqual(clock.sleeps, [10, 10, 5])
        self.assertEqual(len(calls), 4)

        # CLI main() exits 3 on timeout and prints the JSON result on stdout.
        from agent_handoff import board_client

        buf_out = []
        with mock.patch.object(board_client, "wait_attempt", return_value=result):
            with mock.patch("builtins.print", side_effect=lambda s, **kw: buf_out.append((s, kw))):
                code = cli.main(["--home", str(self.home), "board", "wait", "--attempt", "AT-7"])
        self.assertEqual(code, 3)
        self.assertEqual(len(buf_out), 1)
        payload = json.loads(buf_out[0][0])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["result"]["reason"], "timeout")

    def test_url_precedence_and_deterministic_event_id(self):
        from agent_handoff import board_client

        # Default URL when neither --url nor AGENT_HANDOFF_URL is set.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_HANDOFF_URL", None)
            base, tok = board_client._settings(None, self.home)
            self.assertEqual(base, "http://127.0.0.1:8765")
            self.assertEqual(tok, self.token)

            os.environ["AGENT_HANDOFF_URL"] = "http://127.0.0.1:9999/"
            base_env, _ = board_client._settings(None, self.home)
            self.assertEqual(base_env, "http://127.0.0.1:9999")

            base_flag, _ = board_client._settings("http://127.0.0.1:8888/", self.home)
            self.assertEqual(base_flag, "http://127.0.0.1:8888")

        ev1 = board_client.deterministic_event_id("step-add", "/api/tasks/T-1/steps", {"title": "A", "role": "implementer"})
        ev2 = board_client.deterministic_event_id("step-add", "/api/tasks/T-1/steps", {"role": "implementer", "title": "A"})
        ev_other_task = board_client.deterministic_event_id("step-add", "/api/tasks/T-2/steps", {"title": "A", "role": "implementer"})
        self.assertEqual(ev1, ev2)
        self.assertNotEqual(ev1, ev_other_task)
        self.assertEqual(board_client.deterministic_event_id("step-add", "/api/tasks/T-1/steps", {}, override="my-id"), "my-id")

    def test_corrupt_service_json_error_never_leaks_token_text(self):
        from agent_handoff import board_client
        from agent_handoff.remote_client import RemoteError

        bad_home = self.tmp / "corrupt-home"
        bad_home.mkdir()
        sentinel = "super-sensitive-value-9876543210"
        (bad_home / "service.json").write_text(f'{{"user_token": "{sentinel}"', encoding="utf-8")
        with self.assertRaises(RemoteError) as raised:
            board_client._read_user_token(bad_home)
        self.assertEqual(raised.exception.code, "missing_token")
        self.assertNotIn(sentinel, raised.exception.message)

    def test_send_step_uses_adapter_for_profile_and_pool_host(self):
        from agent_handoff import board_client

        registry = AgentRegistry(self.home / "agents.json")
        registry.add(AgentProfile(name="orca-one", agent_cli="codex", host="orca", model="gpt-6-luna", pool="orcapool"))
        registry.add(AgentProfile(name="claude-sub", agent_cli="claude", host="subprocess", model="claude-sonnet-4-6", pool="subpool"))

        sent_bodies: list[dict] = []

        def fake_call(method, url, token, path, body=None, client=None):
            sent_bodies.append(body)
            return json.dumps({"ok": True, "result": {"attempt_ids": ["AT-1"]}}).encode("utf-8"), "application/json"

        with mock.patch.object(board_client, "_call", side_effect=fake_call):
            board_client.send_step("http://127.0.0.1:8765", self.home, "T-1", "T-1-S1", "orca-one", "none", "go")
            board_client.send_step("http://127.0.0.1:8765", self.home, "T-1", "T-1-S1", "pool:orcapool", "none", "go")
            board_client.send_step("http://127.0.0.1:8765", self.home, "T-1", "T-1-S1", "claude-sub", "none", "go")
            board_client.send_step("http://127.0.0.1:8765", self.home, "T-1", "T-1-S1", "pool:subpool", "none", "go")
            board_client.send_step("http://127.0.0.1:8765", self.home, "T-1", "T-1-S1", "unknown-agent", "none", "go")

        self.assertEqual(
            [b["target"]["adapter"] for b in sent_bodies],
            ["orca-orchestration", "orca-orchestration", "subprocess", "subprocess", "orca-orchestration"],
        )


if __name__ == "__main__":
    unittest.main()
