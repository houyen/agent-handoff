"""Tests for `agent-handoff doctor` and `agent-handoff demo` / `demo.seed_demo`."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

from support import SRC, TempDirTestCase

from agent_handoff import cli, demo, doctor, views
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.store import SCHEMA_VERSION


def _run_cli(home: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(SRC))
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "agent_handoff", "--home", str(home), *args],
        capture_output=True,
        text=True,
        env=env,
    )


class DoctorTests(TempDirTestCase):
    def _fake_orca_script(self, version: str = "1.4.0-test") -> Path:
        script = self.tmp / "fake-orca"
        script.write_text(f"#!/bin/sh\necho '{version}'\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    def test_doctor_healthy_board_passes(self) -> None:
        board = Board(self.home)
        board.close()
        registry = AgentRegistry(self.home / "agents.json")
        registry.add(AgentProfile(name="sample-agent", agent_cli="codex", model="gpt-test"))
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(set(checks), {"python", "git", "data_folder", "database", "orca", "agents", "copy_rules"})
        for name, check in checks.items():
            self.assertEqual(check["status"], "ok", f"{name}: {check}")
        self.assertIn(str(SCHEMA_VERSION), checks["database"]["detail"])
        self.assertIn("1", checks["agents"]["detail"])
        self.assertIn("1.4.0-test", checks["orca"]["detail"])

    def test_doctor_missing_data_folder_does_not_create_it(self) -> None:
        missing_home = self.tmp / "never-created"
        fake_orca = self._fake_orca_script()
        self.assertFalse(missing_home.exists())

        completed = _run_cli(
            missing_home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertFalse(missing_home.exists(), "doctor must not create a missing data folder")
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertNotEqual(checks["data_folder"]["status"], "fail")
        self.assertIn("created", checks["data_folder"]["detail"].lower())
        self.assertNotEqual(checks["database"]["status"], "fail")

    @unittest.skipUnless(os.name == "posix", "POSIX permissions only")
    def test_doctor_unwritable_folder_fails(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root bypasses POSIX directory write permissions")
        locked = self.tmp / "locked-home"
        locked.mkdir()
        os.chmod(locked, 0o500)
        self.addCleanup(lambda: os.chmod(locked, 0o700) if locked.exists() else None)
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            locked,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 1)
        payload = json.loads(completed.stdout)
        self.assertFalse(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["data_folder"]["status"], "fail")

    def test_doctor_missing_orca_warns_not_fails(self) -> None:
        board = Board(self.home)
        board.close()
        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(self.tmp / "no-such-orca")},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["orca"]["status"], "warn")

    def test_doctor_corrupt_registry_fails(self) -> None:
        board = Board(self.home)
        board.close()
        (self.home / "agents.json").write_text("{not valid json", encoding="utf-8")
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 1)
        payload = json.loads(completed.stdout)
        self.assertFalse(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["agents"]["status"], "fail")

    def test_doctor_reports_paused_and_expired_profiles_without_failing(self) -> None:
        board = Board(self.home)
        board.close()
        registry = AgentRegistry(self.home / "agents.json")
        registry.add(AgentProfile(name="paused-agent", agent_cli="codex", model="gpt-test"))
        registry.block("paused-agent", "auth")
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        registry.add(AgentProfile(name="expired-agent", agent_cli="codex", model="gpt-test", expires_on=date.fromisoformat(yesterday)))
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["agents"]["status"], "warn")
        self.assertIn("2", checks["agents"]["detail"])
        self.assertIn("paused-agent", checks["agents"]["detail"])
        self.assertIn("expired-agent", checks["agents"]["detail"])

    def test_doctor_names_models_the_account_lost_and_newer_versions_it_offers(self) -> None:
        from agent_handoff.agent_quota import ModelCatalog
        from agent_handoff.doctor import check_agents

        AgentRegistry(self.home / "agents.json").add(AgentProfile(
            name="agy", agent_cli="antigravity", quota_command="sh",
            model_tiers={"strong": [["gemini-4-neon-high"], ["claude-opus-5-5-high"]]},
        ))
        offered = ModelCatalog({"claude-opus-5-5-high": "x", "claude-opus-5-6-high": "x", "claude-opus-5-6-low": "x"})
        got = check_agents(self.home, catalog=lambda command: offered)
        self.assertEqual(got["status"], "warn")
        self.assertIn("agy no longer offers gemini-4-neon-high", got["detail"])
        self.assertIn("agy can use claude-opus-5-6-high instead of claude-opus-5-5-high", got["detail"])
        self.assertNotIn("claude-opus-5-6-low", got["detail"])
        # An account that could not be asked proves nothing.
        self.assertEqual(check_agents(self.home, catalog=lambda command: ModelCatalog({}))["status"], "ok")

    def test_doctor_warns_when_tiered_profile_quota_command_is_missing(self) -> None:
        board = Board(self.home)
        board.close()
        registry = AgentRegistry(self.home / "agents.json")
        tiers = {"strong": [["gemini-4-neon-high"]]}
        registry.add(AgentProfile(
            name="agy-missing", agent_cli="antigravity", model="gemini-4-neon-high",
            model_tiers=tiers, quota_command="no-such-quota-cmd",
        ))
        registry.add(AgentProfile(
            name="agy-disabled", agent_cli="antigravity", model="gemini-4-neon-high",
            model_tiers=tiers, quota_command="disabled-missing-cmd", enabled=False,
        ))
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={
                "AGENT_HANDOFF_ORCA_BIN": str(fake_orca),
                "HOME": str(self.tmp / "empty-home"),
                "PATH": "/usr/bin:/bin",
            },
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(set(checks), {"python", "git", "data_folder", "database", "orca", "agents", "copy_rules"})
        self.assertEqual(checks["agents"]["status"], "warn")
        self.assertIn("agy-missing", checks["agents"]["detail"])
        self.assertIn("no-such-quota-cmd", checks["agents"]["detail"])
        self.assertNotIn("agy-disabled", checks["agents"]["detail"])

    def test_doctor_accepts_tiered_profile_when_quota_command_resolves_in_local_bin(self) -> None:
        board = Board(self.home)
        board.close()
        fake_home = self.tmp / "user-home"
        local_bin = fake_home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        quota_bin = local_bin / "agy-local"
        quota_bin.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
        quota_bin.chmod(0o755)

        registry = AgentRegistry(self.home / "agents.json")
        registry.add(AgentProfile(
            name="agy-local-profile", agent_cli="antigravity", model="gemini-4-neon-high",
            model_tiers={"strong": [["gemini-4-neon-high"]]}, quota_command="agy-local",
        ))
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={
                "AGENT_HANDOFF_ORCA_BIN": str(fake_orca),
                "HOME": str(fake_home),
                "PATH": "/usr/bin:/bin",
            },
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        payload = json.loads(completed.stdout)
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["agents"]["status"], "ok")

    def test_doctor_database_check_never_migrates_older_schema(self) -> None:
        import sqlite3

        self.home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        db_path = self.home / "board.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        report = doctor.run_doctor(self.home)
        checks = {c["name"]: c for c in report["checks"]}
        self.assertEqual(checks["database"]["status"], "warn")
        self.assertIn("1", checks["database"]["detail"])

        verify_conn = sqlite3.connect(db_path)
        try:
            version = verify_conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            verify_conn.close()
        self.assertEqual(version, 1, "doctor must open database read-only and never migrate")

    def test_doctor_never_runs_terminal_or_orchestration_commands(self) -> None:
        board = Board(self.home)
        board.close()
        log_file = self.tmp / "orca-invocations.log"
        fake_orca = self.tmp / "orca-spy"
        fake_orca.write_text(
            f"#!/bin/sh\necho \"$@\" >> '{log_file}'\necho '1.4.0-spy'\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o755)

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(log_file.read_text(encoding="utf-8").strip().splitlines(), ["--version"])

    def test_doctor_works_with_no_orca_and_no_data_folder(self) -> None:
        missing_home = self.tmp / "fresh-home"
        completed = _run_cli(
            missing_home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(self.tmp / "missing-orca")},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertFalse(missing_home.exists())
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["orca"]["status"], "warn")
        self.assertEqual(checks["data_folder"]["status"], "ok")

    @unittest.skipUnless(os.name == "posix", "POSIX permissions only")
    def test_doctor_warns_on_non_private_data_folder(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.home, 0o755)
        fake_orca = self._fake_orca_script()

        completed = _run_cli(
            self.home,
            "doctor",
            extra_env={"AGENT_HANDOFF_ORCA_BIN": str(fake_orca)},
        )
        self.assertEqual(completed.returncode, 0)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        checks = {c["name"]: c for c in payload["result"]["checks"]}
        self.assertEqual(checks["data_folder"]["status"], "warn")


class DemoTests(TempDirTestCase):
    def test_seed_demo_populates_all_columns_artifacts_stalled_and_failed(self) -> None:
        summary = demo.seed_demo(self.home)
        self.assertEqual(Path(summary["home"]).resolve(), self.home.resolve())

        board = Board(self.home)
        try:
            overview = views.board_overview(board)
            for col in views.COLUMNS:
                self.assertGreaterEqual(
                    len(overview["columns"][col]), 1, f"expected at least 1 card in column {col}"
                )

            all_cards = [card for cards in overview["columns"].values() for card in cards]
            details = [views.card_detail(board, c["task_id"]) for c in all_cards]

            all_artifacts = [art for d in details for art in d["artifacts"]]
            kinds = {a["kind"] for a in all_artifacts}
            self.assertIn("plan", kinds)
            self.assertIn("diff", kinds)
            self.assertTrue(
                any(a["name"].lower().endswith(".csv") for a in all_artifacts),
                f"expected a CSV artifact, got {all_artifacts}",
            )
            self.assertTrue(all(a["attempt_id"] for a in all_artifacts), "each file shows under the step that made it")
            for art in all_artifacts:
                self.assertEqual(art["health"], "ok")

            all_attempts = [
                att
                for d in details
                for step in d["steps"]
                if step.get("intent")
                for att in step["intent"]["attempts"]
            ]
            self.assertTrue(any(a.get("stalled") for a in all_attempts), "expected a stalled-agent attempt")
            self.assertTrue(any(a.get("state") == "failed" for a in all_attempts), "expected a failed attempt")
        finally:
            board.close()

    def test_seed_demo_never_writes_outside_home_or_calls_orca(self) -> None:
        sentinel_home = self.tmp / "real-home"
        sentinel_home.mkdir()
        with mock.patch.dict(os.environ, {"AGENT_HANDOFF_HOME": str(sentinel_home)}):
            with mock.patch("agent_handoff.orca_cli.subprocess_runner", side_effect=AssertionError("Orca must not run")):
                demo.seed_demo(self.home)

        self.assertEqual(list(sentinel_home.iterdir()), [])
        # Ensure all registered checkout paths stay inside self.home
        board = Board(self.home)
        try:
            rows = board.store.conn.execute("SELECT path FROM checkouts").fetchall()
            for row in rows:
                checkout = Path(row["path"]).resolve()
                checkout.relative_to(self.home.resolve())
        finally:
            board.close()

    def test_demo_command_starts_recording_only_service_and_cleans_up_temp_dir(self) -> None:
        stop_event = threading.Event()
        seen_homes: list[Path] = []
        seen_board_counts: list[dict] = []
        seen_stdout: list[str] = []

        orig_seed = demo.seed_demo

        def spy_seed(home_arg):
            seen_homes.append(Path(home_arg).resolve())
            return orig_seed(home_arg)

        def check_and_stop(line: str) -> None:
            seen_stdout.append(line)
            payload = json.loads(line)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["result"]["sending"])
            url = payload["result"]["url"]
            origin, _, frag = url.partition("/#token=")
            req = Request(f"{origin}/api/board", headers={"X-Agent-Handoff-Token": frag})
            with urlopen(req, timeout=5) as resp:
                board_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(board_data["ok"])
            seen_board_counts.append(board_data["result"]["counts"])
            stop_event.set()

        real_home = self.tmp / "untouched-home"
        with mock.patch.dict(os.environ, {"AGENT_HANDOFF_HOME": str(real_home)}):
            with mock.patch("agent_handoff.demo.seed_demo", side_effect=spy_seed):
                with mock.patch("agent_handoff.orca_cli.subprocess_runner", side_effect=AssertionError("Orca must not run")):
                    result = demo.run_demo(port=0, stop_event=stop_event, on_ready=check_and_stop)

        self.assertEqual(result, {"stopped": True})
        self.assertFalse(real_home.exists(), "demo must never touch real AGENT_HANDOFF_HOME")
        self.assertEqual(len(seen_homes), 1)
        self.assertFalse(seen_homes[0].exists(), "demo temp folder must be deleted on stop")
        self.assertNotEqual(seen_homes[0], real_home.resolve())
        self.assertEqual(len(seen_board_counts), 1)
        for col in views.COLUMNS:
            self.assertGreaterEqual(seen_board_counts[0][col], 1)

    def test_demo_stops_cleanly_on_sigint(self) -> None:
        import signal

        seen_lines: list[str] = []

        def send_sigint(line: str) -> None:
            seen_lines.append(line)
            os.kill(os.getpid(), signal.SIGINT)

        with mock.patch("agent_handoff.orca_cli.subprocess_runner", side_effect=AssertionError("Orca must not run")):
            result = demo.run_demo(port=0, on_ready=send_sigint)

        self.assertEqual(result, {"stopped": True})
        self.assertEqual(len(seen_lines), 1)
        payload = json.loads(seen_lines[0])
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["result"]["sending"])

    def test_cli_parses_demo_and_doctor_commands(self) -> None:
        parser = cli.build_parser()
        doctor_args = parser.parse_args(["doctor"])
        self.assertEqual(doctor_args.group, "doctor")
        demo_args = parser.parse_args(["demo", "--port", "9001"])
        self.assertEqual(demo_args.group, "demo")
        self.assertEqual(demo_args.port, 9001)


if __name__ == "__main__":
    unittest.main()
