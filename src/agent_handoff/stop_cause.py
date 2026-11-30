"""Say why an agent stopped, from the last lines of its terminal.

Pure text matching, no host calls. The caller decides what to do with the answer. Only the single matching
line is kept, cut short, so the board never stores more of the agent's output than it needs to explain the stop.
"""

from __future__ import annotations

import re

EXCERPT_CHARS = 160
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_QUOTA = re.compile(
    r"quota (?:reached|exceeded|exhausted)|usage limit|rate limit|limit (?:reached|exceeded)"
    r"|resource[_ ]exhausted|out of (?:credits|usage)|insufficient (?:quota|credits)|too many requests",
    re.IGNORECASE,
)


def _line_of(row: object) -> str | None:
    """Host rows are plain strings or small objects; anything else is not text and is skipped."""
    if isinstance(row, str):
        return row
    if isinstance(row, dict):
        for key in ("text", "line", "content"):
            if isinstance(row.get(key), str):
                return row[key]
    return None


def classify_stop(rows: list) -> dict | None:
    """Return {"cause": "quota", "excerpt": <one clean line>} for the latest matching line, else None."""
    for row in reversed(rows or []):
        line = _line_of(row)
        if line is None:
            continue
        clean = _ANSI.sub("", line).strip()
        if _QUOTA.search(clean):
            return {"cause": "quota", "excerpt": clean[:EXCERPT_CHARS]}
    return None
