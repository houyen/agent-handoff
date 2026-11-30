"""Agent registry: which agents and accounts the board may hand work to, kept as data, not code.

The registry is one JSON file (default: <home>/agents.json). Adding or removing an agent, or giving
an account an expiry date, is an edit to that file (or `agent-handoff agent ...`), never a code change.
It answers only "may this agent be used now". It does not start anything; transports do that.

`expires_on` is the first day the agent is NOT usable (a subscription ending on that date is
treated as already gone that day, so nothing is dispatched into a login about to lapse).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timezone
from pathlib import Path

from .errors import InvalidInput, NotFound, TransportError

LAUNCH_MODES = ("new", "terminal")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# Typed into a shell, so only plain words, paths, flags and key=value are allowed: no quoting, no operators.
_COMMAND = re.compile(r"^[A-Za-z0-9_./=:@,+-]+( [A-Za-z0-9_./=:@,+-]+){0,7}$")


@dataclass(frozen=True)
class AgentProfile:
    name: str
    orca_agent: str  # Orca agent id, for example codex, claude, antigravity
    launch: str = "new"  # new: Orca opens a fresh agent; terminal: reuse a terminal the user prepared
    model: str | None = None
    effort: str | None = None
    terminal_title: str | None = None  # launch=terminal: title of the prepared terminal to reuse
    # launch=terminal: command that starts the agent in a new terminal when none exists yet. Optional: without
    # it the board only reuses a terminal that is already there.
    launch_command: str | None = None
    account: str | None = None  # free-text label of the login behind this profile (never a secret)
    enabled: bool = True
    expires_on: date | None = None
    note: str = ""
    # Set by the board when the agent stopped for a reason that will not fix itself (a spent quota). Dispatch
    # refuses the profile until `agent unblock`, or until the profile is replaced, for example with another model.
    blocked_at: str | None = None
    blocked_reason: str | None = None

    def validate(self) -> None:
        if not _NAME.match(self.name or ""):
            raise InvalidInput("agent name must be 1-40 chars of a-z, 0-9, '_' or '-'")
        if not (self.orca_agent or "").strip():
            raise InvalidInput("orca_agent must not be blank")
        if self.launch not in LAUNCH_MODES:
            raise InvalidInput(f"launch must be one of {LAUNCH_MODES}")
        if self.launch == "new" and not self.model:
            raise InvalidInput("a profile that opens a new session needs a model: the host refuses to start one without")
        if self.effort and not self.model:
            raise InvalidInput("effort requires a model")
        if self.launch_command is not None:
            if self.launch != "terminal":
                raise InvalidInput("launch_command only applies to a terminal-launch profile")
            if not _COMMAND.match(self.launch_command):
                raise InvalidInput("launch_command may only contain plain words, paths, flags and KEY=VALUE")
        if self.launch == "terminal":
            # Orca refuses --model/--effort together with --terminal; the profile of that terminal decides.
            if self.model or self.effort:
                raise InvalidInput("a terminal-launch profile cannot set model or effort")
            if not (self.terminal_title or "").strip():
                raise InvalidInput("a terminal-launch profile needs terminal_title")

    def to_json(self) -> dict:
        data = asdict(self)
        data["expires_on"] = self.expires_on.isoformat() if self.expires_on else None
        return data

    @classmethod
    def from_json(cls, data: dict) -> "AgentProfile":
        known = {f.name for f in fields(cls)}
        extra = set(data) - known
        if extra:
            raise InvalidInput(f"unknown agent fields: {sorted(extra)}")
        values = dict(data)
        raw = values.get("expires_on")
        if raw:
            try:
                values["expires_on"] = date.fromisoformat(raw)
            except (TypeError, ValueError) as error:
                raise InvalidInput(f"expires_on must be YYYY-MM-DD, got {raw!r}") from error
        else:
            values["expires_on"] = None
        try:
            return cls(**values)
        except TypeError as error:
            raise InvalidInput(f"invalid agent entry: {error}") from error


class AgentRegistry:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def _load(self) -> dict[str, AgentProfile]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            entries = raw["agents"]
            if not isinstance(entries, list):
                raise TypeError("agents must be a list")
        except (ValueError, KeyError, TypeError) as error:
            # A damaged file must stop dispatch, not silently become "no agents configured".
            raise InvalidInput(f"agent registry {self.path.name} is unreadable: {error}") from error
        profiles = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise InvalidInput("agent registry entries must be objects")
            profile = AgentProfile.from_json(entry)
            profile.validate()
            profiles[profile.name] = profile
        return profiles

    def _save(self, profiles: dict[str, AgentProfile]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"agents": [p.to_json() for p in sorted(profiles.values(), key=lambda p: p.name)]},
                          indent=2, sort_keys=True) + "\n"
        handle, temp = tempfile.mkstemp(dir=self.path.parent, prefix=".agents-", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(body)
            os.replace(temp, self.path)
        except BaseException:
            if os.path.exists(temp):
                os.unlink(temp)
            raise

    def list(self) -> list[AgentProfile]:
        return sorted(self._load().values(), key=lambda p: p.name)

    def get(self, name: str) -> AgentProfile:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        return profiles[name]

    def add(self, profile: AgentProfile, replace: bool = False) -> None:
        profile.validate()
        profiles = self._load()
        if profile.name in profiles and not replace:
            raise InvalidInput(f"agent {profile.name!r} already exists; remove it or replace explicitly")
        profiles[profile.name] = profile
        self._save(profiles)

    def remove(self, name: str) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        del profiles[name]
        self._save(profiles)

    def set_enabled(self, name: str, enabled: bool) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        profiles[name] = AgentProfile.from_json({**profiles[name].to_json(), "enabled": enabled})
        self._save(profiles)

    def set_blocked(self, name: str, reason: str, when: datetime | None = None) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        stamp = (when or datetime.now(timezone.utc)).isoformat()
        profiles[name] = AgentProfile.from_json({**profiles[name].to_json(), "blocked_at": stamp, "blocked_reason": reason})
        self._save(profiles)

    def clear_blocked(self, name: str) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        profiles[name] = AgentProfile.from_json({**profiles[name].to_json(), "blocked_at": None, "blocked_reason": None})
        self._save(profiles)

    def require_usable(self, name: str, today: date | None = None) -> AgentProfile:
        """Return the profile or raise TransportError(unknown_agent | agent_disabled | agent_expired | agent_quota_blocked)."""
        profile = self._load().get(name)
        if profile is None:
            raise TransportError(f"no agent named {name!r}", code="unknown_agent")
        if not profile.enabled:
            raise TransportError(f"agent {name!r} is disabled", code="agent_disabled")
        if profile.expires_on is not None and (today or date.today()) >= profile.expires_on:
            raise TransportError(f"agent {name!r} expired on {profile.expires_on.isoformat()}", code="agent_expired")
        if profile.blocked_at:
            code = "agent_quota_blocked" if profile.blocked_reason == "quota" else "agent_blocked"
            raise TransportError(
                f"agent {name!r} is paused since {profile.blocked_at}: {profile.blocked_reason}. "
                f"Check the account, then run `agent unblock --name {name}`",
                code=code,
            )
        return profile
