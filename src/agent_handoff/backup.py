"""Backup, verification and restore of a agent-handoff home, for moving to another machine.

Rules (docs/agent-coordination-storage.md, "Sao luu va doi may"):
  * Sending is paused first, and nothing may be mid-send: only one machine ever sends. `claim_next` itself
    refuses while sending is off, so once the pause is committed no sender can take an attempt, and the
    mid-send check that follows cannot be raced.
  * The database is copied with SQLite's backup API (a consistent snapshot), sanitized, then integrity-checked.
  * Only attachments the snapshot references are copied, each re-hashed on the way in.
  * Machine-specific data is NOT carried: the copy has its checkouts (absolute paths), session bindings and
    capability tokens removed; the manifest has no absolute paths; there are no credentials.
  * A restore is staged in a sibling folder and moved into place only when complete, so the target never holds
    a half-restored board or one with sending enabled. It turns every in-flight attempt into `unknown_sent`.
Missing or damaged files are reported and stay visible on their cards; they block the steps that need them.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path

from . import copy_rules, repos
from .blobs import verify_blob
from .board import Board
from .errors import ArtifactMissing, BoardError, ChecksumMismatch
from .intents import _log
from .store import SCHEMA_VERSION, Store, utc_now

MANIFEST = "manifest.json"
DB_NAME = "board.sqlite3"
FORMAT = 1
FATAL_AT_RESTORE = frozenset(
    {"no_manifest", "missing_db", "db_checksum_mismatch", "sqlite_integrity", "sqlite_unreadable", "schema_too_new",
     "unknown_format"}
)
INCOMPLETE = frozenset(
    {"missing_blob", "checksum_mismatch", "git_object_missing", "repo_identity_conflict", "bundle_invalid",
     "bundle_failed", "repo_unmapped", "mapping_path_missing", "mapping_not_a_git_repo",
     "missing_copy_rules", "copy_rules_checksum_mismatch"}
)


class BackupError(BoardError):
    code = "backup_error"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _git(path: Path, *args: str) -> str | None:
    return repos._git(path, *args)


def _problem(code: str, detail: str) -> dict:
    return {"code": code, "detail": detail}


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


# ---- create ---------------------------------------------------------------------------------


def create_backup(board: Board, dest: Path | str, git_bundles: bool = False) -> dict:
    """Write a backup bundle into `dest` (must be new or empty). Returns the manifest."""
    target = Path(dest).expanduser().resolve()
    if board.dispatch_enabled():
        raise BackupError("pause sending first (`agent-handoff dispatch pause`): only one machine may send at a time")
    in_flight = board.attempts_in_states(("claimed",))  # after the pause: no new claim can appear
    if in_flight:
        raise BackupError(f"{len(in_flight)} attempt(s) are mid-send; wait or recover them first")
    if target.exists() and any(target.iterdir()):
        raise BackupError("destination is not empty")
    target.mkdir(parents=True, exist_ok=True)

    problems: list[dict] = []
    warnings: list[dict] = []
    conn = board.store.conn

    copy_path = target / DB_NAME
    copy = sqlite3.connect(copy_path, isolation_level=None)
    try:
        conn.backup(copy)  # a consistent snapshot even while WAL pages are pending
        # Machine-specific rows never travel: absolute checkout paths, terminal bindings, capability tokens.
        for table in ("checkouts", "session_bindings", "capabilities"):
            copy.execute(f"DELETE FROM {table}")
        copy.execute("DELETE FROM settings WHERE key = 'capsecret'")  # the secret tokens are made from stays here
        copy.execute("VACUUM")
        integrity = copy.execute("PRAGMA integrity_check").fetchone()[0]
        referenced = [dict(zip(("sha256", "size_bytes"), r)) for r in copy.execute(
            "SELECT DISTINCT sha256, size_bytes FROM artifact_versions ORDER BY sha256")]
        unresolved = [dict(zip(("attempt_id", "state"), r)) for r in copy.execute(
            "SELECT attempt_id, state FROM attempts WHERE state IN ('queued','accepted','running','unknown_sent')"
            " ORDER BY seq")]
    finally:
        copy.close()
    if integrity != "ok":
        problems.append(_problem("sqlite_integrity", integrity))

    blobs = []
    for row in referenced:  # the list comes from the snapshot itself, so it always matches the database copy
        try:
            source = verify_blob(board.store, row["sha256"])
        except ArtifactMissing:
            problems.append(_problem("missing_blob", row["sha256"]))
            continue
        except ChecksumMismatch:
            problems.append(_problem("checksum_mismatch", row["sha256"]))
            continue
        out = target / "blobs" / row["sha256"][:2] / row["sha256"]
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, out)
        blobs.append({"sha256": row["sha256"], "size_bytes": row["size_bytes"]})

    repo_entries = []
    for repo in conn.execute("SELECT repo_id, display_name, kind FROM repos ORDER BY repo_id"):
        entry = {"repo_id": repo["repo_id"], "display_name": repo["display_name"], "kind": repo["kind"],
                 "head": None, "branch": None, "pushed": None, "bundle": None}
        checkout = _first_checkout(conn, repo["repo_id"])
        if repo["kind"] == "git" and checkout is not None:
            entry["head"] = _git(checkout, "rev-parse", "HEAD")
            entry["branch"] = _git(checkout, "rev-parse", "--abbrev-ref", "HEAD")
            if entry["head"]:
                remote = _git(checkout, "branch", "-r", "--contains", entry["head"])
                entry["pushed"] = bool(remote)
                if not entry["pushed"] and git_bundles:
                    bundle = target / "git" / f"{repo['repo_id']}.bundle"
                    bundle.parent.mkdir(parents=True, exist_ok=True)
                    done = subprocess.run(
                        ["git", "-C", str(checkout), "bundle", "create", str(bundle), "--all"],
                        capture_output=True, text=True, check=False,
                    )
                    if done.returncode == 0:
                        entry["bundle"] = f"git/{repo['repo_id']}.bundle"
                    else:
                        problems.append(_problem("bundle_failed", repo["repo_id"]))
                elif not entry["pushed"]:
                    warnings.append(_problem("unpushed_commits", repo["repo_id"]))
        repo_entries.append(entry)

    copy_rules_sha256: str | None = None
    rules_src = board.store.home / copy_rules.FILE_NAME
    if rules_src.is_file():
        rules_dest = target / copy_rules.FILE_NAME
        shutil.copyfile(rules_src, rules_dest)
        copy_rules_sha256 = _sha256_file(rules_dest)

    manifest = {
        "format": FORMAT,
        "created_at": utc_now(),
        "schema_version": SCHEMA_VERSION,
        "db_sha256": _sha256_file(copy_path),
        "blobs": blobs,
        "repos": repo_entries,
        "unresolved_attempts": unresolved,
        "problems": problems,
        "warnings": warnings,
        "limits": ["only each repo's HEAD commit is checked at restore, not every object a card refers to"],
        "not_included": ["credentials", "absolute paths", "terminal handles and session bindings", "capability tokens"],
    }
    if copy_rules_sha256 is not None:
        manifest["copy_rules_sha256"] = copy_rules_sha256
    (target / MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _first_checkout(conn: sqlite3.Connection, repo_id: str) -> Path | None:
    for row in conn.execute("SELECT path FROM checkouts WHERE repo_id = ? ORDER BY checkout_id", (repo_id,)):
        if Path(row["path"]).is_dir():
            return Path(row["path"])
    return None


# ---- verify ---------------------------------------------------------------------------------


def verify_backup(src: Path | str) -> dict:
    """Check a backup bundle without touching any board. Returns {'ok', 'problems', 'warnings', 'manifest'}."""
    root = Path(src).expanduser().resolve()
    problems: list[dict] = []
    manifest_path = root / MANIFEST
    if not manifest_path.is_file():
        return {"ok": False, "problems": [_problem("no_manifest", MANIFEST)], "warnings": [], "manifest": None}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"ok": False, "problems": [_problem("no_manifest", "manifest is not valid JSON")], "warnings": [],
                "manifest": None}
    if manifest.get("format") != FORMAT:
        problems.append(_problem("unknown_format", str(manifest.get("format"))))
    if manifest.get("schema_version", 0) > SCHEMA_VERSION:
        problems.append(_problem("schema_too_new", f"{manifest['schema_version']} > {SCHEMA_VERSION}"))

    db = root / DB_NAME
    if not db.is_file():
        problems.append(_problem("missing_db", DB_NAME))
    else:
        if _sha256_file(db) != manifest.get("db_sha256"):
            problems.append(_problem("db_checksum_mismatch", DB_NAME))
        try:
            check = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                check.close()
            if integrity != "ok":
                problems.append(_problem("sqlite_integrity", integrity))
        except sqlite3.DatabaseError as error:
            problems.append(_problem("sqlite_unreadable", str(error)[:120]))

    for item in manifest.get("blobs", []):
        path = root / "blobs" / item["sha256"][:2] / item["sha256"]
        if not _inside(root, path) or not path.is_file():
            problems.append(_problem("missing_blob", item["sha256"]))
        elif _sha256_file(path) != item["sha256"]:
            problems.append(_problem("checksum_mismatch", item["sha256"]))

    expected_rules_sha = manifest.get("copy_rules_sha256")
    if expected_rules_sha is not None:
        rules_file = root / copy_rules.FILE_NAME
        if not rules_file.is_file():
            problems.append(_problem("missing_copy_rules", copy_rules.FILE_NAME))
        elif _sha256_file(rules_file) != expected_rules_sha:
            problems.append(_problem("copy_rules_checksum_mismatch", copy_rules.FILE_NAME))

    for entry in manifest.get("repos", []):
        if entry.get("bundle"):
            bundle = root / entry["bundle"]
            if not _inside(root, bundle) or not bundle.is_file():
                problems.append(_problem("bundle_invalid", entry["repo_id"]))
                continue
            done = subprocess.run(["git", "bundle", "verify", str(bundle)], capture_output=True, text=True, check=False)
            if done.returncode != 0:
                problems.append(_problem("bundle_invalid", entry["repo_id"]))
    problems += [p for p in manifest.get("problems", []) if p not in problems]
    return {"ok": not problems, "problems": problems, "warnings": manifest.get("warnings", []), "manifest": manifest}


# ---- restore --------------------------------------------------------------------------------


def restore_backup(src: Path | str, home: Path | str, mappings: dict[str, Path | str] | None = None) -> dict:
    """Restore into a NEW home with sending switched off. Never overwrites an existing board."""
    root = Path(src).expanduser().resolve()
    target = Path(home).expanduser().resolve()
    if target.exists() and any(target.iterdir()):
        raise BackupError("restore target is not empty; restore never overwrites a board")
    report = verify_backup(root)
    manifest = report["manifest"]
    fatal = [p["code"] for p in report["problems"] if p["code"] in FATAL_AT_RESTORE]
    if manifest is None or fatal:
        raise BackupError("the backup cannot be restored: " + ", ".join(fatal or ["no_manifest"]))

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.restoring-{uuid.uuid4().hex[:8]}"
    staging.mkdir()
    try:
        result = _restore_into(root, staging, manifest, report, {k: Path(v) for k, v in (mappings or {}).items()})
        (staging / "restore-report.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        if target.exists():
            target.rmdir()  # an existing EMPTY folder is fine to replace
        staging.rename(target)  # the target appears all at once, already switched off and converted
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return result


def _restore_into(root: Path, home: Path, manifest: dict, report: dict, mappings: dict[str, Path]) -> dict:
    shutil.copyfile(root / DB_NAME, home / DB_NAME)
    for item in manifest.get("blobs", []):  # only what the manifest lists, never stray files
        source = root / "blobs" / item["sha256"][:2] / item["sha256"]
        if source.is_file():
            out = home / "blobs" / item["sha256"][:2] / item["sha256"]
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, out)
    expected_rules_sha = manifest.get("copy_rules_sha256")
    if expected_rules_sha is not None:
        rules_src = root / copy_rules.FILE_NAME
        if rules_src.is_file() and _sha256_file(rules_src) == expected_rules_sha:
            shutil.copyfile(rules_src, home / copy_rules.FILE_NAME)
    problems = [
        p for p in report["problems"]
        if p["code"] in (
            "missing_blob", "checksum_mismatch", "bundle_invalid", "bundle_failed",
            "missing_copy_rules", "copy_rules_checksum_mismatch",
        )
    ]

    store = Store(home)  # runs any pending migration on the restored copy
    try:
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_enabled', '0', ?)"
                " ON CONFLICT (key) DO UPDATE SET value = '0', updated_at = excluded.updated_at",
                (utc_now(),),
            )
            conn.execute("DELETE FROM checkouts")  # old absolute paths mean nothing on this machine
            conn.execute("DELETE FROM capabilities")
            converted = _convert_in_flight(conn)
        problems += _map_repos(store, manifest, mappings, root)
        problems += _verify_restored_blobs(store)
        ambiguous = [
            {"attempt_id": r["attempt_id"], "state": r["state"]}
            for r in store.conn.execute("SELECT attempt_id, state FROM attempts WHERE state = 'unknown_sent' ORDER BY seq")
        ]
    finally:
        store.close()

    problems = _dedupe(problems)
    return {
        "ok": not any(p["code"] in INCOMPLETE for p in problems),
        "dispatch_enabled": False,
        "problems": problems,
        "warnings": report["warnings"],
        "converted_to_unknown_sent": converted,
        "needs_reconciliation": ambiguous,
    }


def _dedupe(problems: list[dict]) -> list[dict]:
    seen, out = set(), []
    for item in problems:
        key = (item["code"], item["detail"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _convert_in_flight(conn: sqlite3.Connection) -> list[str]:
    """Attempts that were mid-flight on the old machine cannot be proven delivered or not: mark them
    `unknown_sent`. A person reconciles or resends; nothing is replayed automatically."""
    converted = []
    for row in conn.execute("SELECT attempt_id, state FROM attempts WHERE state IN ('claimed', 'accepted', 'running')").fetchall():
        conn.execute(
            "UPDATE attempts SET state = 'unknown_sent', claimed_by = NULL, claimed_at = NULL, updated_at = ?"
            " WHERE attempt_id = ?",
            (utc_now(), row["attempt_id"]),
        )
        _log(conn, row["attempt_id"], row["state"], "unknown_sent",
             {"delivery": "unknown", "via": "restore", "was": row["state"]})
        converted.append(row["attempt_id"])
    return converted


def _map_repos(store: Store, manifest: dict, mappings: dict[str, Path], backup_root: Path) -> list[dict]:
    problems: list[dict] = []
    entries = {e["repo_id"]: e for e in manifest.get("repos", [])}
    repos_with_cards = {r["repo_id"] for r in store.conn.execute("SELECT DISTINCT repo_id FROM tasks")}
    for repo_id in sorted(repos_with_cards):
        path = mappings.get(repo_id)
        if path is None:
            problems.append(_problem("repo_unmapped", repo_id))
            continue
        if not path.is_dir():
            problems.append(_problem("mapping_path_missing", repo_id))
            continue
        entry = entries.get(repo_id, {})
        real = path.resolve()
        if entry.get("kind", "folder") == "git":
            top = _git(real, "rev-parse", "--show-toplevel")
            common = _git(real, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if not top or not common:
                problems.append(_problem("mapping_not_a_git_repo", repo_id))
                continue
            marker = Path(common) / repos.MARKER_NAME
            if marker.exists() and marker.read_text(encoding="utf-8").strip() != repo_id:
                problems.append(_problem("repo_identity_conflict", repo_id))
                continue
            if not marker.exists():
                marker.write_text(repo_id + "\n", encoding="utf-8")  # the person chose this mapping explicitly
            real = Path(top).resolve()
            problems += _check_git_objects(real, entry, backup_root)
        now = utc_now()
        store.conn.execute(
            "INSERT OR IGNORE INTO checkouts (repo_id, path, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?)",
            (repo_id, str(real), now, now),
        )
    return problems


def _check_git_objects(checkout: Path, entry: dict, backup_root: Path) -> list[dict]:
    head = entry.get("head")
    if not head:
        return []
    if _git(checkout, "cat-file", "-t", head) == "commit":
        return []
    if entry.get("bundle"):
        bundle = backup_root / entry["bundle"]
        if _inside(backup_root, bundle) and bundle.is_file():
            subprocess.run(
                ["git", "-C", str(checkout), "fetch", "--quiet", str(bundle), "refs/heads/*:refs/agent-handoff/restore/*"],
                capture_output=True, text=True, check=False,
            )
        if _git(checkout, "cat-file", "-t", head) == "commit":
            return []
    return [_problem("git_object_missing", f"{entry['repo_id']} head {head[:12]}")]


def _verify_restored_blobs(store: Store) -> list[dict]:
    problems = []
    for row in store.conn.execute("SELECT DISTINCT sha256 FROM artifact_versions"):
        try:
            verify_blob(store, row["sha256"])
        except ArtifactMissing:
            problems.append(_problem("missing_blob", row["sha256"]))
        except ChecksumMismatch:
            problems.append(_problem("checksum_mismatch", row["sha256"]))
    return problems


__all__ = ["BackupError", "create_backup", "restore_backup", "verify_backup"]
