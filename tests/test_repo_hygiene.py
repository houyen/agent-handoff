"""Repository hygiene checks automating the pre-push routine."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from typing import Iterable
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_handoff.copy_guard import _CONTENT as SECRET_CONTENT_RE

ALLOWED_PREFIXES = ("src/", "tests/", "roles/")
ALLOWED_EXACT_FILES = frozenset({
    "README.md",
    "LICENSE",
    ".gitignore",
    "pyproject.toml",
    ".github/workflows/ci.yml",
})

CODE_SUFFIXES = frozenset({".py", ".sql", ".html", ".js", ".css"})

# Assembled without literal "/Users/" so this file never trips its own path check.
USER_HOME_PATH_RE = re.compile("/" + r"Users/[A-Za-z0-9._-]+")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
PLACEHOLDER_EMAIL_EXACT = frozenset({
    "example.com",
    "example.org",
    "example.net",
    "users.noreply.github.com",
})
PLACEHOLDER_EMAIL_SUFFIXES = (
    ".invalid",
    ".example",
    ".test",
    ".localhost",
    ".example.com",
    ".example.org",
    ".example.net",
)

WEB_FORBIDDEN_DOM_RE = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML")
WEB_FORBIDDEN_URL_RE = re.compile(r"https?://")

# Explicit Vietnamese-specific letters via Unicode escapes (keeps this source file pure ASCII
# and avoids wide ranges that falsely match symbols such as U+00D7 multiplication sign).
_VN_LOWER = (
    "\u00e0\u00e1\u1ea3\u00e3\u1ea1"
    "\u0103\u1eb1\u1eaf\u1eb3\u1eb5\u1eb7"
    "\u00e2\u1ea7\u1ea5\u1ea9\u1eab\u1ead"
    "\u00e8\u00e9\u1ebb\u1ebd\u1eb9"
    "\u00ea\u1ec1\u1ebf\u1ec3\u1ec5\u1ec7"
    "\u00ec\u00ed\u1ec9\u0129\u1ecb"
    "\u00f2\u00f3\u1ecf\u00f5\u1ecd"
    "\u00f4\u1ed3\u1ed1\u1ed5\u1ed7\u1ed9"
    "\u01a1\u1edd\u1edb\u1edf\u1ee1\u1ee3"
    "\u00f9\u00fa\u1ee7\u0169\u1ee5"
    "\u01b0\u1eeb\u1ee9\u1eed\u1eef\u1ef1"
    "\u1ef3\u00fd\u1ef7\u1ef9\u1ef5"
    "\u0111"
)
VIETNAMESE_LETTERS_RE = re.compile("[" + _VN_LOWER + _VN_LOWER.upper() + "]")


def _require_git_checkout(repo_root: Path) -> str:
    """Return the git executable path or skip when git or a checkout is unavailable."""
    git_bin = shutil.which("git")
    if not git_bin:
        raise unittest.SkipTest("git is not available")
    probe = subprocess.run(
        [git_bin, "-C", str(repo_root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        raise unittest.SkipTest("not inside a git checkout")
    if Path(probe.stdout.strip()).resolve() != repo_root.resolve():
        raise unittest.SkipTest("directory is not the root of a git checkout")
    return git_bin


def _git_tracked_files(repo_root: Path) -> list[str]:
    """Return tracked relative POSIX paths from git ls-files, skipping if unavailable."""
    git_bin = _require_git_checkout(repo_root)
    completed = subprocess.run(
        [git_bin, "-C", str(repo_root), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [entry for entry in completed.stdout.split("\0") if entry]


def find_disallowed_paths(paths: Iterable[str]) -> list[str]:
    """Return any tracked paths outside the allowed public repository layout."""
    bad = []
    for rel in paths:
        if rel.startswith(ALLOWED_PREFIXES) or rel in ALLOWED_EXACT_FILES:
            continue
        bad.append(rel)
    return bad


def _is_placeholder_email_domain(domain: str) -> bool:
    lowered = domain.lower()
    return lowered in PLACEHOLDER_EMAIL_EXACT or lowered.endswith(PLACEHOLDER_EMAIL_SUFFIXES)


def find_content_violations(rel: str, text: str) -> list[str]:
    """Return hygiene violation descriptions for a single relative path and its text."""
    violations: list[str] = []

    if USER_HOME_PATH_RE.search(text):
        violations.append(f"{rel}: contains personal /Users/<name> path")

    for match in EMAIL_RE.finditer(text):
        if not _is_placeholder_email_domain(match.group(1)):
            violations.append(f"{rel}: contains non-placeholder email domain {match.group(1)}")

    if SECRET_CONTENT_RE.search(text):
        violations.append(f"{rel}: contains private-key block or token pattern")

    if Path(rel).suffix.lower() in CODE_SUFFIXES:
        normalized = unicodedata.normalize("NFC", text)
        if VIETNAMESE_LETTERS_RE.search(normalized):
            violations.append(f"{rel}: contains Vietnamese letters in code/asset file")

    if rel.startswith("src/") and "web" in Path(rel).parts:
        if WEB_FORBIDDEN_DOM_RE.search(text):
            violations.append(f"{rel}: contains forbidden DOM HTML sink")
        if WEB_FORBIDDEN_URL_RE.search(text):
            violations.append(f"{rel}: contains http(s):// URL in web asset")

    return violations


class RepoHygieneTest(unittest.TestCase):
    """Automated pre-push hygiene checks against the tracked repository."""

    def test_tracked_files_stay_within_public_layout(self) -> None:
        tracked = _git_tracked_files(REPO_ROOT)
        self.assertEqual(find_disallowed_paths(tracked), [])

    def test_tracked_files_pass_content_hygiene_checks(self) -> None:
        tracked = _git_tracked_files(REPO_ROOT)
        violations: list[str] = []
        for rel in tracked:
            path = REPO_ROOT / rel
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if b"\x00" in raw:
                continue
            text = raw.decode("utf-8")
            violations.extend(find_content_violations(rel, text))
        self.assertEqual(violations, [])

    def test_ci_workflow_is_tracked_while_other_github_files_stay_ignored(self) -> None:
        git_bin = _require_git_checkout(REPO_ROOT)
        ci_rel = ".github/workflows/ci.yml"
        self.assertTrue((REPO_ROOT / ci_rel).is_file(), f"missing {ci_rel}")

        ci_ignored = subprocess.run(
            [git_bin, "-C", str(REPO_ROOT), "check-ignore", ci_rel],
            capture_output=True,
            text=True,
        )
        self.assertEqual(ci_ignored.returncode, 1, f"{ci_rel} must not be ignored")

        for ignored_rel in (".github/workflows/harness.yml", ".github/other.yml"):
            res = subprocess.run(
                [git_bin, "-C", str(REPO_ROOT), "check-ignore", ignored_rel],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"{ignored_rel} must remain ignored")


class HygieneRulesUnitTest(unittest.TestCase):
    """Unit tests verifying each hygiene detector and skip fallback."""

    def test_disallowed_paths_accepts_allowlist_and_rejects_extras(self) -> None:
        sample = [
            "src/agent_handoff/cli.py",
            "tests/test_cli.py",
            "roles/implementer.md",
            "README.md",
            "LICENSE",
            ".gitignore",
            "pyproject.toml",
            ".github/workflows/ci.yml",
            "docs/plan.md",
            ".github/workflows/harness.yml",
            "NOTES.md",
        ]
        self.assertEqual(
            find_disallowed_paths(sample),
            ["docs/plan.md", ".github/workflows/harness.yml", "NOTES.md"],
        )

    def test_catches_user_paths_and_private_emails_while_allowing_placeholders(self) -> None:
        user_path = "/" + "Users/alice/repo"
        private_email = "alice" + "@company.com"
        self.assertTrue(find_content_violations("README.md", f"see {user_path}"))
        self.assertTrue(find_content_violations("README.md", f"mail {private_email}"))
        self.assertEqual(find_content_violations("tests/support.py", "test@example.invalid"), [])
        self.assertEqual(find_content_violations("pyproject.toml", "dev@example.com"), [])
        self.assertEqual(find_content_violations(".github/workflows/ci.yml", "uses: actions/checkout@v4"), [])

    def test_catches_private_key_blocks_and_token_patterns(self) -> None:
        key_block = "-----BEGIN " + "PRIVATE KEY-----"
        aws_key = "AKIA" + "ABCDEFGHIJKLMNOP"
        gh_token = "ghp_" + "a" * 36
        self.assertTrue(find_content_violations("src/x.py", key_block))
        self.assertTrue(find_content_violations("src/x.py", aws_key))
        self.assertTrue(find_content_violations("src/x.py", gh_token))

    def test_vietnamese_check_flags_letters_in_code_and_allows_math_symbols(self) -> None:
        self.assertTrue(find_content_violations("src/a.py", "msg = 'l\u1ed7i'"))
        self.assertTrue(find_content_violations("src/a.js", "// \u0111\u0103ng nh\u1eadp"))
        self.assertTrue(find_content_violations("src/a.sql", "-- a\u0301"))
        self.assertEqual(find_content_violations("src/agent_handoff/web/app.js", "label = '\u00d7 \u00b7 \u2713'"), [])
        self.assertEqual(find_content_violations("README.md", "\u0111"), [])

    def test_web_check_flags_dom_html_sinks_and_urls_only_under_web(self) -> None:
        for sink in ("el.inner" + "HTML = x", "el.outer" + "HTML = x", "el.insertAdjacent" + "HTML('x', y)"):
            self.assertTrue(find_content_violations("src/agent_handoff/web/app.js", sink), sink)
        self.assertTrue(find_content_violations("src/agent_handoff/web/index.html", "https:" + "//cdn.example"))
        self.assertEqual(find_content_violations("tests/test_x.py", "https:" + "//127.0.0.1:8765"), [])

    def test_skips_when_git_binary_or_checkout_is_unavailable(self) -> None:
        with patch("shutil.which", return_value=None):
            with self.assertRaises(unittest.SkipTest):
                _git_tracked_files(REPO_ROOT)

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(unittest.SkipTest):
                _git_tracked_files(Path(folder))


if __name__ == "__main__":
    unittest.main()
