"""Packaging and runtime resource resolution tests (wheel build, clean venv, role brief fallback)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest import mock

from support import TempDirTestCase

from agent_handoff.roles import RoleBriefs, default_roles_dir

ROOT = Path(__file__).resolve().parents[1]
SHIPPED_ROLES = ("planner", "researcher", "implementer", "verifier", "recorder")


def _venv_bin(venv_dir: Path, name: str) -> Path:
    subdir = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" and name != "agent-handoff" else ""
    return venv_dir / subdir / f"{name}{suffix}"


def _clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHONPATH", "AGENT_HANDOFF_ROLES_DIR", "PYTHONHOME")
    }


class RoleBriefResolutionTest(TempDirTestCase):
    def test_env_override_takes_precedence_over_package_data_and_repo(self):
        custom = self.tmp / "custom-roles"
        custom.mkdir()
        (custom / "implementer.md").write_text("# role: implementer\nfrom env override\n", encoding="utf-8")

        pkg_roles = self.tmp / "pkg-roles"
        pkg_roles.mkdir()
        (pkg_roles / "implementer.md").write_text("# role: implementer\nfrom package data\n", encoding="utf-8")

        fake_pkg = mock.MagicMock()
        fake_pkg.joinpath.return_value = pkg_roles

        with mock.patch.dict(os.environ, {"AGENT_HANDOFF_ROLES_DIR": str(custom)}), mock.patch(
            "agent_handoff.roles.resources.files", return_value=fake_pkg
        ):
            self.assertEqual(default_roles_dir(), custom)
            snap = RoleBriefs().snapshot("implementer")
            self.assertIsNotNone(snap)
            self.assertIn("from env override", snap["text"])

    def test_package_data_is_used_before_repo_root_fallback(self):
        pkg_roles = self.tmp / "pkg-roles"
        pkg_roles.mkdir()
        (pkg_roles / "implementer.md").write_text("# role: implementer\nfrom package data\n", encoding="utf-8")

        fake_pkg = mock.MagicMock()
        fake_pkg.joinpath.return_value = pkg_roles

        env = {k: v for k, v in os.environ.items() if k != "AGENT_HANDOFF_ROLES_DIR"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "agent_handoff.roles.resources.files", return_value=fake_pkg
        ):
            self.assertEqual(default_roles_dir(), pkg_roles)
            snap = RoleBriefs().snapshot("implementer")
            self.assertIsNotNone(snap)
            self.assertIn("from package data", snap["text"])

    def test_falls_back_to_repo_root_when_package_data_is_absent(self):
        missing_pkg_roles = self.tmp / "missing-pkg-roles"
        fake_pkg = mock.MagicMock()
        fake_pkg.joinpath.return_value = missing_pkg_roles

        env = {k: v for k, v in os.environ.items() if k != "AGENT_HANDOFF_ROLES_DIR"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "agent_handoff.roles.resources.files", return_value=fake_pkg
        ):
            resolved = default_roles_dir()
            self.assertEqual(resolved, ROOT / "roles")
            briefs = RoleBriefs()
            for role in SHIPPED_ROLES:
                snap = briefs.snapshot(role)
                self.assertIsNotNone(snap, role)
                self.assertTrue(snap["text"].strip(), role)


class WheelPackagingTest(TempDirTestCase):
    def _copy_package_tree(self, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        for filename in ("pyproject.toml", "README.md", "LICENSE"):
            src_file = ROOT / filename
            if src_file.is_file():
                shutil.copy2(src_file, dest / filename)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info")
        shutil.copytree(ROOT / "src", dest / "src", ignore=ignore)
        shutil.copytree(ROOT / "roles", dest / "roles", ignore=ignore)

    def _build_wheel(self, pkg_dir: Path, dist_dir: Path) -> Path:
        dist_dir.mkdir(parents=True, exist_ok=True)
        if importlib.util.find_spec("pip") is None:
            self.skipTest("pip is unavailable in this Python environment")

        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(dist_dir), str(pkg_dir)]
        if importlib.util.find_spec("setuptools") is not None:
            cmd.insert(4, "--no-build-isolation")

        try:
            built = subprocess.run(cmd, capture_output=True, text=True, cwd=str(self.tmp), timeout=60)
        except subprocess.TimeoutExpired:
            self.skipTest("wheel build timed out (likely offline without cached build backend)")
        if built.returncode != 0:
            detail = (built.stderr or built.stdout).strip().splitlines()[-3:]
            self.skipTest(f"wheel build unavailable in this environment: {' | '.join(detail)}")

        wheels = list(dist_dir.glob("*.whl"))
        self.assertEqual(len(wheels), 1, f"expected 1 wheel, got {wheels}")
        return wheels[0]

    def test_wheel_installs_into_clean_venv_and_runs_outside_checkout(self):
        self.assertTrue((ROOT / "pyproject.toml").is_file(), "pyproject.toml is missing")

        pkg_dir = self.tmp / "pkg"
        dist_dir = self.tmp / "dist"
        venv_dir = self.tmp / "venv"
        outside_cwd = self.tmp / "outside"
        outside_cwd.mkdir()

        self._copy_package_tree(pkg_dir)
        wheel_path = self._build_wheel(pkg_dir, dist_dir)

        with zipfile.ZipFile(wheel_path) as zf:
            names = set(zf.namelist())
        self.assertIn("agent_handoff/schema.sql", names)
        for web_file in ("index.html", "app.js", "style.css"):
            self.assertIn(f"agent_handoff/web/{web_file}", names)
        expected_migrations = sorted(p.name for p in (ROOT / "src" / "agent_handoff" / "migrations").glob("*.sql"))
        self.assertTrue(expected_migrations)
        for migration in expected_migrations:
            self.assertIn(f"agent_handoff/migrations/{migration}", names)
        for role in SHIPPED_ROLES:
            self.assertIn(f"agent_handoff/_roles/{role}.md", names)

        venv_proc = subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], capture_output=True, text=True)
        if venv_proc.returncode != 0:
            self.skipTest(f"venv creation unavailable: {venv_proc.stderr.strip()}")
        venv_python = _venv_bin(venv_dir, "python")
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel_path)],
            check=True,
            capture_output=True,
            text=True,
        )

        env = _clean_env()
        cli_bin = _venv_bin(venv_dir, "agent-handoff")
        help_run = subprocess.run(
            [str(cli_bin), "--help"],
            capture_output=True,
            text=True,
            cwd=str(outside_cwd),
            env=env,
        )
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertIn("agent-handoff", help_run.stdout)

        check_script = """
