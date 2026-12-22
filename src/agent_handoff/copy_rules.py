"""Per-repo copy rules stored on the board side (`<home>/copy-rules.json`).

Format (version 1):
  {
    "version": 1,
    "repos": {
      "<repo_id>": {
        "name": "<display name, for humans only>",
        "generated": ["<repo-relative glob>", "..."],
        "caches": [{"path": "<repo-relative directory>"}]
      }
    }
  }

Paths are POSIX and repo-relative (no leading '/', no '..', no backslashes).
In `generated`, `*` stays inside one path segment and `**` crosses segments.
Each entry in `caches` must be ignored by Git in the main checkout (`git check-ignore`).
"""

from __future__ import annotations

import functools
import json
import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import repos
from .errors import InvalidInput

FILE_NAME = "copy-rules.json"
FORMAT_VERSION = 1

_TOP_KEYS = frozenset({"version", "repos"})
_REPO_KEYS = frozenset({"name", "generated", "caches"})
_CACHE_KEYS = frozenset({"path"})
_GLOB_CHARS = frozenset("*?[]")


class CopyRulesError(InvalidInput):
    """copy-rules.json is unreadable or violates the schema/path rules."""


@dataclass(frozen=True)
class CacheRule:
    path: str

    def to_json(self) -> dict:
        return {"path": self.path}


@dataclass(frozen=True)
class RepoCopyRules:
    repo_id: str
    name: str = ""
    generated: tuple[str, ...] = ()
    caches: tuple[CacheRule, ...] = ()

    def matches_generated(self, rel_path: str) -> bool:
        return any(match_glob(pattern, rel_path) for pattern in self.generated)

    def to_json(self) -> dict:
        out: dict = {}
        if self.name:
            out["name"] = self.name
        out["generated"] = list(self.generated)
        out["caches"] = [c.to_json() for c in self.caches]
        return out


@dataclass(frozen=True)
class CopyRules:
    version: int = FORMAT_VERSION
    repos: dict[str, RepoCopyRules] = field(default_factory=dict)
    exists: bool = False

    def for_repo(self, repo_id: str) -> RepoCopyRules | None:
        return self.repos.get(repo_id)

    def to_json(self) -> dict:
        return {
            "version": self.version,
            "repos": {rid: entry.to_json() for rid, entry in sorted(self.repos.items())},
        }


def rules_path(home: Path | str) -> Path:
    return Path(home).expanduser() / FILE_NAME


def _validate_posix_relpath(raw: object, *, label: str, allow_globs: bool) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise CopyRulesError(f"{label} must be a non-empty POSIX repo-relative path")
    if "\0" in raw or "\n" in raw or "\r" in raw:
        raise CopyRulesError(f"{label} contains control characters: {raw!r}")
    if "\\" in raw:
        raise CopyRulesError(f"{label} must use POSIX '/' separators, not backslashes: {raw!r}")
    if raw.startswith("/"):
        raise CopyRulesError(f"{label} must be repo-relative (no leading '/'): {raw!r}")
    if "//" in raw:
        raise CopyRulesError(f"{label} contains an empty path segment: {raw!r}")
    normalized = raw[:-1] if (not allow_globs and raw.endswith("/")) else raw
    if not normalized or (allow_globs and normalized.endswith("/")):
        raise CopyRulesError(f"{label} must not end with '/': {raw!r}")
    parts = normalized.split("/")
    for part in parts:
        if part in ("", ".", "..", ".git"):
            raise CopyRulesError(f"{label} contains forbidden segment {part!r}: {raw!r}")
    if not allow_globs and any(ch in _GLOB_CHARS for ch in normalized):
        raise CopyRulesError(f"{label} must be a literal directory path without glob characters: {raw!r}")
    return normalized


