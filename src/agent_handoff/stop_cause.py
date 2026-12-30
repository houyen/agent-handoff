"""Say why an agent stopped, from the last lines of its terminal.

Pure text matching, no host calls. The caller decides what to do with the answer. Only the single matching
line is kept, cut short, so the board never stores more of the agent's output than it needs to explain the stop.
"""

from __future__ import annotations

import re

EXCERPT_CHARS = 160
TAIL_LINES = 20
TAIL_CHARS = 2000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_QUOTA = re.compile(
    r"quota (?:reached|exceeded|exhausted)|usage limit|rate limit|limit (?:reached|exceeded)"
    r"|resource[_ ]exhausted|out of (?:credits|usage)|insufficient (?:quota|credits)|too many requests",
    re.IGNORECASE,
)
# Sign-in problems. Observed wording is not recorded for these yet, so the patterns are deliberately narrow.
_AUTH = re.compile(
    r"not logged in|please (?:log|sign) ?in|session expired|authentication (?:failed|required)"
    r"|invalid api key|\b401\b.{0,20}unauthorized|unauthorized",
    re.IGNORECASE,
)
# The model the profile names is gone. Wording printed by Claude Code and by Antigravity on 2026-12-30.
_MODEL = re.compile(
    r"issue with the selected model \(|model \S+ is not recognized as a known model",
    re.IGNORECASE,
)
STOP_CAUSES = frozenset({"quota", "auth", "model"})
_RESET = re.compile(r"resets? in\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?", re.IGNORECASE)


def _line_of(row: object) -> str | None:
    """Host rows are plain strings or small objects; anything else is not text and is skipped."""
    if isinstance(row, str):
        return row
    if isinstance(row, dict):
        for key in ("text", "line", "content"):
            if isinstance(row.get(key), str):
                return row[key]
    return None


def _reset_seconds(line: str) -> int | None:
    found = _RESET.search(line)
    if not found or not any(found.groups()):
        return None
    hours, minutes, seconds = (int(part or 0) for part in found.groups())
    return hours * 3600 + minutes * 60 + seconds


def classify_stop(rows: list) -> dict | None:
    """Return {"cause", "excerpt"} for the latest line that explains the stop, else None.

    cause is "quota" (with "reset_seconds": the wait the agent announced, or None), "auth", or "model" when
    the CLI does not know the model it was started with. A quota line anywhere in
    the tail wins over a sign-in line, because it is the more specific and more common reason."""
    lines = []
    for row in reversed(rows or []):
        line = _line_of(row)
        if line is not None:
            lines.append(_ANSI.sub("", line).strip())
    for line in lines:
        if _QUOTA.search(line):
            return {"cause": "quota", "excerpt": line[:EXCERPT_CHARS], "reset_seconds": _reset_seconds(line)}
    for line in lines:
        if _AUTH.search(line):
            return {"cause": "auth", "excerpt": line[:EXCERPT_CHARS]}
    for line in lines:
        if found := _MODEL.search(line):  # the message may sit far inside one long line of JSON
            return {"cause": "model", "excerpt": line[found.start():][:EXCERPT_CHARS]}
    return None


def format_tail(rows: list, max_lines: int = TAIL_LINES, max_chars: int = TAIL_CHARS) -> str:
    """Return the last `max_lines` non-empty ANSI-stripped lines from host rows, capped at `max_chars`."""
    if max_lines <= 0 or max_chars <= 0:
        return ""
    cleaned: list[str] = []
    for row in rows or []:
        line = _line_of(row)
        if line is None:
            continue
        text = _ANSI.sub("", line).strip()
        if text:
            cleaned.append(text)
    if not cleaned:
        return ""
    joined = "\n".join(cleaned[-max_lines:])
    if len(joined) > max_chars:
        return joined[-max_chars:]
    return joined
