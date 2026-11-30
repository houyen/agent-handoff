"""Spot untracked files that look like secrets, so they are not copied into an agent's worktree.

Only names and a bounded look at the start of each file are used. Nothing here returns or logs file content: the
answer is "name" or "content", and the caller shows the path only. This is a guard against copying by accident, not a
scanner: a secret in an odd place can still pass, and that is why tracked files and the agent's own output are
never filtered by it.
"""

from __future__ import annotations

import re
from pathlib import Path

SCAN_BYTES = 256 * 1024
MAX_SCANNED_FILE = 2_000_000

_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
_SECRET_DIRS = {".aws", ".ssh", ".gnupg"}
_SECRET_FILES = {".npmrc", ".netrc", ".pgpass"}
_KEY_FILE = re.compile(r"^id_(rsa|dsa|ecdsa|ed25519)(\.|$)")
_SERVICE_ACCOUNT = re.compile(r"^service-account.*\.json$")
# Words that mark a file as a secret only when it is a data or config file: tokenizer.py is source, token.json is not.
_WORDS = ("token", "credential", "secret")
_DATA_SUFFIXES = {"", ".json", ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".properties", ".xml"}
_CONTENT = re.compile(
    r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"|AKIA[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{35}"
)


def _name_reason(rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in _SECRET_DIRS for part in parts[:-1]):
        return True
    base = parts[-1].lower()
    if base.endswith(_TEMPLATE_SUFFIXES):
        return False
    if base == ".env" or base.startswith(".env."):
        return True
    if base in _SECRET_FILES or _KEY_FILE.match(base) or _SERVICE_ACCOUNT.match(base):
        return True
    suffix = Path(base).suffix
    if suffix in _KEY_SUFFIXES:
        return True
    return suffix in _DATA_SUFFIXES and any(word in base for word in _WORDS)


def _content_reason(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size > MAX_SCANNED_FILE:
            return False
        with path.open("rb") as handle:
            head = handle.read(SCAN_BYTES)
    except OSError:
        return False
    if b"\x00" in head:
        return False  # binary: a text pattern says nothing about it
    return _CONTENT.search(head.decode("utf-8", errors="replace")) is not None


def secret_reason(root: Path, rel: str) -> str | None:
    """"name" or "content" when the untracked file `rel` under `root` looks like a secret, else None."""
    if _name_reason(rel):
        return "name"
    return "content" if _content_reason(Path(root) / rel) else None
