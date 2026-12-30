"""Agent registry: which agents and accounts the board may hand work to, kept as data, not code.

The registry is one JSON file (default: <home>/agents.json). Adding or removing an agent, or giving
an account an expiry date, is an edit to that file (or `agent-handoff agent ...`), never a code change.
It answers only "may this agent be used now". It does not start anything; transports do that.

`expires_on` is the first day the agent is NOT usable (a subscription ending on that date is
treated as already gone that day, so nothing is dispatched into a login about to lapse).
"""

from __future__ import annotations

import functools
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, fields, replace as replace_fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .errors import InvalidInput, NotFound, TransportError
from .file_lock import file_lock

LAUNCH_MODES = ("new", "terminal")
HOSTS = ("orca", "subprocess")
SUBPROCESS_CLIS = ("claude", "codex", "antigravity")
MAX_LAUNCH_ARGS = 12
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# Typed into a shell, so only plain words, paths, flags and key=value are allowed: no quoting, no operators.
ROLES = ("planner", "researcher", "implementer", "verifier", "recorder")
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_WORD = re.compile(r"^[A-Za-z0-9_./=:@,+-]+$")
# launch_args become argv without a shell, so a narrow tool pattern like Bash(git *) fits in one entry. Still no
# quoting, expansion or operator characters, and no leading/trailing space, in case an entry is ever shown in a shell.
_LAUNCH_ARG = re.compile(r"^[A-Za-z0-9_./=:@,+()*-](?:[A-Za-z0-9_./=:@,+()* -]{0,198}[A-Za-z0-9_./=:@,+()*-])?$")
_COMMAND = re.compile(r"^[A-Za-z0-9_./=:@,+-]+( [A-Za-z0-9_./=:@,+-]+){0,7}$")