import json
from importlib import resources
from pathlib import Path
from agent_handoff import service
from agent_handoff.board import Board
from agent_handoff.roles import RoleBriefs, default_roles_dir

pkg = resources.files("agent_handoff")
assert pkg.joinpath("schema.sql").is_file(), "schema.sql missing"
for web_file in ("index.html", "app.js", "style.css"):
    assert pkg.joinpath("web", web_file).is_file(), f"web/{web_file} missing"
    assert service.WEB_DIR.joinpath(web_file).is_file(), f"WEB_DIR/{web_file} missing"
migrations = [p.name for p in pkg.joinpath("migrations").iterdir() if p.name.endswith(".sql")]
assert "002_dispatch.sql" in migrations, f"migrations missing: {migrations}"

roles_dir = default_roles_dir()
briefs = RoleBriefs()
loaded = {}
for role in ("planner", "researcher", "implementer", "verifier", "recorder"):
    snap = briefs.snapshot(role)
    assert snap is not None and snap["text"].strip(), f"missing brief for {role}"
    loaded[role] = snap["sha256"]

board = Board(Path.cwd() / "board-home")
board.close()
print(json.dumps({"roles_dir": str(roles_dir), "roles": loaded, "migrations": sorted(migrations)}))
"""
        verify_run = subprocess.run(
            [str(venv_python), "-c", check_script],
            capture_output=True,
            text=True,
            cwd=str(outside_cwd),
            env=env,
        )
        self.assertEqual(verify_run.returncode, 0, verify_run.stderr)
        payload = json.loads(verify_run.stdout)
        self.assertEqual(set(payload["roles"]), set(SHIPPED_ROLES))
        self.assertEqual(payload["migrations"], expected_migrations)
        self.assertIn("site-packages", payload["roles_dir"])
        self.assertNotIn(str(ROOT), payload["roles_dir"])
