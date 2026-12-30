"""Read-only environment and board diagnostics for `agent-handoff doctor`."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

from . import copy_rules, orca_cli
from .agent_quota import QuotaReader, resolve_quota_command
from .agents import AgentRegistry, quota_command_of, shared_pool_accounts
from .errors import InvalidInput, TransportError
from .store import SCHEMA_VERSION


def _check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def check_python() -> dict:
    ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 13):
        return _check("python", "ok", f"Python {ver} (>= 3.13)")
    return _check("python", "fail", f"Python {ver} is older than required >= 3.13")


def check_git() -> dict:
    git_bin = shutil.which("git")
    if not git_bin:
        return _check("git", "fail", "git binary not found in PATH")
    try:
        completed = subprocess.run([git_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return _check("git", "fail", f"could not run {git_bin} --version: {error}")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip() or f"exit {completed.returncode}"
        return _check("git", "fail", f"{git_bin} --version failed: {detail}")
    return _check("git", "ok", f"{completed.stdout.strip()} ({git_bin})")


def _nearest_existing_ancestor(path: Path) -> Path:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def check_data_folder(home: Path | str) -> dict:
    home_path = Path(home).expanduser()
    if home_path.is_symlink() and not home_path.exists():
        return _check("data_folder", "fail", f"{home_path} is a broken symlink")
    if not home_path.exists():
        ancestor = _nearest_existing_ancestor(home_path)
        if ancestor.exists() and not os.access(ancestor, os.W_OK | os.X_OK):
            return _check("data_folder", "fail", f"{home_path} does not exist and parent {ancestor} is not writable")
        return _check("data_folder", "ok", f"{home_path} does not exist yet (will be created on first use)")
    if not home_path.is_dir():
        return _check("data_folder", "fail", f"{home_path} exists but is not a directory")
    if not os.access(home_path, os.W_OK | os.X_OK):
        return _check("data_folder", "fail", f"{home_path} is not writable")
    if os.name == "posix":
        mode = stat.S_IMODE(home_path.stat().st_mode)
        if (mode & 0o077) != 0:
            return _check(
                "data_folder",
                "warn",
                f"{home_path} exists and is writable, but mode {oct(mode)} is not private (expected 0o700)",
            )
        return _check("data_folder", "ok", f"{home_path} exists, is writable, and is private ({oct(mode)})")
    return _check("data_folder", "ok", f"{home_path} exists and is writable")


def check_database(home: Path | str) -> dict:
    db_path = Path(home).expanduser() / "board.sqlite3"
    if not db_path.exists():
        return _check("database", "ok", "no database file yet (will be initialized on first use)")
    if not db_path.is_file():
        return _check("database", "fail", f"{db_path} exists but is not a file")
    conn = None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except (sqlite3.Error, OSError) as error:
        return _check("database", "fail", f"could not read database: {error}")
    finally:
        if conn is not None:
            conn.close()
    if version == SCHEMA_VERSION:
        return _check("database", "ok", f"schema version {version} (current)")
    if 0 < version < SCHEMA_VERSION:
        return _check(
            "database",
            "warn",
            f"schema version {version} (code supports {SCHEMA_VERSION}; will migrate on next open)",
        )
    if version == 0:
        return _check("database", "warn", "database file exists with schema version 0 (uninitialized)")
    return _check("database", "fail", f"schema version {version} is newer than supported ({SCHEMA_VERSION})")


def check_orca() -> dict:
    explicit = os.environ.get("AGENT_HANDOFF_ORCA_BIN")
    if explicit and not (os.path.isfile(explicit) and os.access(explicit, os.X_OK)):
        return _check(
            "orca",
            "warn",
            f"Orca CLI not found at AGENT_HANDOFF_ORCA_BIN={explicit!r} (only needed to send work)",
        )
    try:
        orca_bin = orca_cli.find_orca_binary()
    except TransportError:
        return _check("orca", "warn", "Orca CLI not found (only needed to send work)")
    try:
        completed = subprocess.run([orca_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return _check("orca", "warn", f"Orca CLI at {orca_bin} failed --version: {error} (only needed to send work)")
    if completed.returncode != 0:
        return _check(
            "orca",
            "warn",
            f"Orca CLI at {orca_bin} exited {completed.returncode} on --version (only needed to send work)",
        )
    version = (completed.stdout or completed.stderr).strip()
    label = f"Orca {version}" if version else "Orca CLI"
    return _check("orca", "ok", f"{label} ({orca_bin})")


_VERSION = re.compile(r"-(\d+(?:[-.]\d+)*)(?=-|$)")


def _newer_version(model: str, offered: list[str]) -> str | None:
    """The newest offered model that differs from `model` only by a higher version number."""
    def split(model_id: str) -> tuple[str, tuple]:
        found = _VERSION.search(model_id)
        return _VERSION.sub("", model_id, count=1), tuple(int(n) for n in re.split(r"[-.]", found[1])) if found else ()

    name, version = split(model)
    newer = [(split(other)[1], other) for other in offered if split(other)[0] == name and split(other)[1] > version]
    return max(newer)[1] if version and newer else None


def _model_drift(profiles: list, catalog) -> tuple[list[str], list[str]]:
    """What the listed models of each account look like against what the account offers now: (lost, newer)."""
    listed: dict[str, tuple[list, list]] = {}
    for profile in profiles:
        command = quota_command_of(profile) if profile.enabled and profile.model_tiers else None
        if command and resolve_quota_command(command) is not None:
            names, models = listed.setdefault(command, ([], []))
            names.append(profile.name)
            models += [m for ranks in profile.model_tiers.values() for rank in ranks for m in rank if m not in models]
    with ThreadPoolExecutor(max_workers=4) as readers:  # one listing takes seconds
        catalogs = dict(zip(listed, readers.map(catalog, listed)))
    lost, newer = [], []
    for command, (names, models) in listed.items():
        offered = catalogs[command].ids()
        if not offered:
            continue  # the account could not be asked: that proves nothing
        who = ", ".join(names)
        gone = [m for m in models if m not in offered]
        if gone:
            lost.append(f"{who} no longer offers {', '.join(gone)}")
        newer += [f"{who} can use {better} instead of {m}" for m in models if (better := _newer_version(m, offered))]
    return lost, newer


def check_agents(home: Path | str, catalog=None) -> dict:
    """`catalog` lists the models of an account by its quota command; tests pass their own."""
    registry_path = Path(home).expanduser() / "agents.json"
    if not registry_path.exists():
        return _check("agents", "ok", "no agents.json yet (0 profiles)")
    registry = AgentRegistry(registry_path)
    try:
        profiles = registry.list()
    except (InvalidInput, OSError) as error:
        return _check("agents", "fail", f"agent registry unreadable: {error}")

    today = date.today()
    now = datetime.now(timezone.utc)
    paused = [p.name for p in profiles if registry.active_blocks(p.name, now=now)]
    expired = [p.name for p in profiles if p.expires_on is not None and today >= p.expires_on]
    missing_quota = []
    for profile in profiles:
        if profile.enabled and profile.model_tiers:
            command = quota_command_of(profile)
            if command and resolve_quota_command(command) is None:
                missing_quota.append(f"{profile.name} ({command})")

    lost, newer = _model_drift(profiles, catalog or QuotaReader().catalog)
    shared = shared_pool_accounts(profiles)

    parts = [f"{len(profiles)} profile(s)"]
    if paused:
        parts.append(f"paused: {', '.join(paused)}")
    if expired:
        parts.append(f"expired: {', '.join(expired)}")
    if missing_quota:
        parts.append(f"quota command not found: {', '.join(missing_quota)}")
    for pool, names in shared:
        parts.append(f"same account in pool {pool}: {', '.join(names)}")
    parts += lost + newer
    if not paused and not expired and not missing_quota and not shared and not lost and not newer:
        parts.append("none paused or expired")
        return _check("agents", "ok", ", ".join(parts))
    return _check("agents", "warn", "; ".join(parts))


def check_copy_rules(home: Path | str) -> dict:
    report = copy_rules.validate_copy_rules(home)
    if not report["exists"] and report["ok"]:
        return _check("copy_rules", "ok", f"no {copy_rules.FILE_NAME} yet (0 repos)")
    if not report["ok"]:
        details = "; ".join(problem["detail"] for problem in report["problems"])
        return _check("copy_rules", "fail", details)
    repos = report["repos"]
    gen_count = sum(r["generated_count"] for r in repos)
    cache_count = sum(r["cache_count"] for r in repos)
    summary = f"{len(repos)} repo(s), {gen_count} generated rule(s), {cache_count} cache(s)"
    if report["warnings"]:
        warn_details = "; ".join(warning["detail"] for warning in report["warnings"])
        return _check("copy_rules", "warn", f"{summary}; {warn_details}")
    return _check("copy_rules", "ok", summary)


def run_doctor(home: Path | str) -> dict:
    """Run all read-only diagnostics without creating or migrating any files."""
    checks = [
        check_python(),
        check_git(),
        check_data_folder(home),
        check_database(home),
        check_orca(),
        check_agents(home),
        check_copy_rules(home),
    ]
    return {"checks": checks}