@dataclass(frozen=True)
class AgentProfile:
    name: str
    agent_cli: str  # agent CLI id, for example codex, claude, antigravity
    host: str = "orca"  # where the agent runs: orca or subprocess
    launch: str = "new"  # new: open a fresh agent; terminal: reuse a terminal the user prepared
    model: str | None = None
    effort: str | None = None
    terminal_title: str | None = None  # launch=terminal: title of the prepared terminal to reuse
    # launch=terminal: command that starts the agent in a new terminal when none exists yet. Optional: without
    # it the board only reuses a terminal that is already there.
    launch_command: str | None = None
    # host=subprocess: extra CLI words; each must match _LAUNCH_ARG, at most 12. The board never adds permission flags itself.
    launch_args: list[str] = field(default_factory=list)
    account: str | None = None  # free-text label of the login behind this profile (never a secret)
    enabled: bool = True
    expires_on: date | None = None
    note: str = ""
    # Models to fall back on, in order, when `model` has hit its quota. Declared by the user, never chosen by the board.
    fallback_models: list = field(default_factory=list)
    # Why a model (or, under "*", the whole profile) is paused: {model: {"cause", "at", "until"}}. Written by the
    # board when an agent stops on a spent quota or a lost sign-in. `until` is when the agent said it resets, or None
    # when only the user can lift it (`agent unblock`, or replacing the profile).
    blocks: dict = field(default_factory=dict)
    # Model choice by task. model_tiers: {"strong"|"balanced"|"fast": [[model id, ...], ...]}, each inner list one
    # rank of models that are equals (the one whose quota group has most room is used). role_tiers: {role: tier}.
    # Tiers follow the Claude scale (strong ~ Opus, balanced ~ Sonnet, fast ~ Haiku). The reserve is the fraction
    # of a quota window below which a model group is left alone.
    model_tiers: dict = field(default_factory=dict)
    role_tiers: dict = field(default_factory=dict)
    reserve_weekly: float = 0.10
    reserve_five_hour: float = 0.25  # P10 calibration 22/12: covers a p90 attempt (about 23 points)
    # Command that reads this account's quota, a single word. Default: `agy`, or the first word of launch_command.
    quota_command: str | None = None
    # Profiles that share a pool are interchangeable accounts of one agent: a send to "pool:<name>" runs on the
    # one that has the most room for the task. Pool members must list their models by tier.
    pool: str | None = None
    hold_for_quota: bool = False
    max_active: int = 1
    # Roles for which the board page lists this profile first. A pool is suggested when one of its members is.
    suggest_for: list = field(default_factory=list)

    def validate(self) -> None:
        if not _NAME.match(self.name or ""):
            raise InvalidInput("agent name must be 1-40 chars of a-z, 0-9, '_' or '-'")
        if not isinstance(self.agent_cli, str) or not self.agent_cli.strip():
            raise InvalidInput("agent_cli must not be blank")
        if self.host not in HOSTS:
            raise InvalidInput(f"host must be one of {HOSTS}")
        if not isinstance(self.launch_args, list):
            raise InvalidInput("launch_args must be a list of plain words")
        if self.launch_args:
            if self.host != "subprocess":
                raise InvalidInput("launch_args only applies to a subprocess-host profile")
            if len(self.launch_args) > MAX_LAUNCH_ARGS:
                raise InvalidInput(f"launch_args may contain at most {MAX_LAUNCH_ARGS} words")
            if any(not isinstance(arg, str) or not _LAUNCH_ARG.match(arg) for arg in self.launch_args):
                raise InvalidInput("launch_args entries must be plain words, paths, flags, KEY=VALUE or a tool pattern "
                                   "like Bash(git *), without shell characters")
        if not isinstance(self.hold_for_quota, bool):
            raise InvalidInput("hold_for_quota must be a boolean")
        if self.hold_for_quota and self.agent_cli != "codex":
            raise InvalidInput("hold_for_quota is only available for Codex profiles")
        if self.hold_for_quota and self.pool is not None:
            raise InvalidInput("hold_for_quota cannot be combined with pool membership")
        if type(self.max_active) is not int or not 1 <= self.max_active <= 10:
            raise InvalidInput("max_active must be an integer from 1 to 10")
        if self.launch not in LAUNCH_MODES:
            raise InvalidInput(f"launch must be one of {LAUNCH_MODES}")
        if self.host == "subprocess":
            if self.agent_cli not in SUBPROCESS_CLIS:
                raise InvalidInput(f"subprocess host requires agent_cli to be one of {SUBPROCESS_CLIS}")
            if self.launch != "new":
                raise InvalidInput("subprocess host requires launch='new'")
        if self.launch == "new" and not self.model and not self.model_tiers:
            raise InvalidInput("a profile that opens a new session needs a model: the host refuses to start one without")
        models = [self.model, *self.fallback_models]
        if self.fallback_models:
            if self.launch != "new" or not self.model:
                raise InvalidInput("fallback_models need a profile that opens a new session with a model")
            if any(not isinstance(m, str) or not m.strip() for m in self.fallback_models) or len(set(models)) != len(models):
                raise InvalidInput("fallback_models must be distinct, non-blank model ids that differ from model")
        if not isinstance(self.blocks, dict):
            raise InvalidInput("blocks must be an object")
        if (not isinstance(self.suggest_for, list) or any(role not in ROLES for role in self.suggest_for)
                or len(set(self.suggest_for)) != len(self.suggest_for)):
            raise InvalidInput(f"suggest_for must be distinct roles from {ROLES}")
        if self.pool is not None and not _NAME.match(self.pool):
            raise InvalidInput("pool must be 1-40 chars of a-z, 0-9, '_' or '-'")
        self._validate_tiers()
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

    def _validate_tiers(self) -> None:
        if not isinstance(self.model_tiers, dict) or not isinstance(self.role_tiers, dict):
            raise InvalidInput("model_tiers and role_tiers must be objects")
        if self.model_tiers or self.hold_for_quota:
            for value in (self.reserve_weekly, self.reserve_five_hour):
                if not isinstance(value, (int, float)) or not 0 <= value < 1:
                    raise InvalidInput("reserve must be a fraction from 0 up to, not including, 1")
        if not self.model_tiers:
            if self.role_tiers:
                raise InvalidInput("role_tiers need model_tiers")
            return
        if self.launch == "terminal" and not self.launch_command:
            raise InvalidInput("a terminal profile can choose models only if launch_command can start one per model")
        for tier, ranks in self.model_tiers.items():
            if tier not in ("strong", "balanced", "fast"):
                raise InvalidInput("tiers are strong, balanced and fast")
            if not isinstance(ranks, list) or not ranks:
                raise InvalidInput(f"tier {tier!r} needs at least one rank of models")
            for rank in ranks:
                if (not isinstance(rank, list) or not rank or len(set(rank)) != len(rank)
                        or any(not isinstance(m, str) or not _MODEL_ID.match(m) for m in rank)):
                    raise InvalidInput(f"each rank of tier {tier!r} must be distinct model ids")
        for role, tier in self.role_tiers.items():
            if role not in ROLES or tier not in self.model_tiers:
                raise InvalidInput(f"role_tiers {role!r}: {tier!r} must name a role and a tier that has models")
        if self.quota_command is not None and not _WORD.match(self.quota_command):
            raise InvalidInput("quota_command must be a single plain word")

    def to_json(self) -> dict:
        data = asdict(self)
        data["expires_on"] = self.expires_on.isoformat() if self.expires_on else None
        if not data["suggest_for"]:
            del data["suggest_for"]  # a board from before this field refuses entries it does not know
        return data

    @classmethod
    def from_json(cls, data: dict) -> "AgentProfile":
        known = {f.name for f in fields(cls)}
        values = dict(data)
        if "orca_agent" in values:
            legacy = values.pop("orca_agent")
            if "agent_cli" in values:
                if values["agent_cli"] != legacy:
                    raise InvalidInput("agent entry has conflicting agent_cli and orca_agent values")
            else:
                values["agent_cli"] = legacy
        extra = set(values) - known
        if extra:
            raise InvalidInput(f"unknown agent fields: {sorted(extra)}")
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


