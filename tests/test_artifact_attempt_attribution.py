"""Tests for per-attempt artifact version attribution, lookup, display, collision warnings, and migration 011."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from orchestration_fake import FakeOrchestration
from support import SRC, TempDirTestCase, make_git_repo
from test_account_pool import ByCommand, USAGE_AGY, USAGE_AGY2
from test_model_routing import ROLE_TIERS, TIERS

from agent_handoff import board_signin
from agent_handoff import store as store_mod
from agent_handoff import views
from agent_handoff.agent_quota import QuotaReader
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import InvalidInput, NotFound
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_worker_transport import OrcaWorkerTransport
from agent_handoff.service import AgentHandoffService, profile_targets
from agent_handoff.worktree_manager import WorktreeManager


class ArtifactAttemptBoardTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(self.repo, "Parallel researchers")["task_id"]
        self.step1 = self.board.add_step(self.task, "Part 1", "researcher")["step_id"]
        self.step2 = self.board.add_step(self.task, "Part 2", "researcher")["step_id"]

    def _enqueue(self, step_id: str, session_ref: str) -> str:
        res = self.board.submit_intent(
            self.task, step_id, {"adapter": "orca-orchestration", "session_ref": session_ref}
        )
        return res["attempt_ids"][0]

    def _write(self, relname: str, text: str) -> Path:
        path = self.tmp / relname
        path.write_text(text, encoding="utf-8")
        return path

    def test_legacy_null_attempt_id_is_still_readable_and_does_not_trigger_collision(self) -> None:
        legacy_file = self._write("out.json", '{"legacy": true}\n')
        v1 = self.board.add_artifact(self.task, legacy_file, "data_file", name="out.json", created_by="unknown")
        self.assertIsNone(v1["attempt_id"])

        opened = self.board.open_artifact(v1["artifact_id"])
        self.assertIsNone(opened["attempt_id"])
        self.assertEqual(Path(opened["path"]).read_text(encoding="utf-8"), '{"legacy": true}\n')
        self.assertEqual(
            Path(self.board.open_artifact(v1["artifact_id"], version=1)["path"]).read_text(encoding="utf-8"),
            '{"legacy": true}\n',
        )

        detail = views.card_detail(self.board, self.task)
        self.assertIsNone(detail["artifacts"][0]["attempt_id"])
        self.assertIsNone(detail["artifacts"][0]["versions"][0]["attempt_id"])

        attempt = self._enqueue(self.step1, "agy")
        with self.assertRaises(NotFound) as missing:
            self.board.open_artifact(v1["artifact_id"], attempt_id=attempt)
        self.assertIn(attempt, str(missing.exception))

        new_file = self._write("out_new.json", '{"part": 1}\n')
        v2 = self.board.add_artifact(
            self.task, new_file, "data_file", name="out.json", created_by="researcher", attempt_id=attempt
        )
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["attempt_id"], attempt)
        self.assertEqual(views.card_detail(self.board, self.task)["comments"], [])

    def test_collision_warning_recorded_once_on_card_and_log(self) -> None:
        at1 = self._enqueue(self.step1, "agy")
        at2 = self._enqueue(self.step2, "agy2")
        self.board.transition_attempt(at1, "claimed", {"via": "test"}, expected_state="queued")
        self.board.transition_attempt(at1, "running", {"via": "test"}, expected_state="claimed")
        self.board.transition_attempt(at2, "claimed", {"via": "test"}, expected_state="queued")
        self.board.transition_attempt(at2, "running", {"via": "test"}, expected_state="claimed")

        f1 = self._write("p1.json", '{"part": 1}\n')
        f1b = self._write("p1b.json", '{"part": "1b"}\n')
        f2 = self._write("p2.json", '{"part": 2}\n')
        f2b = self._write("p2b.json", '{"part": "2b"}\n')

        with self.assertLogs("agent_handoff.board", level="WARNING") as logs:
            v1 = self.board.add_artifact(
                self.task, f1, "data_file", name="out.json", created_by="researcher", attempt_id=at1
            )
            self.board.add_artifact(
                self.task, f1b, "data_file", name="out.json", created_by="researcher", attempt_id=at1
            )
            self.board.add_artifact(
                self.task, f2, "data_file", name="out.json", created_by="researcher", attempt_id=at2
            )
            self.board.add_artifact(
                self.task, f2b, "data_file", name="out.json", created_by="researcher", attempt_id=at2
            )
            # Even if AT-1 writes again later, the pair {AT-1, AT-2} emits only one warning.
            self.board.add_artifact(
                self.task, f1, "data_file", name="out.json", created_by="researcher", attempt_id=at1
            )

        self.assertEqual(len(logs.records), 1)
        log_msg = logs.records[0].getMessage()
        self.assertIn(at1, log_msg)
        self.assertIn(at2, log_msg)
        self.assertIn("out.json", log_msg)

        comments = views.card_detail(self.board, self.task)["comments"]
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]["author"], "system")
        self.assertEqual(comments[0]["author_kind"], "system")
        self.assertIn(at1, comments[0]["body"])
        self.assertIn(at2, comments[0]["body"])
        self.assertIn("out.json", comments[0]["body"])

        usage_rows = self.board.store.conn.execute(
            "SELECT attempt_id, outcome FROM usage_events WHERE task_id = ? AND event = 'artifact_collision'",
            (self.task,),
        ).fetchall()
        self.assertEqual([(r["attempt_id"], r["outcome"]) for r in usage_rows], [(at2, "collision")])

        # Same content from a different attempt still records a version attributed to that attempt.
        at3 = self._enqueue(self.step1, "agy3")
        same_bytes = self._write("same.json", '{"part": 1}\n')
        v6 = self.board.add_artifact(
            self.task, same_bytes, "data_file", name="out.json", created_by="researcher", attempt_id=at3
        )
        self.assertEqual(v6["version"], 6)
        self.assertEqual(self.board.open_artifact(v1["artifact_id"], attempt_id=at3)["version"], 6)

    def test_cancelled_previous_attempt_does_not_emit_collision_warning(self) -> None:
        at1 = self._enqueue(self.step1, "agy")
        f1 = self._write("p1.json", '{"part": 1}\n')
        self.board.add_artifact(self.task, f1, "data_file", name="out.json", attempt_id=at1)
        self.board.transition_attempt(at1, "cancelled", {"via": "test"})

        at2 = self._enqueue(self.step2, "agy2")
        f2 = self._write("p2.json", '{"part": 2}\n')
        self.board.add_artifact(self.task, f2, "data_file", name="out.json", attempt_id=at2)
        self.assertEqual(views.card_detail(self.board, self.task)["comments"], [])

    def test_attempt_belonging_to_different_task_is_rejected(self) -> None:
        other_task = self.board.create_task(self.repo, "Other card")["task_id"]
        other_step = self.board.add_step(other_task, "Other", "researcher")["step_id"]
        other_attempt = self.board.submit_intent(
            other_task, other_step, {"adapter": "orca-orchestration", "session_ref": "agy"}
        )["attempt_ids"][0]
        f1 = self._write("p1.json", '{"x": 1}\n')
        with self.assertRaises(InvalidInput):
            self.board.add_artifact(self.task, f1, "data_file", attempt_id=other_attempt)

    def test_migration_011_on_existing_v10_database_with_data(self) -> None:
        from agent_handoff.blobs import store_blob

        v10_home = self.tmp / "v10-home"
        v10_migrations = self.tmp / "migrations-v10"
        v10_migrations.mkdir()
        for path in sorted(store_mod.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            if int(path.name[:3]) <= 10:
                shutil.copy2(path, v10_migrations / path.name)

        sample = self._write("legacy-out.json", '{"v": 1}\n')
        with (
            patch.object(store_mod, "SCHEMA_VERSION", 10),
            patch.object(store_mod, "MIGRATIONS_DIR", v10_migrations),
        ):
            old_board = Board(v10_home)
            try:
                self.assertEqual(old_board.store.conn.execute("PRAGMA user_version").fetchone()[0], 10)
                t = old_board.create_task(self.repo, "Before v11")["task_id"]
                s = old_board.add_step(t, "Step", "researcher")["step_id"]
                blob = store_blob(old_board.store, sample)
                with old_board.store.transaction() as conn:
                    conn.execute(
                        "INSERT INTO artifacts (artifact_id, task_id, name, kind, created_at)"
                        " VALUES ('A-1', ?, 'out.json', 'data_file', '2026-12-16T00:00:00+00:00')",
                        (t,),
                    )
                    conn.execute(
                        "INSERT INTO artifact_versions"
                        " (artifact_id, version, sha256, size_bytes, created_by, created_at)"
                        " VALUES ('A-1', 1, ?, ?, 'researcher', '2026-12-16T00:00:00+00:00')",
                        (blob.sha256, blob.size_bytes),
                    )
                art = {"artifact_id": "A-1"}
            finally:
                old_board.close()

        upgraded = Board(v10_home)
        try:
            self.assertEqual(upgraded.store.conn.execute("PRAGMA user_version").fetchone()[0], store_mod.SCHEMA_VERSION)
            cols = {r["name"] for r in upgraded.store.conn.execute("PRAGMA table_info(artifact_versions)")}
            self.assertIn("attempt_id", cols)

            opened = upgraded.open_artifact(art["artifact_id"])
            self.assertIsNone(opened["attempt_id"])
            self.assertEqual(Path(opened["path"]).read_text(encoding="utf-8"), '{"v": 1}\n')

            detail = views.card_detail(upgraded, t)
            self.assertIsNone(detail["artifacts"][0]["versions"][0]["attempt_id"])

            at = upgraded.submit_intent(t, s, {"adapter": "orca-orchestration", "session_ref": "agy"})[
                "attempt_ids"
            ][0]
            sample2 = self._write("new-out.json", '{"v": 2}\n')
            v2 = upgraded.add_artifact(t, sample2, "data_file", name="out.json", created_by="researcher", attempt_id=at)
            self.assertEqual(v2["version"], 2)
            self.assertEqual(v2["attempt_id"], at)
            self.assertEqual(
                Path(upgraded.open_artifact(art["artifact_id"], attempt_id=at)["path"]).read_text(encoding="utf-8"),
                '{"v": 2}\n',
            )
        finally:
            upgraded.close()


class ArtifactAttemptCliAndServiceTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.registry = AgentRegistry(self.home / "agents.json")
        self.registry.add(
            AgentProfile(
                name="agy",
                orca_agent="antigravity",
                model="gemini-3.8-flash-high",
                pool="antigravity",
                model_tiers=TIERS,
                role_tiers=ROLE_TIERS,
            )
        )
        self.registry.add(
            AgentProfile(
                name="agy2",
                orca_agent="antigravity",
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
        reader = QuotaReader(
            ByCommand({"agy": USAGE_AGY, "agy2": USAGE_AGY2}),
            clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
        )
        orca_cli = OrcaCli(binary="/fake/orca", runner=self.orca)
        transport = OrcaWorkerTransport(
            orca_cli,
            self.registry,
            namespace="ns",
            quota=reader,
            clock=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
        )
        self.service = AgentHandoffService(
            self.home,
            port=0,
            dispatcher_factory=lambda board: Dispatcher(
                board,
                {"orca-orchestration": transport},
                worker_id="svc",
                worktrees=WorktreeManager(board, orca_cli, namespace="ns"),
            ),
            targets_provider=lambda: {
                "available": True,
                "note": "",
                "targets": profile_targets(self.registry, quota=reader),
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

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AGENT_HANDOFF_URL", "AGENT_HANDOFF_HOME", "AGENT_HANDOFF_TOKEN")
        }
        env["PYTHONPATH"] = str(SRC)
        cmd = [sys.executable, "-m", "agent_handoff", "--home", str(self.home), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=env)

    def ok(self, *args: str) -> dict:
        completed = self.run_cli(*args)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        return payload["result"]

    def _dispatch_step(self, task_id: str, step_id: str, session_ref: str) -> str:
        sent = self.ok(
            "board", "send", "--url", self.service.origin,
            "--task", task_id, "--step", step_id,
            "--target", session_ref, "--isolation", "none",
            "--text", f"run {step_id}",
        )
        self.service._run_dispatcher()
        return sent["attempt_ids"][0]

    def _remote_add(self, attempt_id: str, file_path: Path, *, kind: str = "data_file", name: str | None = None) -> dict:
        token = self.seed.write_capability(self.seed.get_attempt(attempt_id)["task_id"], attempt_id, "researcher")
        args = [
            "remote", "artifact", "add",
            "--url", self.service.origin, "--token", token,
            "--attempt", attempt_id, "--file", str(file_path), "--kind", kind,
        ]
        if name is not None:
            args += ["--name", name]
        return self.ok(*args)

    def test_two_attempts_same_card_submit_same_filename_and_cli_reads_each(self) -> None:
        task_id = self.ok(
            "board", "card", "create", "--url", self.service.origin,
            "--repo", str(self.repo), "--title", "F9 parallel outputs",
        )["task_id"]
        step1 = self.ok(
            "board", "step", "add", "--url", self.service.origin,
            "--task", task_id, "--title", "Part 1", "--role", "researcher",
        )["step_id"]
        step2 = self.ok(
            "board", "step", "add", "--url", self.service.origin,
            "--task", task_id, "--title", "Part 2", "--role", "researcher",
        )["step_id"]
        step3 = self.ok(
            "board", "step", "add", "--url", self.service.origin,
            "--task", task_id, "--title", "Part 3", "--role", "researcher",
        )["step_id"]

        at1 = self._dispatch_step(task_id, step1, "agy")
        at2 = self._dispatch_step(task_id, step2, "agy2")
        at3 = self._dispatch_step(task_id, step3, "agy")

        f1_v1 = self.tmp / "at1-v1.json"
        f1_v1.write_text('{"attempt": 1, "v": 1}\n', encoding="utf-8")
        f1_v2 = self.tmp / "at1-v2.json"
        f1_v2.write_text('{"attempt": 1, "v": 2}\n', encoding="utf-8")
        f2_v1 = self.tmp / "at2-v1.json"
        f2_v1.write_text('{"attempt": 2, "v": 1}\n', encoding="utf-8")

        res1 = self._remote_add(at1, f1_v1, name="out.json")
        res2 = self._remote_add(at1, f1_v2, name="out.json")
        self.seed.complete_attempt(at1, "succeeded", {"via": "test"})
        res3 = self._remote_add(at2, f2_v1, name="out.json")
        self.seed.complete_attempt(at2, "succeeded", {"via": "test"})

        artifact_id = res1["artifact_id"]
        self.assertEqual((res1["version"], res2["version"], res3["version"]), (1, 2, 3))
        self.assertEqual(res2["artifact_id"], artifact_id)
        self.assertEqual(res3["artifact_id"], artifact_id)

        get_base = ("board", "artifact", "get", "--url", self.service.origin, "--artifact", artifact_id)
        got_at1 = self.run_cli(*get_base, "--attempt", at1)
        self.assertEqual(got_at1.returncode, 0, got_at1.stderr)
        self.assertEqual(got_at1.stdout, '{"attempt": 1, "v": 2}\n')

        got_at2 = self.run_cli(*get_base, "--attempt", at2)
        self.assertEqual(got_at2.returncode, 0, got_at2.stderr)
        self.assertEqual(got_at2.stdout, '{"attempt": 2, "v": 1}\n')

        got_latest = self.run_cli(*get_base)
        self.assertEqual(got_latest.returncode, 0, got_latest.stderr)
        self.assertEqual(got_latest.stdout, '{"attempt": 2, "v": 1}\n')

        got_v1 = self.run_cli(*get_base, "--version", "1")
        self.assertEqual(got_v1.returncode, 0, got_v1.stderr)
        self.assertEqual(got_v1.stdout, '{"attempt": 1, "v": 1}\n')

        out_path = self.tmp / "saved-at1.json"
        saved = self.ok(*get_base, "--attempt", at1, "--output", str(out_path))
        self.assertEqual(saved["attempt_id"], at1)
        self.assertEqual(out_path.read_text(encoding="utf-8"), '{"attempt": 1, "v": 2}\n')

        missing = self.run_cli(*get_base, "--attempt", at3)
        self.assertEqual(missing.returncode, 2)
        err = json.loads(missing.stderr)["error"]
        self.assertEqual(err["code"], "not_found")
        self.assertIn(at3, err["message"])

        both = self.run_cli(*get_base, "--version", "1", "--attempt", at1)
        self.assertEqual(both.returncode, 2)
        self.assertEqual(json.loads(both.stderr)["error"]["code"], "invalid_input")

        card = self.ok("board", "card", "show", "--url", self.service.origin, "--task", task_id)
        self.assertEqual(len(card["artifacts"]), 1)
        artifact = card["artifacts"][0]
        self.assertEqual(artifact["attempt_id"], at2)
        versions = artifact["versions"]
        self.assertEqual([(v["version"], v["attempt_id"]) for v in versions], [(1, at1), (2, at1), (3, at2)])
        for ver in versions:
            self.assertTrue(ver["created_at"])

        collision_comments = [c for c in card["comments"] if "out.json" in c["body"]]
        self.assertEqual(len(collision_comments), 1)
        self.assertIn(at1, collision_comments[0]["body"])
        self.assertIn(at2, collision_comments[0]["body"])

        wait1 = self.ok("board", "wait", "--url", self.service.origin, "--attempt", at1, "--timeout", "0")
        self.assertEqual(
            [(a["artifact_id"], a["name"], a["version"]) for a in wait1["artifacts"]],
            [(artifact_id, "out.json", 2)],
        )
        wait2 = self.ok("board", "wait", "--url", self.service.origin, "--attempt", at2, "--timeout", "0")
        self.assertEqual(
            [(a["artifact_id"], a["name"], a["version"]) for a in wait2["artifacts"]],
            [(artifact_id, "out.json", 3)],
        )
        wait3_running = self.run_cli("board", "wait", "--url", self.service.origin, "--attempt", at3, "--timeout", "0")
        self.assertEqual(wait3_running.returncode, 3, wait3_running.stderr)
        self.assertEqual(json.loads(wait3_running.stdout)["result"]["artifacts"], [])
        self.seed.complete_attempt(at3, "succeeded", {"via": "test"})
        wait3 = self.ok("board", "wait", "--url", self.service.origin, "--attempt", at3, "--timeout", "0")
        self.assertEqual(wait3["artifacts"], [])

    def test_captured_worktree_diff_is_attributed_to_its_attempt(self) -> None:
        task_id = self.ok(
            "board", "card", "create", "--url", self.service.origin,
            "--repo", str(self.repo), "--title", "Diff attribution",
        )["task_id"]
        step = self.ok(
            "board", "step", "add", "--url", self.service.origin,
            "--task", task_id, "--title", "Implement", "--role", "implementer",
        )["step_id"]
        sent = self.ok(
            "board", "send", "--url", self.service.origin,
            "--task", task_id, "--step", step,
            "--target", "agy", "--isolation", "head",
            "--text", "implement change",
        )
        self.service._run_dispatcher()
        attempt_id = sent["attempt_ids"][0]
        copy = Path(self.seed.store.conn.execute(
            "SELECT path FROM attempt_worktrees WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()["path"])
        (copy / "added.txt").write_text("hello\n", encoding="utf-8")
        self.seed.complete_attempt(attempt_id, "succeeded", {"via": "test"})
        with self.service._operation_board() as board:
            saved = self.service._worktree_manager(board).capture(attempt_id)
        wait_res = self.ok("board", "wait", "--url", self.service.origin, "--attempt", attempt_id, "--timeout", "0")
        self.assertEqual(
            [(a["artifact_id"], a["name"], a["version"]) for a in wait_res["artifacts"]],
            [(saved["diff_artifact_id"], f"{attempt_id}.diff", 1)],
        )
        diff_bytes = self.run_cli(
            "board", "artifact", "get", "--url", self.service.origin,
            "--artifact", saved["diff_artifact_id"], "--attempt", attempt_id,
        )
        self.assertEqual(diff_bytes.returncode, 0, diff_bytes.stderr)
        self.assertIn("added.txt", diff_bytes.stdout)


if __name__ == "__main__":
    unittest.main()
