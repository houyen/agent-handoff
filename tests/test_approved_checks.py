"""Tests for approved per-repo check commands selectable over HTTP and `board step add --accept-check`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from file_transport import FileTransport
from support import SRC, TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff import board_signin, views
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import InvalidInput
from agent_handoff.service import AgentHandoffService

PY = sys.executable


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PY, "-m", "agent_handoff", "--home", str(home), *args],
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=str(SRC)),
    )


class ApprovedChecksTest(ServiceCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        self.repo_a = make_git_repo(self.tmp, "repo-a")
        self.repo_b = make_git_repo(self.tmp, "repo-b")
        self.service = AgentHandoffService(self.home, persistent_token=True)
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.token = self.service.user_token
        self.task_a = self.seed.create_task(self.repo_a, "Task A")["task_id"]
        self.task_b = self.seed.create_task(self.repo_b, "Task B")["task_id"]

    def test_note_add_with_run_stores_command_and_card_lists_label_only(self):
        cmd = f"{PY} -c \"print('unit-ok')\""
        done = _run_cli(
            self.home, "note", "add", "--repo", str(self.repo_a),
            "--kind", "tool", "--key", "check:unit", "--summary", "full unit suite",
            "--run", cmd,
        )
        self.assertEqual(done.returncode, 0, done.stderr)

        # Stored as a JSON list in repo_notes.command_json.
        row = self.seed.store.conn.execute(
            "SELECT command_json FROM repo_notes WHERE note_key = 'check:unit' AND active = 1"
        ).fetchone()
        self.assertEqual(json.loads(row["command_json"]), [PY, "-c", "print('unit-ok')"])

        # Card detail for repo_a lists key + label ONLY (never the command itself).
        detail_a = self.result("GET", f"/api/tasks/{self.task_a}")
        self.assertEqual(detail_a["checks"], [{"key": "check:unit", "label": "full unit suite"}])
        self.assertNotIn("unit-ok", json.dumps(detail_a))
        self.assertNotIn("command_json", json.dumps(detail_a))

        # Card detail for repo_b does not see repo_a's checks.
        detail_b = self.result("GET", f"/api/tasks/{self.task_b}")
        self.assertEqual(detail_b["checks"], [])

        # Replacing check:unit updates the active note and keeps only active checks on the card.
        done2 = _run_cli(
            self.home, "note", "add", "--repo", str(self.repo_a),
            "--kind", "tool", "--key", "check:unit", "--summary", "updated unit suite",
            "--run", f"{PY} -c \"print('v2')\"",
        )
        self.assertEqual(done2.returncode, 0, done2.stderr)
        detail_a2 = self.result("GET", f"/api/tasks/{self.task_a}")
        self.assertEqual(detail_a2["checks"], [{"key": "check:unit", "label": "updated unit suite"}])

        # Replacing check:unit without --run deactivates the runnable check so it is no longer listed or resolvable.
        done3 = _run_cli(
            self.home, "note", "add", "--repo", str(self.repo_a),
            "--kind", "tool", "--key", "check:unit", "--summary", "disabled unit suite",
        )
        self.assertEqual(done3.returncode, 0, done3.stderr)
        self.assertEqual(self.result("GET", f"/api/tasks/{self.task_a}")["checks"], [])
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{self.task_a}/steps",
                {
                    "title": "Should fail",
                    "role": "implementer",
                    "event_id": "ev-deactivated",
                    "acceptance": [{"check": "machine", "text": "unit", "command": "check:unit"}],
                },
                status=400,
            ),
            "unknown_check",
        )

    def test_run_only_allowed_with_tool_kind_and_check_key(self):
        # Non-check: key refused
        r1 = _run_cli(
            self.home, "note", "add", "--repo", str(self.repo_a),
            "--kind", "tool", "--key", "linter", "--summary", "lint",
            "--run", f"{PY} -c pass",
        )
        self.assertEqual(r1.returncode, 2)
        # Convention kind refused
        r2 = _run_cli(
            self.home, "note", "add", "--repo", str(self.repo_a),
            "--kind", "convention", "--key", "check:unit", "--summary", "unit",
            "--run", f"{PY} -c pass",
        )
        self.assertEqual(r2.returncode, 2)
        # Bare check: key refused
        r3 = _run_cli(
            self.home, "note", "add", "--repo", str(self.repo_a),
            "--kind", "tool", "--key", "check:", "--summary", "empty",
            "--run", f"{PY} -c pass",
        )
        self.assertEqual(r3.returncode, 2)
        # Direct Board call also refuses
        with self.assertRaises(InvalidInput):
            self.seed.add_repo_note(self.repo_a, "tool", "plain", "summary", run=[PY, "-c", "pass"])

    def test_http_step_with_command_resolves_and_runs_like_accept_run(self):
        self.seed.add_repo_note(
            self.repo_a, "tool", "check:pass", "passing check", run=[PY, "-c", "print('ran-ok')"]
        )
        self.seed.add_repo_note(
            self.repo_a, "tool", "check:fail", "failing check", run=[PY, "-c", "import sys; sys.exit(4)"]
        )

        created = self.result(
            "POST",
            f"/api/tasks/{self.task_a}/steps",
            {
                "title": "Verify code",
                "role": "implementer",
                "event_id": "ev-step-1",
                "acceptance": [
                    {"check": "machine", "text": "passing check", "command": "check:pass"},
                    {"check": "machine", "text": "failing check", "command": "check:fail"},
                    {"check": "human", "text": "readable diff"},
                ],
            },
        )
        step = self.seed.get_task(self.task_a)["steps"][-1]
        self.assertEqual(step["step_id"], created["step_id"])
        self.assertEqual(
            step["acceptance"],
            [
                {"text": "passing check", "check": "machine", "run": [PY, "-c", "print('ran-ok')"]},
                {"text": "failing check", "check": "machine", "run": [PY, "-c", "import sys; sys.exit(4)"]},
                {"text": "readable diff", "check": "human"},
            ],
        )

        # Now run the step through Dispatcher and verify run_checks executes both commands.
        transport = FileTransport(self.tmp / "transport")
        transport.set_targets({"agent-1": "claude_agent"})
        dispatcher = Dispatcher(self.seed, {"file": transport}, worker_id="w1")
        intent = self.seed.submit_intent(
            task_id=self.task_a,
            step_id=step["step_id"],
            target={"adapter": "file", "session_ref": "agent-1"},
        )
        dispatcher.run_once()
        attempt_id = self.seed.get_intent(intent["intent_key"])["attempts"][-1]["attempt_id"]
        self.seed.complete_attempt(attempt_id, "succeeded", {"via": "test"})
        dispatcher.run_checks()
        checks = self.seed.get_attempt(attempt_id)["checks"]
        self.assertEqual([c["status"] for c in checks], ["passed", "failed", "human"])
        self.assertIn("ran-ok", checks[0]["tail"])
        self.assertEqual(checks[1]["exit"], 4)

    def test_unknown_key_is_refused_with_400_unknown_check_and_run_stays_refused(self):
        self.seed.add_repo_note(
            self.repo_b, "tool", "check:other", "other repo check", run=[PY, "-c", "pass"]
        )
        # Missing check key
        code = self.error_code(
            "POST",
            f"/api/tasks/{self.task_a}/steps",
            {
                "title": "Bad",
                "role": "implementer",
                "event_id": "ev-unknown-1",
                "acceptance": [{"check": "machine", "text": "missing", "command": "check:nope"}],
            },
            status=400,
        )
        self.assertEqual(code, "unknown_check")

        # Check registered only on repo_b cannot be used on task_a
        code_cross = self.error_code(
            "POST",
            f"/api/tasks/{self.task_a}/steps",
            {
                "title": "Cross repo",
                "role": "implementer",
                "event_id": "ev-unknown-2",
                "acceptance": [{"check": "machine", "text": "other", "command": "check:other"}],
            },
            status=400,
        )
        self.assertEqual(code_cross, "unknown_check")

        # Raw `run` from HTTP stays refused
        code_run = self.error_code(
            "POST",
            f"/api/tasks/{self.task_a}/steps",
            {
                "title": "Raw run",
                "role": "implementer",
                "event_id": "ev-raw-run",
                "acceptance": [{"check": "machine", "text": "raw", "run": [PY, "-c", "pass"]}],
            },
            status=400,
        )
        self.assertEqual(code_run, "invalid_input")

        # `command` on a human check is refused
        self.seed.add_repo_note(self.repo_a, "tool", "check:unit", "unit", run=[PY, "-c", "pass"])
        code_human = self.error_code(
            "POST",
            f"/api/tasks/{self.task_a}/steps",
            {
                "title": "Human with command",
                "role": "implementer",
                "event_id": "ev-human-cmd",
                "acceptance": [{"check": "human", "text": "wrong", "command": "check:unit"}],
            },
            status=400,
        )
        self.assertEqual(code_human, "invalid_input")

    def test_board_step_add_accept_check_repeatable(self):
        self.seed.add_repo_note(self.repo_a, "tool", "check:unit", "unit suite", run=[PY, "-c", "print('u')"])
        self.seed.add_repo_note(self.repo_a, "tool", "check:lint", "lint check", run=[PY, "-c", "print('l')"])

        done = _run_cli(
            self.home, "board", "step", "add",
            "--url", self.service.origin,
            "--task", self.task_a,
            "--title", "Build feature",
            "--role", "implementer",
            "--accept", "clean diff:human",
            "--accept-check", "unit tests pass|check:unit",
            "--accept-check", "linter passes|check:lint",
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        step = self.seed.get_task(self.task_a)["steps"][-1]
        self.assertEqual(
            step["acceptance"],
            [
                {"text": "clean diff", "check": "human"},
                {"text": "unit tests pass", "check": "machine", "run": [PY, "-c", "print('u')"]},
                {"text": "linter passes", "check": "machine", "run": [PY, "-c", "print('l')"]},
            ],
        )

        # Malformed --accept-check without pipe is refused
        bad = _run_cli(
            self.home, "board", "step", "add",
            "--url", self.service.origin,
            "--task", self.task_a,
            "--title", "Bad",
            "--role", "implementer",
            "--accept-check", "missing-pipe",
        )
        self.assertEqual(bad.returncode, 2)

        # Unknown check via board step add returns unknown_check error
        unknown = _run_cli(
            self.home, "board", "step", "add",
            "--url", self.service.origin,
            "--task", self.task_a,
            "--title", "Unknown",
            "--role", "implementer",
            "--accept-check", "missing|check:does-not-exist",
        )
        self.assertEqual(unknown.returncode, 2)
        self.assertEqual(json.loads(unknown.stderr)["error"]["code"], "unknown_check")
