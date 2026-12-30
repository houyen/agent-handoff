"""Which Claude model really did the work, read from the session transcript Claude Code keeps on this machine.

A profile may name an alias such as `sonnet`, so the profile does not say which version ran. Only the model id is taken
from the transcript; nothing else in it is kept. It is looked up by the attempt's own working copy, a folder no other
attempt uses, so work done directly in a shared folder has no answer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .agents import AgentProfile

_MODEL = re.compile(r"^claude-[a-z0-9.-]{1,60}$")
_CONFIG_WORD = "CLAUDE_CONFIG_DIR="


def config_dir_of(profile: AgentProfile, env) -> Path:
    """The Claude config folder this profile runs with: named in its launch command, else by the environment."""
    for word in (profile.launch_command or "").split():
        if word.startswith(_CONFIG_WORD):
            return Path(word[len(_CONFIG_WORD):]).expanduser()
    return Path(env.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()


def model_used(copy: Path | str, config_dir: Path) -> str | None:
    """The last model that answered in the newest session of this working copy, or None when that is not known."""
    folder = config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(copy))
    try:
        newest = max(folder.glob("*.jsonl"), key=lambda path: path.stat().st_mtime, default=None)
        if newest is None:
            return None
        found = None
        with newest.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                found = _model_of(line) or found
        return found
    except OSError:
        return None


def _model_of(line: str) -> str | None:
    if '"assistant"' not in line:
        return None
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("type") != "assistant" or row.get("isSidechain"):
        return None
    message = row.get("message")
    model = message.get("model") if isinstance(message, dict) else None
    return model if isinstance(model, str) and _MODEL.match(model) else None