def _segment_to_regex(segment: str) -> str:
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            if i + 1 < n and segment[i + 1] == "*":
                while i + 1 < n and segment[i + 1] == "*":
                    i += 1
                out.append(".*")
            else:
                out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            j = i + 1
            if j < n and segment[j] in ("!", "^"):
                j += 1
            if j < n and segment[j] == "]":
                j += 1
            while j < n and segment[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
            else:
                body = segment[i + 1 : j]
                neg = body.startswith(("!", "^"))
                if neg:
                    body = body[1:]
                body = body.replace("\\", "\\\\")
                if neg:
                    out.append(f"(?!/)([^{body}])")
                else:
                    out.append(f"(?!/)([{body}])")
                i = j
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


@functools.lru_cache(maxsize=256)
def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX repo-relative glob where `*` stays inside one segment and `**` crosses segments."""
    _validate_posix_relpath(pattern, label="generated glob", allow_globs=True)
    raw_segments = pattern.split("/")
    segments: list[str] = []
    for seg in raw_segments:
        if seg == "**" and segments and segments[-1] == "**":
            continue
        segments.append(seg)

    if segments == ["**"]:
        return re.compile(r"^.+$")

    pieces: list[str] = ["^"]
    last = len(segments) - 1
    for idx, seg in enumerate(segments):
        if seg == "**":
            if idx == 0:
                pieces.append(r"(?:.+/)?")
            elif idx == last:
                pieces.append(r"/.+")
            else:
                pieces.append(r"/(?:.+/)?")
        else:
            if idx > 0 and segments[idx - 1] != "**":
                pieces.append("/")
            pieces.append(_segment_to_regex(seg))
    pieces.append("$")
    try:
        return re.compile("".join(pieces))
    except re.error as error:
        raise CopyRulesError(f"invalid generated glob {pattern!r}: {error}") from error


def match_glob(pattern: str, path: str) -> bool:
    """Return True if repo-relative POSIX `path` matches `pattern`."""
    return bool(compile_glob(pattern).match(path))


def _parse_repo_entry(repo_id: str, data: object) -> RepoCopyRules:
    if not isinstance(repo_id, str) or not repo_id.strip():
        raise CopyRulesError("each repo id key in repos must be a non-empty string")
    if not isinstance(data, dict):
        raise CopyRulesError(f"repos.{repo_id} must be a JSON object")
    extra = sorted(set(data) - _REPO_KEYS)
    if extra:
        raise CopyRulesError(f"repos.{repo_id} has unknown field(s): {', '.join(extra)}")

    name = data.get("name", "")
    if name is None:
        name = ""
    if not isinstance(name, str):
        raise CopyRulesError(f"repos.{repo_id}.name must be a string")

    raw_generated = data.get("generated", [])
    if not isinstance(raw_generated, list):
        raise CopyRulesError(f"repos.{repo_id}.generated must be a list of glob strings")
    generated: list[str] = []
    for idx, item in enumerate(raw_generated):
        pattern = _validate_posix_relpath(item, label=f"repos.{repo_id}.generated[{idx}]", allow_globs=True)
        compile_glob(pattern)
        generated.append(pattern)

    raw_caches = data.get("caches", [])
    if not isinstance(raw_caches, list):
        raise CopyRulesError(f"repos.{repo_id}.caches must be a list of objects")
    caches: list[CacheRule] = []
    for idx, item in enumerate(raw_caches):
        if not isinstance(item, dict):
            raise CopyRulesError(f"repos.{repo_id}.caches[{idx}] must be an object with a 'path' field")
        extra_cache = sorted(set(item) - _CACHE_KEYS)
        if extra_cache:
            raise CopyRulesError(
                f"repos.{repo_id}.caches[{idx}] has unknown field(s): {', '.join(extra_cache)}"
            )
        if "path" not in item:
            raise CopyRulesError(f"repos.{repo_id}.caches[{idx}] is missing required field 'path'")
        cache_path = _validate_posix_relpath(
            item["path"], label=f"repos.{repo_id}.caches[{idx}].path", allow_globs=False
        )
        caches.append(CacheRule(path=cache_path))

    return RepoCopyRules(
        repo_id=repo_id,
        name=name,
        generated=tuple(generated),
        caches=tuple(caches),
    )


def load_copy_rules(home: Path | str) -> CopyRules:
    """Load and validate `<home>/copy-rules.json`. Returns an empty CopyRules when the file is absent."""
    path = rules_path(home)
    if path.is_symlink() and not path.exists():
        raise CopyRulesError(f"{path} is a broken symlink")
    if not path.exists():
        return CopyRules(version=FORMAT_VERSION, repos={}, exists=False)
    if not path.is_file():
        raise CopyRulesError(f"{path} exists but is not a regular file")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CopyRulesError(f"cannot read {FILE_NAME}: {error}") from error

    if not isinstance(raw, dict):
        raise CopyRulesError(f"{FILE_NAME} must contain a JSON object")
    extra = sorted(set(raw) - _TOP_KEYS)
    if extra:
        raise CopyRulesError(f"{FILE_NAME} has unknown top-level field(s): {', '.join(extra)}")
    version = raw.get("version")
    if type(version) is not int or version != FORMAT_VERSION:
        raise CopyRulesError(f"{FILE_NAME} version must be {FORMAT_VERSION}, got {version!r}")
    raw_repos = raw.get("repos")
    if not isinstance(raw_repos, dict):
        raise CopyRulesError(f"{FILE_NAME} must contain a 'repos' object")

    parsed: dict[str, RepoCopyRules] = {}
    for repo_id, entry in raw_repos.items():
        parsed[repo_id] = _parse_repo_entry(repo_id, entry)
    return CopyRules(version=FORMAT_VERSION, repos=parsed, exists=True)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env["LC_ALL"] = "C"
    return env


def _run_git(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(checkout), *args],
            env=_git_env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CopyRulesError(f"cannot run git in {checkout}: {error}") from error


def _main_checkout(checkout: Path) -> Path | None:
    top = _run_git(checkout, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        return None
    common = _run_git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode == 0 and common.stdout.strip():
        common_path = Path(common.stdout.strip()).resolve()
        if common_path.name == ".git" and common_path.parent.is_dir():
            return common_path.parent
    return Path(top.stdout.strip()).resolve()


def is_git_ignored(checkout: Path | str, rel_path: str) -> bool:
    """Return True iff `rel_path` (a directory) is ignored by Git and not tracked in `checkout`."""
    normalized = _validate_posix_relpath(rel_path, label="cache path", allow_globs=False)
    completed = _run_git(Path(checkout), "check-ignore", "-q", "--", f"{normalized}/")
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    detail = (completed.stderr or completed.stdout).strip() or f"exit {completed.returncode}"
    raise CopyRulesError(f"git check-ignore failed for {normalized!r} in {checkout}: {detail}")


def _read_checkouts_ro(home: Path | str) -> dict[str, list[Path]]:
    """Read repo_id -> [existing checkout Path, ...] from board.sqlite3 without creating or migrating it."""
    db_path = Path(home).expanduser() / "board.sqlite3"
    if not db_path.is_file():
        return {}
    conn = None
    result: dict[str, list[Path]] = {}
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        rows = conn.execute("SELECT repo_id, path FROM checkouts ORDER BY checkout_id").fetchall()
        for repo_id, raw_path in rows:
            candidate = Path(raw_path)
            if candidate.is_dir():
                result.setdefault(repo_id, []).append(candidate)
    except (sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            conn.close()
    return result


def resolve_repo_arg(home: Path | str, repo_arg: str) -> tuple[str, Path | None]:
    """Resolve a CLI `--repo` argument (repo id or filesystem path) read-only.

    Returns `(repo_id, checkout_path)` where `checkout_path` is None if not resolved from disk.
    """
    checkouts = _read_checkouts_ro(home)
    if repo_arg in checkouts:
        return repo_arg, checkouts[repo_arg][0]
    candidate = Path(repo_arg).expanduser()
    if candidate.exists():
        real = candidate.resolve()
        probe = real if real.is_dir() else real.parent
        top = _run_git(probe, "rev-parse", "--show-toplevel")
        common = _run_git(probe, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if top.returncode == 0 and common.returncode == 0 and top.stdout.strip() and common.stdout.strip():
            top_path = Path(top.stdout.strip()).resolve()
            marker = Path(common.stdout.strip()).resolve() / repos.MARKER_NAME
            if marker.is_file():
                marker_id = marker.read_text(encoding="utf-8").strip()
                if marker_id:
                    return marker_id, top_path
            for rid, paths in checkouts.items():
                if any(p.resolve() == top_path for p in paths):
                    return rid, top_path
            return repo_arg, top_path
        for rid, paths in checkouts.items():
            if any(p.resolve() == probe for p in paths):
                return rid, probe
    return repo_arg, None


def validate_copy_rules(
    home: Path | str,
    *,
    checkouts: dict[str, Path] | None = None,
    repo_id: str | None = None,
) -> dict:
    """Validate `<home>/copy-rules.json` format, paths, globs, and `git check-ignore` for every cache entry."""
    path = rules_path(home)
    try:
        rules = load_copy_rules(home)
    except CopyRulesError as error:
        return {
            "ok": False,
            "path": str(path),
            "exists": path.exists() or path.is_symlink(),
            "problems": [{"code": "invalid_copy_rules", "detail": str(error)}],
            "warnings": [],
            "repos": [],
        }

    if not rules.exists:
        return {
            "ok": True,
            "path": str(path),
            "exists": False,
            "problems": [],
            "warnings": [],
            "repos": [],
        }

    db_checkouts = _read_checkouts_ro(home)
    explicit = {rid: Path(p) for rid, p in (checkouts or {}).items()}

    target_ids = [repo_id] if repo_id is not None else sorted(rules.repos)
    problems: list[dict] = []
    warnings: list[dict] = []
    checked_repos: list[dict] = []

    for rid in target_ids:
        entry = rules.for_repo(rid)
        if entry is None:
            continue
        checked_repos.append({
            "repo_id": rid,
            "name": entry.name,
            "generated_count": len(entry.generated),
            "cache_count": len(entry.caches),
        })
        if not entry.caches:
            continue
        checkout = explicit.get(rid)
        if checkout is None or not checkout.is_dir():
            candidates = db_checkouts.get(rid) or []
            checkout = candidates[0] if candidates else None
        if checkout is None:
            warnings.append({
                "code": "repo_checkout_missing",
                "repo_id": rid,
                "detail": f"{rid}: no checkout found on this machine to verify {len(entry.caches)} cache path(s)",
            })
            continue
        try:
            main = _main_checkout(checkout)
        except CopyRulesError as error:
            problems.append({
                "code": "cache_check_failed",
                "repo_id": rid,
                "detail": str(error),
            })
            continue
        if main is None:
            problems.append({
                "code": "cache_check_failed",
                "repo_id": rid,
                "detail": f"{rid}: checkout {checkout} is not a git repository",
            })
            continue
        for cache in entry.caches:
            try:
                ignored = is_git_ignored(main, cache.path)
            except CopyRulesError as error:
                problems.append({
                    "code": "cache_check_failed",
                    "repo_id": rid,
                    "path": cache.path,
                    "detail": str(error),
                })
                continue
            if not ignored:
                problems.append({
                    "code": "cache_not_ignored",
                    "repo_id": rid,
                    "path": cache.path,
                    "detail": (
                        f"{rid}: cache path {cache.path!r} is not ignored by Git (or is tracked) in {main}"
                    ),
                })

    return {
        "ok": not problems,
        "path": str(path),
        "exists": True,
        "problems": problems,
        "warnings": warnings,
        "repos": checked_repos,
    }