def _mutating(method):
    """Run a registry change under the file lock: the service and the CLI both change this file."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with file_lock(self.path):
            return method(self, *args, **kwargs)

    return wrapper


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
        _validate_pool_hosts(profiles)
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

    @_mutating
    def add(
        self, profile: AgentProfile, replace: bool = False, *, preserve_reserves: tuple[str, ...] = (),
    ) -> AgentProfile:
        profiles = self._load()
        previous = profiles.get(profile.name)
        if previous is not None:
            if not replace:
                raise InvalidInput(f"agent {profile.name!r} already exists; remove it or replace explicitly")
            if preserve_reserves:
                profile = replace_fields(profile, **{field: getattr(previous, field) for field in preserve_reserves})
        profile.validate()
        profiles[profile.name] = profile
        _validate_pool_hosts(profiles)
        _refuse_shared_account(profile, profiles)
        self._save(profiles)
        return profile

    @_mutating
    def remove(self, name: str) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        del profiles[name]
        self._save(profiles)

    @_mutating
    def set_enabled(self, name: str, enabled: bool) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        profiles[name] = AgentProfile.from_json({**profiles[name].to_json(), "enabled": enabled})
        self._save(profiles)

    @_mutating
    def set_suggested(self, name: str, roles: list[str]) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        profile = replace_fields(profiles[name], suggest_for=list(roles))
        profile.validate()
        profiles[name] = profile
        self._save(profiles)

    @_mutating
    def block(self, name: str, cause: str, model: str | None = None, until: datetime | None = None,
              when: datetime | None = None) -> None:
        """Pause one model (quota spent or model gone, with a known model) or, otherwise, the whole profile."""
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        key = model if cause in ("quota", "model") and model else BLOCK_ALL
        blocks = dict(profiles[name].blocks)
        blocks[key] = {"cause": cause, "at": (when or _now()).isoformat(), "until": until.isoformat() if until else None}
        profiles[name] = AgentProfile.from_json({**profiles[name].to_json(), "blocks": blocks})
        self._save(profiles)

    @_mutating
    def clear_blocked(self, name: str, model: str | None = None, *, cause: str | None = None) -> None:
        profiles = self._load()
        if name not in profiles:
            raise NotFound(f"no agent named {name!r}")
        blocks = {key: block for key, block in profiles[name].blocks.items()
                  if (model is not None and key != model) or (cause is not None and block["cause"] != cause)}
        profiles[name] = AgentProfile.from_json({**profiles[name].to_json(), "blocks": blocks})
        self._save(profiles)

    def gate(self, name: str, today: date | None = None, now: datetime | None = None) -> tuple[AgentProfile, dict]:
        """The profile and the pauses in force on its models, or TransportError.

        Raises unknown_agent, agent_disabled, agent_expired, or agent_quota_blocked / agent_auth_blocked when the
        whole profile is paused. Pauses on single models are returned for the caller to route around."""
        profile = self._load().get(name)
        if profile is None:
            raise TransportError(f"no agent named {name!r}", code="unknown_agent")
        if not profile.enabled:
            raise TransportError(f"agent {name!r} is disabled", code="agent_disabled")
        if profile.expires_on is not None and (today or date.today()) >= profile.expires_on:
            raise TransportError(f"agent {name!r} expired on {profile.expires_on.isoformat()}", code="agent_expired")
        moment = now or _now()
        active = {key: block for key, block in profile.blocks.items() if _in_force(block, moment)}
        if BLOCK_ALL in active:
            raise _paused(name, [active[BLOCK_ALL]])
        return profile, active

    def usable_model(self, name: str, today: date | None = None, now: datetime | None = None) -> tuple[AgentProfile, str | None]:
        """The profile and the model to start it with, or TransportError (see gate).

        The model is the first of `model` and `fallback_models` that is not paused; None for a profile that sets no
        model (it reuses a terminal). A pause that carries a reset time ends by itself when that time comes."""
        profile, active = self.gate(name, today=today, now=now)
        return profile, pick_listed_model(profile, active)

    def pool_members(self, pool: str) -> list[AgentProfile]:
        """The profiles of a pool, by name. Each is checked for use on its own at send time."""
        return [p for p in self.list() if p.pool == pool]

    def active_blocks(self, name: str, now: datetime | None = None) -> dict:
        """The pauses in force on a profile, {model or "*": block}. Pauses whose reset time has passed are not listed."""
        profile = self.get(name)
        moment = now or _now()
        return {key: block for key, block in profile.blocks.items() if _in_force(block, moment)}

    def require_usable(self, name: str, today: date | None = None, now: datetime | None = None) -> AgentProfile:
        """Return the profile or raise TransportError (see usable_model)."""
        return self.usable_model(name, today=today, now=now)[0]


BLOCK_ALL = "*"
POOL_PREFIX = "pool:"


def is_pool_ref(name: str) -> bool:
    return name.startswith(POOL_PREFIX)

# Models by tier for an Antigravity account, on the Claude scale, aligned with `agy models` (1.6.x): Gemini 4 Neon and
# Carbon are Opus-class (Neon is faster and cheaper; Carbon spends more thinking for long-horizon work); Hydrogen and
# Helium are Sonnet-class / fast everyday models available on all plans; Claude Opus 5.5 and Sonnet 5.5 sit in the
# separate third-party quota group and are not listed: one Claude attempt spends about five times the quota of a Gemini
# one and often stops half way. A send can still name one by its full id. Ranks are tried in order; models in one inner
# list are equals: the one whose quota group has the most room is used. Edit the profile to change any of it.
ANTIGRAVITY_PRESET = {
    "model_tiers": {
        "strong": [["gemini-4-neon-high"], ["gemini-4-carbon-high"]],
        "balanced": [["gemini-4-hydrogen-high"], ["gemini-helium-high"]],
        "fast": [["gemini-4-hydrogen-low"], ["gemini-helium-low"]],
    },
    "role_tiers": {
        "planner": "strong", "verifier": "strong", "implementer": "balanced", "researcher": "balanced",
        "recorder": "fast",
    },
}


def pick_listed_model(profile: AgentProfile, active: dict) -> str | None:
    """`model`, else the first fallback that is not paused. None when the profile sets no model."""
    candidates = [profile.model, *profile.fallback_models] if profile.model else []
    if not candidates:
        return None
    free = [m for m in candidates if m not in active]
    if not free:
        raise _paused(profile.name, [active[m] for m in candidates])
    return free[0]


def _validate_pool_hosts(profiles: dict[str, AgentProfile]) -> None:
    """Refuse pools whose members run on different hosts."""
    hosts_by_pool: dict[str, str] = {}
    for profile in profiles.values():
        if profile.pool is None:
            continue
        existing = hosts_by_pool.get(profile.pool)
        if existing is not None and existing != profile.host:
            raise InvalidInput(f"pool {profile.pool!r} cannot mix hosts ({existing!r} and {profile.host!r})")
        hosts_by_pool[profile.pool] = profile.host


def shared_pool_accounts(profiles: list[AgentProfile]) -> list[tuple[str, list[str]]]:
    """Pools in which several members read the same account's quota: [(pool, [member names])]."""
    members: dict[tuple[str, str], list[str]] = {}
    for profile in profiles:
        command = quota_command_of(profile)
        if profile.pool is not None and command:
            members.setdefault((profile.pool, command), []).append(profile.name)
    return [(pool, names) for (pool, _), names in sorted(members.items()) if len(names) > 1]


def _refuse_shared_account(profile: AgentProfile, profiles: dict[str, AgentProfile]) -> None:
    """Refuse a pool member that is the same account as another one: the pool would count one quota twice.

    Checked when a profile is added, not when the file is read, so an older file keeps working (doctor names it)."""
    for pool, names in shared_pool_accounts(list(profiles.values())):
        if profile.name in names:
            other = next(name for name in names if name != profile.name)
            launcher_hint = (
                "--quota-command LAUNCHER"
                if profile.host == "subprocess"
                else "--launch terminal --terminal-title NAME --launch-command LAUNCHER"
            )
            raise InvalidInput(
                f"agent {profile.name!r} uses the same account as {other!r} in pool {pool!r} "
                f"(both read quota with {quota_command_of(profile)!r}); give it its own launcher: "
                f"{launcher_hint}")


def quota_command_of(profile: AgentProfile) -> str | None:
    """The command that reads this profile's account quota, or None for agents that have no such reading."""
    if profile.quota_command:
        return profile.quota_command
    if profile.agent_cli != "antigravity":
        return None
    if profile.launch == "terminal" and profile.launch_command:
        return profile.launch_command.split()[0]
    return "agy"
_RESET_MARGIN = timedelta(seconds=15)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def reset_time(seconds: int | None, now: datetime | None = None) -> datetime | None:
    """When a quota that said "resets in N seconds" is over, with a small margin so the first try is not too early."""
    return (now or _now()) + timedelta(seconds=seconds) + _RESET_MARGIN if seconds else None


def _in_force(block: dict, now: datetime) -> bool:
    until = block.get("until")
    return until is None or now < datetime.fromisoformat(until)


def _paused(name: str, blocks: list[dict]) -> TransportError:
    cause = blocks[0].get("cause")
    code = {"quota": "agent_quota_blocked", "auth": "agent_auth_blocked",
            "model": "agent_model_missing"}.get(cause, "agent_blocked")
    ends = [b["until"] for b in blocks if b.get("until")]
    unblock = f"`agent unblock --name {name}`"
    when = f"until {min(ends)} (or run {unblock} to try sooner)" if len(ends) == len(blocks) else f"until you run {unblock}"
    reason = "its usage limit was reached" if cause == "quota" else "it needs to sign in again" if cause == "auth" else str(cause)
    if cause == "model":
        reason = "its agent does not know the model it was started with; change the profile's model"
    return TransportError(f"agent {name!r} is paused: {reason}; it stays paused {when}", code=code)
