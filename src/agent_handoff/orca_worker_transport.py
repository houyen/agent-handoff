"""SessionTransport that hands a prompt to a NEW supervised Orca worker (or a prepared terminal).

`session_ref` names an agent profile from the registry, optionally followed by an Orca worktree selector:
    codex-main                      worktree "current"
    codex-main@path:/work/repo      worktree selector after the first '@'
The profile decides the Orca agent, model, launch mode and whether the agent may be used today
(enabled, not expired). Adding or removing an agent never touches this code.

Delivery follows the SessionTransport contract:
  * `send` first asks the host whether this request key already produced a worker, and replays that
    result instead of starting a second one. It never retries a failed start by itself.
  * A start whose turn was not observed (or whose reply was lost) raises AmbiguousSend.
  * `reconcile` only reads host records. The host cannot prove a request never arrived, so it answers
    DELIVERED or UNKNOWN, never ABSENT.
Finished work is learned from durable dispatch state through `completion`, not from consumable mail.
"""

from __future__ import annotations

import json
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from dataclasses import replace
from datetime import datetime, timezone

from .agent_quota import ModelCatalog, QuotaReader, window_left
from .agents import AgentProfile, AgentRegistry, is_pool_ref, pick_listed_model, quota_command_of, reset_time
from .model_router import DEFAULT_SPEND, GroupLoad, NoModelAvailable, QuotaBusy, RouterConfig, choose_model, keep_only
from .errors import BoardError, TransportError
from .orca_cli import OrcaCli
from .stop_cause import STOP_CAUSES, classify_stop, format_tail
from .json_map import JsonMap
from .terminal_lanes import LaneStore
from .orca_orchestration import (
    ATTENTION_TYPES,
    FoundWorker,
    OrcaOrchestration,
    WorkerRequest,
    run_objective,
)
from .transport import (
    AmbiguousSend,
    PEER_WORKER_ENDED,
    Presence,
    ReconcileResult,
    Receipt,
    TargetInfo,
    TargetKind,
    Tri,
)

KIND_BY_AGENT_CLI = {
    "claude": TargetKind.CLAUDE_AGENT,
    "codex": TargetKind.CODEX_AGENT,
    "antigravity": TargetKind.ANTIGRAVITY_AGENT,
}
ORCA_ID_BY_CLI = {
    "claude": "claude",
    "codex": "codex",
    "antigravity": "antigravity",
}


def _orca_id(agent_cli: str) -> str:
    """Map a profile's agent_cli to the Orca agent id (identity today)."""
    return ORCA_ID_BY_CLI.get(agent_cli, agent_cli)
# Host dispatch states in which the prompt is known to have reached a started worker.
STARTED_STATES = frozenset({"ready", "running", "succeeded"})
# Host dispatch states in which the worker finished without succeeding.
FAILED_STATES = frozenset({"failed", "abandoned", "cancelled"})
# A terminal counts as settled (ready to type into, not busy) after this many reads in a row show no new
# output. Observed: a start-up spinner prints constantly, an idle agent only redraws now and then.
SETTLE_READS = 3
SETTLE_INTERVAL_S = 1.0
NEW_TERMINAL_TIMEOUT_S = 60.0
EXISTING_TERMINAL_TIMEOUT_S = 15.0
BANNER_DISMISS_TEXT = "esc to dismiss"
BANNER_TAIL_LINES = 20
POOL_READERS = 4  # accounts of a pool whose quota is read at the same time
RUN_INDEX_LIMIT = 5000  # newest Runs remembered by request; the host keeps all of them and cannot delete any


# TransportError code: the board no longer wants this attempt sent (see `require_still_wanted`). Nothing was sent.
NO_LONGER_WANTED = "no_longer_wanted"
# TransportError code: a model has room on the reading, but not after the attempts still running on its group.
# Nothing was sent; the dispatcher puts the attempt back to wait. The ids it waits on are in hints["quota_busy_on"].
QUOTA_BUSY = "quota_busy"


def _group_load(command: str | None, hints: dict | None) -> dict[str, GroupLoad]:
    """Per quota group, the attempts the dispatcher says are still running on this account, with their expected
    spend (`hints["in_flight"]`, `hints["spend_estimates"]`). Empty for an account that has no quota command."""
    if not command or not hints:
        return {}
    counts: dict[str, int] = {}
    for entry in hints.get("in_flight") or ():
        if entry.get("account") == command and entry.get("group"):
            counts[entry["group"]] = counts.get(entry["group"], 0) + 1
    estimates = hints.get("spend_estimates") or {}
    load = {}
    for group, count in counts.items():
        spend = {**DEFAULT_SPEND, **(estimates.get(group) or {})}
        load[group] = GroupLoad(count, float(spend["weekly"]), float(spend["five_hour"]))
    return load


def _in_flight_ids(command: str | None, hints: dict | None) -> list[str]:
    return [entry["attempt_id"] for entry in (hints or {}).get("in_flight") or ()
            if command and entry.get("account") == command and entry.get("attempt_id")]


def require_still_wanted(hints: dict | None) -> None:
    """Ask the dispatcher, through `hints["still_wanted"]`, whether the attempt is still wanted right now.

    Call it after the slow parts of a send (routing, preparing a terminal) and before waking an agent. A reason
    back raises a plain TransportError: nothing has been sent, so the attempt can end cleanly, never as unknown."""
    check = hints.get("still_wanted") if hints is not None else None
    if check is None:
        return
    reason = check()
    if reason:
        raise TransportError(f"the board no longer wants this attempt sent: {reason}", code=NO_LONGER_WANTED)


def split_ref(session_ref: str) -> tuple[str, str]:
    name, _, worktree = session_ref.partition("@")
    return name, worktree or "current"


class ProfileRoutingMixin:
    """Shared profile/pool model routing, quota reading, preview, and stop-cause blocking for profile transports."""

    _registry: AgentRegistry
    _quota: QuotaReader
    _clock: Callable[[], datetime]

    def _route_for_send(
        self,
        name: str,
        pooled: bool,
        profile: AgentProfile | None,
        active: dict | None,
        hints: dict | None,
        *,
        eligible: Callable[[AgentProfile], bool] | None = None,
    ) -> tuple[AgentProfile, str | None]:
        """Choose the profile (for pools) and model, recording routing events and timings in `hints`."""
        routing_events = hints.get("routing_events") if hints is not None else None
        timings = hints.get("timings_ms") if hints is not None else None
        routing_started = time.monotonic()
        outcome = "routing_error"
        model: str | None = None
        try:
            if pooled:
                profile, choice = self._resolve_pool(name, hints, fresh=True, eligible=eligible)
                model = choice.model
                if hints is not None:
                    hints["choice"] = self._choice_record(profile, choice, pooled=True, only=hints.get("model"))
            else:
                assert profile is not None and active is not None
                model = self._choose_model(profile, active, hints, fresh=True)
            outcome = "selected" if profile.model_tiers else "fixed_profile"
            return profile, model
        except TransportError as error:
            outcome = error.code
            raise
        finally:
            if routing_events is not None:
                requested_tier = hints.get("tier") or "auto"
                detail = {"pooled": pooled,
                          "requested_tier": requested_tier if requested_tier in ("auto", "strong", "balanced", "fast")
                          else "invalid"}
                choice_info = hints.get("choice")
                if outcome == "selected" and choice_info and profile is not None:
                    detail.update(model=choice_info["model"], tier=choice_info["tier"],
                                  provider=profile.agent_cli, downgraded=choice_info["downgraded"])
                    if choice_info.get("quota_stale"):
                        detail["quota_stale"] = True
                    detail.update({f"{key}_pct": round(value * 100, 2)
                                   for key, value in choice_info.get("quota_before", {}).items()})
                elif outcome == "fixed_profile" and profile is not None:
                    detail.update(provider=profile.agent_cli)
                    if model is not None:
                        detail["model"] = model
                routing_events.append(("model_route", outcome, detail, int((time.monotonic() - routing_started) * 1000)))
            if timings is not None:
                timings["model_routing"] = int((time.monotonic() - routing_started) * 1000)

    def _route(self, profile: AgentProfile, active: dict, role: str | None, tier: str, *, fresh: bool = False,
               routing_events=None, hints: dict | None = None):
        """Choose from the account's quota groups and skip groups paused by the runtime.

        Attempts still running on this account (`hints["in_flight"]`) count against the reading of their group. When
        only they stand in the way, raise QUOTA_BUSY and add their ids to `hints["quota_busy_on"]`."""
        command = quota_command_of(profile)
        load = _group_load(command, hints)
        if command:
            if fresh:
                snapshot, quota_stale = self._quota.read_for_send(command)
            else:
                snapshot, quota_stale = self._quota.read(command, fresh=False), False
        else:
            snapshot, quota_stale = None, False
        if command and snapshot is None:
            if routing_events is not None:
                routing_events.append(("model_route_account", "quota_unreadable", {"provider": profile.agent_cli}, None))
            raise TransportError("the account's quota could not be read", code="quota_unreadable")
        catalog = self._quota.catalog(command) if command else ModelCatalog({})
        config = RouterConfig(profile.model_tiers, profile.role_tiers, profile.reserve_weekly, profile.reserve_five_hour)
        only = (hints or {}).get("model")
        blocked = {key for key in active if key != "*"}
        paused_groups = set()
        if snapshot is not None:
            paused_groups = {
                group.name for model in blocked if active[model].get("cause") == "quota"
                if (group := snapshot.group_of(catalog, model)) is not None
            }
            for ranks in config.tiers.values():
                for rank in ranks:
                    for model in rank:
                        group = snapshot.group_of(catalog, model)
                        if group is not None and group.name in paused_groups:
                            blocked.add(model)
        rejected = {} if routing_events is not None else None
        outcome = "routing_error"
        try:
            if only:
                config = keep_only(config, only, catalog)
            choice = choose_model(config, role=role, tier=None if tier == "auto" else tier, snapshot=snapshot,
                                  catalog=catalog, blocked=blocked, now=self._clock(), allow_unknown=command is None,
                                  rejected=rejected, load=load)
            if quota_stale:
                choice = replace(choice, quota_stale=True)
            outcome = "eligible"
            return choice
        except QuotaBusy as error:
            outcome = error.code
            if hints is not None:
                hints.setdefault("quota_busy_on", []).extend(_in_flight_ids(command, hints))
            raise TransportError(str(error), code=QUOTA_BUSY) from error
        except NoModelAvailable as error:
            outcome = error.code
            message = f"{error} (this send may use only {only!r})" if only else str(error)
            raise TransportError(message, code="no_model_available") from error
        finally:
            if routing_events is not None:
                detail = {"provider": profile.agent_cli, "quota_read": snapshot is not None,
                          "paused_quota_groups": len(paused_groups)}
                if hints is not None and "in_flight" in hints:
                    detail["in_flight"] = len(_in_flight_ids(command, hints))
                if quota_stale:
                    detail["quota_stale"] = True
                detail.update({reason: len(models) for reason, models in rejected.items()})
                routing_events.append(("model_route_account", outcome, detail, None))

    @staticmethod
    def _choice_record(profile: AgentProfile, choice, pooled: bool = False, only: str | None = None) -> dict:
        reason = f"account {profile.name}, {choice.reason}" if pooled else choice.reason
        if choice.quota_stale:
            reason = f"{reason} (using earlier reading)"
        record = {"profile": profile.name, "model": choice.model, "tier": choice.tier, "group": choice.group,
                  "reason": reason, "downgraded": choice.downgraded}
        if only:
            record["only"] = only  # the model or family the user locked this send to
        if choice.quota_stale:
            record["quota_stale"] = True
        elif choice.weekly is not None:
            record["quota_before"] = {"weekly": choice.weekly, "five_hour": choice.five_hour}
        return record

    def quota_reading(self, choice: dict) -> dict | None:
        """What the account has left in the chosen model's group now, asked of the account itself (not memory).

        Read once after an attempt ends, so the report can show what the work cost. Raises TransportError when the
        account cannot be read."""
        try:
            profile = self._registry.get(str(choice.get("profile") or ""))
        except BoardError:
            return None
        command = quota_command_of(profile)
        if not command:
            return None
        snapshot = self._quota.read(command, fresh=True)
        group = snapshot.group_of(self._quota.catalog(command), str(choice.get("model") or "")) if snapshot else None
        if group is None:
            raise TransportError("the account's quota could not be read", code="quota_unreadable")
        now = self._clock()
        return {"group": group.name, "weekly": window_left(group.weekly, now), "five_hour": window_left(group.five_hour, now)}

    def _choose_model(self, profile: AgentProfile, active: dict, hints: dict | None, *, fresh: bool = False) -> str | None:
        """Route tiered profiles by quota, using Auto when the caller did not choose a tier."""
        if not profile.model_tiers:
            return pick_listed_model(profile, active)
        options = hints or {}
        choice = self._route(profile, active, options.get("role"), options.get("tier") or "auto", fresh=fresh,
                             routing_events=options.get("routing_events"), hints=hints)
        if hints is not None:
            hints["choice"] = self._choice_record(profile, choice, only=options.get("model"))
        return choice.model

    def _resolve_pool(
        self,
        pool_ref: str,
        hints: dict | None,
        *,
        fresh: bool = False,
        eligible: Callable[[AgentProfile], bool] | None = None,
    ):
        """The account of a pool that suits the task best, with the model chosen on it.

        Prefer a fresh reading over an old one, then a verified reading, then an account that can serve the wanted
        tier, then the group with more room.
        Ties go to the first account by name. Accounts are read at the same time: one read takes seconds."""
        pool = pool_ref[len("pool:"):]
        role, tier = (hints or {}).get("role"), (hints or {}).get("tier") or "auto"
        routing_events = (hints or {}).get("routing_events")
        candidates = []  # (profile, its future choice, its own events), or (None, None, events) for one that is skipped

        def route(profile, active, events):
            try:
                return self._route(profile, active, role, tier, fresh=fresh, routing_events=events, hints=hints), None
            except TransportError as error:
                return None, error.code

        members = self._registry.pool_members(pool)
        with ThreadPoolExecutor(max_workers=POOL_READERS, thread_name_prefix="pool-quota") as readers:
            for member in members:
                events = None if routing_events is None else []
                try:
                    profile, active = self._registry.gate(member.name)
                    if not profile.model_tiers or (eligible is not None and not eligible(profile)):
                        continue
                except TransportError as error:
                    if events is not None:
                        events.append(("model_route_account", error.code, {"provider": member.agent_cli}, None))
                    candidates.append((None, None, events))
                    continue
                candidates.append((profile, readers.submit(route, profile, active, events), events))
        ranked = []
        error_codes = []
        for index, (profile, pending, events) in enumerate(candidates):
            if events:
                routing_events.extend(events)
            choice, error_code = pending.result() if pending is not None else (None, None)
            if choice is None:
                if error_code is not None:
                    error_codes.append(error_code)
                continue
            room = choice.headroom if choice.headroom is not None else -1.0
            ranked.append((not choice.quota_stale, choice.headroom is not None, not choice.downgraded, room, -index,
                           profile, choice))
        if not ranked:
            if error_codes and all(code == "quota_unreadable" for code in error_codes):
                raise TransportError(f"quota could not be read for any account in pool {pool!r}",
                                     code="quota_unreadable")
            if QUOTA_BUSY in error_codes:
                raise TransportError(f"every account in pool {pool!r} with room is waiting on attempts still running",
                                     code=QUOTA_BUSY)
            only = (hints or {}).get("model")
            limit = f" (this send may use only {only!r})" if only else ""
            raise TransportError(f"no account in pool {pool!r} has a model available for this task{limit}",
                                 code="no_model_available")
        best = max(ranked, key=lambda r: r[:5])
        return best[5], best[6]

    def preview(self, name: str, role: str | None, tier: str | None, model: str | None = None) -> dict:
        """What a send to `name` (a profile or a pool) would run on right now, and the quota it saw. Reads quota;
        starts nothing."""
        hints = {"role": role, "tier": tier or "auto", "model": model}
        if is_pool_ref(name):
            profile, choice = self._resolve_pool(name, hints)
            hints["choice"] = self._choice_record(profile, choice, pooled=True, only=model)
            members = [m for m in self._registry.pool_members(name[len("pool:"):]) if m.model_tiers]
        else:
            profile, active = self._registry.gate(name)
            if not profile.model_tiers:
                raise TransportError(f"agent {name!r} lists no models by tier", code="invalid_request")
            self._choose_model(profile, active, hints)
            members = [profile]
        now = self._clock()
        groups = []
        for member in members:
            command = quota_command_of(member)
            snapshot = self._quota.read(command) if command else None
            for g in [] if snapshot is None else snapshot.groups:
                groups.append({"account": member.name, "name": g.name,
                               "weekly": round(window_left(g.weekly, now) * 100),
                               "five_hour": round(window_left(g.five_hour, now) * 100)})
        return {"choice": hints["choice"], "quota": groups}

    def _apply_stop_cause(self, session_ref: str, ref: dict, found: dict) -> None:
        name = ref.get("profile") or split_ref(session_ref)[0]  # a pool send ran on one account of the pool
        try:
            if found["cause"] == "quota":
                model = ref.get("model") or self._registry.get(name).model
                self._registry.block(name, "quota", model=model, until=reset_time(found.get("reset_seconds")))
            elif found["cause"] == "model":
                self._registry.block(name, "model", model=ref.get("model") or self._registry.get(name).model)
            else:
                self._registry.block(name, found["cause"])
        except BoardError:
            pass  # the profile was removed meanwhile: the stall still carries its cause


class OrcaWorkerTransport(ProfileRoutingMixin):
    def __init__(
        self,
        cli: OrcaCli,
        registry: AgentRegistry,
        namespace: str = "",
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        quota: QuotaReader | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        """`namespace` identifies this board to the host. Request ids repeat across boards (each starts at
        req-AT-1) while the host's records are shared, so every key sent to the host carries it."""
        if any(c in namespace for c in "#]"):
            raise ValueError("namespace must not contain '#' or ']'")
        self._namespace = namespace
        self._sleep = sleep
        self._monotonic = monotonic
        self._cli = cli
        self._orchestration = OrcaOrchestration(cli, run_index=JsonMap(registry.path.parent / "runs.json", limit=RUN_INDEX_LIMIT))
        self._registry = registry
        self._quota = quota or QuotaReader()
        self._clock = clock or (lambda: datetime.now(timezone.utc))  # "now" for quota windows; tests fix it
        self._lanes = LaneStore(registry.path.parent / "lanes.json")

    def _key(self, request_id: str) -> str:
        return f"{self._namespace}.{request_id}" if self._namespace else request_id

    # ---- describe ------------------------------------------------------------------------

    def describe(self, session_ref: str) -> TargetInfo:
        name, worktree = split_ref(session_ref)
        if is_pool_ref(name):
            return self._describe_pool(session_ref, name, worktree)
        try:
            profile = self._registry.require_usable(name)
        except TransportError as error:
            return TargetInfo(session_ref, TargetKind.UNKNOWN, live=False, attributes={"unavailable_code": error.code})
        kind = KIND_BY_AGENT_CLI.get(profile.agent_cli, TargetKind.UNKNOWN)
        attributes = {"agent": profile.name, "agent_cli": profile.agent_cli, "worktree": worktree,
                      "launch": profile.launch}
        if profile.launch == "terminal":
            handle = self._find_terminal(profile, worktree)
            if handle is not None:
                attributes["terminal"] = handle
            elif not profile.launch_command:
                return TargetInfo(session_ref, kind, live=False, attributes=attributes)
            # With a launch_command a missing terminal is created on send, so the target counts as available.
        return TargetInfo(session_ref, kind, live=True, attributes=attributes)

    def _describe_pool(self, session_ref: str, pool_ref: str, worktree: str) -> TargetInfo:
        """A pool is available while any of its accounts can be used. The account is chosen at send time."""
        usable = []
        for member in self._registry.pool_members(pool_ref[len("pool:"):]):
            try:
                profile, _ = self._registry.gate(member.name)
            except TransportError:
                continue
            if profile.model_tiers:
                usable.append(profile)
        if not usable:
            code = "agent_unavailable" if self._registry.pool_members(pool_ref[len("pool:"):]) else "unknown_agent"
            return TargetInfo(session_ref, TargetKind.UNKNOWN, live=False, attributes={"unavailable_code": code})
        kind = KIND_BY_AGENT_CLI.get(usable[0].agent_cli, TargetKind.UNKNOWN)
        return TargetInfo(session_ref, kind, live=True, attributes={
            "agent": pool_ref, "agent_cli": usable[0].agent_cli, "worktree": worktree, "launch": "pool"})

    def _find_terminal(self, profile: AgentProfile, worktree: str, lane_key: str | None = None) -> str | None:
        """The one live terminal with the profile's title, running its agent, in the wanted worktree, else None.

        For a lane (one terminal per model) the title cannot be trusted, so the handle the board remembered is looked
        up and checked instead."""
        rows = self._cli.call("terminal", "list").get("terminals") or []
        if lane_key is not None:
            handle = self._lanes.get(lane_key)
            row = next((r for r in rows if handle and r.get("handle") == handle), None)
            usable = (row is not None and row.get("agentIdentity") == _orca_id(profile.agent_cli)
                      and row.get("connected") and row.get("writable")
                      and (not worktree.startswith("path:") or row.get("worktreePath") == worktree[len("path:"):]))
            if not usable:
                if handle:
                    self._lanes.forget(lane_key)
                return None
            return str(handle)
        matches = [
            row for row in rows
            if row.get("title") == profile.terminal_title
            and row.get("agentIdentity") == _orca_id(profile.agent_cli)
            and row.get("connected") and row.get("writable")
            # Only a `path:` selector can be compared here; other selectors trust the title.
            and (not worktree.startswith("path:") or row.get("worktreePath") == worktree[len("path:"):])
        ]
        # Two terminals with the same title is ambiguous: refuse instead of picking one.
        return str(matches[0]["handle"]) if len(matches) == 1 else None

    def _settled(self, handle: str, timeout_s: float) -> bool:
        """True once SETTLE_READS consecutive reads show no new output, within the timeout."""
        return self._settled_until(handle, self._monotonic() + timeout_s)

    def _settled_until(self, handle: str, deadline: float) -> bool:
        last, still = None, 0
        while True:
            cursor = self._cli.call("terminal", "read", "--terminal", handle).get("terminal", {}).get("latestCursor")
            still = still + 1 if cursor is not None and cursor == last else 0
            if still >= SETTLE_READS - 1:
                return True
            last = cursor
            if self._monotonic() >= deadline:
                return False
            self._sleep(SETTLE_INTERVAL_S)

    def _wait_for_agent_identity(self, handle: str, expected_agent: str, deadline: float) -> bool:
        """Wait until `terminal list` reports `agentIdentity == expected_agent` for `handle`, up to `deadline`."""
        while True:
            rows = self._cli.call("terminal", "list").get("terminals") or []
            row = next((r for r in rows if r.get("handle") == handle), None)
            if row is not None and row.get("agentIdentity") == expected_agent:
                return True
            if self._monotonic() >= deadline:
                return False
            self._sleep(SETTLE_INTERVAL_S)

    def _dismiss_banner(self, handle: str, timeout_s: float) -> bool:
        """If the terminal tail shows 'esc to dismiss', send Escape once (verbatim, no Enter) and settle again."""
        result = self._cli.call("terminal", "read", "--terminal", handle, "--limit", str(BANNER_TAIL_LINES))
        rows = (result.get("terminal") or {}).get("tail") or []
        if BANNER_DISMISS_TEXT not in format_tail(rows, max_lines=BANNER_TAIL_LINES).lower():
            return True
        self._cli.call("terminal", "send", "--terminal", handle, "--text", "\x1b")
        return self._settled(handle, timeout_s)

    def _create_terminal(self, profile: AgentProfile, worktree: str) -> str:
        result = self._cli.call(
            "terminal", "create", "--worktree", worktree, "--title", profile.terminal_title or profile.name,
            "--command", profile.launch_command or "",
        )
        handle = (result.get("terminal") or {}).get("handle")
        if not handle:
            raise TransportError("orca did not return a terminal handle", code="bad_output")
        return str(handle)

    # ---- send ----------------------------------------------------------------------------

    # The dispatcher passes `hints` (role, tier and model lock) only to a transport that says it takes them.
    accepts_hints = True

    def send(self, session_ref: str, text: str, request_id: str, hints: dict | None = None) -> Receipt:
        """Start the worker. `hints` carries the step's role and the user's tier; the model chosen from them, and why,
        is written back into `hints["choice"]` for the caller to record."""
        name, worktree = split_ref(session_ref)
        pooled = is_pool_ref(name)
        routing_events = hints.get("routing_events") if hints is not None else None
        routing_started = time.monotonic()
        if not pooled:
            try:
                profile, active = self._registry.gate(name)
            except TransportError as error:
                if routing_events is not None:
                    routing_events.append(("model_route", error.code, {"pooled": False}, None))
                raise
            if profile.agent_cli not in KIND_BY_AGENT_CLI:
                raise TransportError("target is not a recognized agent", code="unsupported_target")

        # A request already on the host is only reported back: no new account or model choice, no terminal to prepare.
        existing = self._orchestration.find_worker(self._key(request_id), text)  # request_mismatch propagates
        if existing is not None:
            ran = self._profile_of(existing, None if pooled else profile)
            if routing_events is not None:
                routing_events.append(("model_route", "reused", {"pooled": pooled}, None))
            return self._receipt(request_id, existing, state=self._state(existing.dispatch_id),
                                 reused_terminal=ran is not None and ran.launch == "terminal")

        timings = hints.get("timings_ms") if hints is not None else None
        profile, model = self._route_for_send(name, pooled, None if pooled else profile, None if pooled else active, hints)
        require_still_wanted(hints)  # routing may have read quota for a long time: no terminal for an unwanted send
        terminal = None
        if profile.launch == "terminal":
            lane, lane_key = self._lane(profile, model, worktree)
            terminal = self._ready_terminal(lane, worktree, lane_key)
            require_still_wanted(hints)  # a terminal may take a minute to settle

        run_id = self._orchestration.create_run(run_objective(self._key(request_id)))
        worker_started = time.monotonic()
        try:
            started = self._orchestration.start_worker(
                WorkerRequest(
                    run_id=run_id, spec=text, agent=_orca_id(profile.agent_cli),
                    request_key=self._key(request_id), model=None if terminal else model,
                    effort=None if terminal or model != profile.model else profile.effort,
                    terminal=terminal, worktree=worktree,
                    task_title=f"board task via {profile.name}" + (f" · model={model}" if model else ""),
                    # The host would close a finished worker after about two minutes. The board decides when
                    # (lifecycle policy: only after the result is stored), so it always asks to keep it open.
                    keep_open=True,
                )
            )
        finally:
            if timings is not None:
                timings["worker_start_call"] = int((time.monotonic() - worker_started) * 1000)
        if started.state not in STARTED_STATES:
            # The input may or may not have reached the agent (for example the turn start was not observed).
            ref = {"run_id": started.run_id, "task_id": started.task_id, "dispatch_id": started.dispatch_id}
            if profile.name:
                ref["profile"] = profile.name
            if model:
                ref["model"] = model
            if profile.launch == "terminal":
                ref["reused_terminal"] = True
            tail = format_tail(self._read_worker_tail(started.dispatch_id, limit=30))
            raise AmbiguousSend(
                f"worker-start ended in state {started.state!r}; reconcile before retrying",
                request_id=request_id,
                ref=ref,
                detail=tail,
            )
        found = FoundWorker(started.run_id, started.task_id, started.dispatch_id, started.terminal, model=model,
                            profile=profile.name)
        return self._receipt(request_id, found, state=started.state, reused_terminal=profile.launch == "terminal")

    def _profile_of(self, found: FoundWorker, given: AgentProfile | None) -> AgentProfile | None:
        """The profile that ran a worker: the one the send named, else the one the host record names."""
        if given is not None:
            return given
        try:
            return self._registry.get(found.profile) if found.profile else None
        except BoardError:
            return None

    def close_idle_lanes(self, max_idle_seconds: float = 7200.0, now_ms: float | None = None) -> list[str]:
        """Close the lane terminals (one per model of a terminal profile) that have printed nothing for a long time.

        The terminal's own "last output" time is the signal, so a lane an agent is still working in is never closed,
        and one whose terminal is already gone is simply forgotten. Returns the handles it closed."""
        lanes = self._lanes.items()
        if not lanes:
            return []
        rows = {r.get("handle"): r for r in self._cli.call("terminal", "list").get("terminals") or []}
        now = now_ms if now_ms is not None else time.time() * 1000
        closed: list[str] = []
        for key, handle in lanes.items():
            row = rows.get(handle)
            if row is None:
                self._lanes.forget(key)
                continue
            last = row.get("lastOutputAt")
            if not isinstance(last, (int, float)) or now - last <= max_idle_seconds * 1000:
                continue  # busy, or it does not say: leave it
            try:
                self._cli.call("terminal", "close", "--terminal", handle)
            except TransportError:
                continue  # try again on a later pass
            self._lanes.forget(key)
            closed.append(handle)
        return closed

    @staticmethod
    def _lane(profile: AgentProfile, model: str | None, worktree: str) -> tuple[AgentProfile, str | None]:
        """A terminal profile that chooses models runs each model in its own terminal, started with that model.
        Returns the profile to start it with and the key under which the board remembers that terminal."""
        if profile.launch != "terminal" or not model or not profile.model_tiers:
            return profile, None
        command = f"{profile.launch_command} --model {model}"
        if worktree.startswith("path:"):
            # The agent asks whether to trust a folder it has not seen, and every attempt has a new working copy.
            # Trust just this one folder, for this session only (--settings is never saved), so nobody has to answer.
            settings = json.dumps({"trustedWorkspaces": [worktree[len("path:"):]]}, separators=(",", ":"))
            command += f" --settings {shlex.quote(settings)}"
        return replace(profile, launch_command=command), f"{profile.name}|{model}|{worktree}"

    def _ready_terminal(self, profile: AgentProfile, worktree: str, lane_key: str | None = None) -> str:
        """The terminal to type into: an existing idle one, or a new one that has settled. Never a busy one."""
        handle = self._find_terminal(profile, worktree, lane_key)
        if handle is not None:
            if not self._settled(handle, EXISTING_TERMINAL_TIMEOUT_S):
                raise TransportError("the agent terminal is still printing; try again when it is idle", code="target_busy")
            if not self._dismiss_banner(handle, EXISTING_TERMINAL_TIMEOUT_S):
                raise TransportError("the agent terminal is still printing; try again when it is idle", code="target_busy")
            return handle
        if not profile.launch_command:
            raise TransportError("the prepared terminal is not available", code="not_writable")
        handle = self._create_terminal(profile, worktree)
        if lane_key is not None:
            self._lanes.put(lane_key, handle)
        deadline = self._monotonic() + NEW_TERMINAL_TIMEOUT_S
        if not self._wait_for_agent_identity(handle, _orca_id(profile.agent_cli), deadline):
            raise TransportError("the new agent terminal did not settle in time", code="target_not_ready")
        if not self._settled_until(handle, deadline):
            # Nothing was typed. The terminal stays; the next attempt finds it and waits again.
            raise TransportError("the new agent terminal did not settle in time", code="target_not_ready")
        if not self._dismiss_banner(handle, EXISTING_TERMINAL_TIMEOUT_S):
            raise TransportError("the new agent terminal did not settle in time", code="target_not_ready")
        return handle

    def _state(self, dispatch_id: str) -> str:
        return self._orchestration.worker_status(dispatch_id).state

    @staticmethod
    def _receipt(request_id: str, worker: FoundWorker, state: str | None, reused_terminal: bool = False) -> Receipt:
        ref = {"run_id": worker.run_id, "task_id": worker.task_id, "dispatch_id": worker.dispatch_id}
        if worker.profile:
            ref["profile"] = worker.profile  # which account ran it: a pool picks one at send time
        if worker.model:
            ref["model"] = worker.model  # lets a later stop pause the model that actually ran, not the profile's first
        if reused_terminal:
            ref["reused_terminal"] = True  # a shared terminal outlives the attempt: the board never closes it
        # worker-start proves the host accepted the task. Only a worker that already moved on proves a turn began.
        started = Tri.YES if state in ("running", "succeeded") else Tri.UNKNOWN
        return Receipt(
            request_id=request_id, accepted=Tri.YES, submitted=Tri.UNKNOWN, started=started,
            detail="worker accepted by the host",
            ref=ref,
        )

    # ---- reconcile -----------------------------------------------------------------------

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        """Read-only. DELIVERED only when the host shows a worker that really started; otherwise UNKNOWN."""
        found = self._find_any(request_id)
        if found is None:
            return ReconcileResult(Presence.UNKNOWN)
        state = self._state(found.dispatch_id)
        if state not in STARTED_STATES:
            return ReconcileResult(Presence.UNKNOWN)
        ran = self._profile_of(found, None)
        reused = ran.launch == "terminal" if ran is not None else self._reuses_terminal(session_ref)
        return ReconcileResult(Presence.DELIVERED, receipt=self._receipt(request_id, found, state, reused_terminal=reused))

    def _reuses_terminal(self, session_ref: str) -> bool:
        try:
            return self._registry.get(split_ref(session_ref)[0]).launch == "terminal"
        except BoardError:
            return False

    def _find_any(self, request_id: str) -> FoundWorker | None:
        # reconcile has no spec text, so look the task up by key alone (the digest check is send's job).
        return self._orchestration.find_worker(self._key(request_id), None)

    # ---- session lifetime ----------------------------------------------------------------

    def settled(self, ref: dict) -> bool:
        """True when the host shows the worker finished (succeeded or failed). False when unknown."""
        dispatch_id = ref.get("dispatch_id")
        return bool(dispatch_id) and self._orchestration.worker_status(dispatch_id).state in ("succeeded", "failed")

    def observe(self, ref: dict) -> dict:
        """What the host shows for an unsettled worker: state, stage, and whether nothing is running.

        `idle` is True when the agent is idle or its process is gone (exited, or the host can no longer verify it and
        sees no work). A worker the host calls `running` is never
        idle, however quiet its output."""
        dispatch_id = ref.get("dispatch_id")
        if not dispatch_id:
            return {"idle": False, "state": None, "stage": None}
        status = self._orchestration.worker_status(dispatch_id)
        gone = status.liveness == "exited" or (status.liveness == "unverifiable" and status.activity != "working")
        idle = status.state != "running" and (status.activity in ("idle", "done") or gone)
        return {"idle": idle, "state": status.state, "stage": status.stage,
                "liveness": status.liveness, "terminal_state": status.terminal_state,
                "activity": status.activity, "gone": gone}

    def cleanup_observation(self, request_id: str, ref: dict) -> dict | None:
        """Inspect the worker owned by this board using read-only host commands."""
        run_id, task_id, dispatch_id = (ref.get(key) for key in ("run_id", "task_id", "dispatch_id"))
        if not all((run_id, task_id, dispatch_id)):
            raise TransportError("incomplete worker reference", code="bad_output")
        if not self._orchestration.owns_run(self._key(request_id), run_id):
            return None
        details = self._orchestration.worker_details(dispatch_id)
        dispatch = details.get("dispatch") or {}
        if (dispatch.get("id"), dispatch.get("taskId"), dispatch.get("runId")) != (dispatch_id, task_id, run_id):
            raise TransportError("worker dispatch does not match the recorded reference", code="bad_output")
        worker = details.get("worker") or {}
        resource = details.get("terminalResource") or {}
        projection = details.get("projection") or {}
        projected_resource = projection.get("resource") or {}
        handle = worker.get("agentTerminalHandle") or resource.get("terminalHandle")
        ownership = projected_resource.get("state") or resource.get("ownershipState")
        terminal_state = projected_resource.get("terminalState") or resource.get("releaseState")
        liveness = (projection.get("liveness") or {}).get("verdict")
        activity = (projection.get("stage") or {}).get("activity")
        gone = terminal_state == "released" or ownership == "released"
        is_local = not details.get("server") and (projection.get("host") or {}).get("kind") == "local"
        # After a host restart the verdict stays "unverifiable" for good, so a full terminal list settles it.
        if not gone and handle and liveness in ("exited", "unverifiable") and is_local:
            gone = handle not in self._listed_terminals()
        handed_off = (ownership in ("transferred", "user_owned", "external")
                      or handle in self._lanes.items().values())
        observation = details.get("observation") or {}
        # An agent that reported its result can sit at its own prompt for good (agy stops at "/artifact to review"),
        # so callers weigh a wait against `settled`. An open question is one in the inbox.
        waiting = bool(observation.get("agentWait"))
        # The host closes the dispatch of a failed worker as "failed".
        settled = (worker.get("state"), dispatch.get("status")) in (
            ("succeeded", "completed"), ("failed", "completed"), ("failed", "failed"))
        question = any(msg["type"] == "question" for msg in self.pending_messages(ref))
        return {"handle": handle, "gone": gone, "handed_off": handed_off, "open_question": question,
                "agent_waiting": waiting, "settled": settled,
                "keep_open": resource.get("retainedReason") == "user_kept",
                "state": worker.get("state"), "terminal_state": terminal_state,
                "liveness": liveness, "activity": activity, "owned": ownership == "owned"}

    def _listed_terminals(self) -> set[str]:
        """Every terminal the host knows. A partial list is an error: absence from it would prove nothing."""
        listed = self._cli.call("terminal", "list")
        rows = listed.get("terminals")
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("handle") for row in rows):
            raise TransportError("invalid host terminal list", code="bad_output")
        if listed.get("truncated") or (listed.get("hostScope") or {}).get("omittedHostIds"):
            raise TransportError("the host terminal list is incomplete", code="bad_output")
        return {row["handle"] for row in rows}

    def _read_worker_tail(self, dispatch_id: str, limit: int = 30) -> list:
        try:
            return self._orchestration.worker_tail(dispatch_id, limit=limit)
        except TransportError:
            return []

    def diagnose_stop(self, session_ref: str, ref: dict) -> dict | None:
        """Read the end of a stopped worker's terminal and say why it stopped, or None when nothing is recognised.

        A spent quota pauses the model that ran (until the time the agent announced, if it did); the next send then uses
        the next model the profile lists. A lost sign-in pauses the whole profile. Both stay until their time passes or
        the user runs `agent unblock` (or replaces the profile)."""
        found = self.read_stop_cause(ref)
        if found is not None:
            self.record_stop_cause(session_ref, ref, found)
        return found

    def read_stop_cause(self, ref: dict) -> dict | None:
        dispatch_id = ref.get("dispatch_id")
        return classify_stop(self._orchestration.worker_tail(dispatch_id)) if dispatch_id else None

    def record_stop_cause(self, session_ref: str, ref: dict, found: dict) -> None:
        self._apply_stop_cause(session_ref, ref, found)

    def idle(self, ref: dict) -> bool:
        return self.observe(ref)["idle"]

    def stop(self, ref: dict) -> None:
        """Stop an unsettled worker and close its terminal. Only for a worker whose result the board already holds."""
        dispatch_id = ref.get("dispatch_id")
        if not dispatch_id:
            raise TransportError("no dispatch reference to stop", code="invalid_request")
        self._orchestration.stop(dispatch_id)

    def release(self, ref: dict) -> dict:
        """Release the finished worker's terminal now. The host treats a repeat as a no-op."""
        dispatch_id = ref.get("dispatch_id")
        if not dispatch_id:
            raise TransportError("no dispatch reference to release", code="invalid_request")
        return self._orchestration.release(dispatch_id)

    # ---- mailbox -------------------------------------------------------------------------

    def pending_messages(self, ref: dict) -> list[dict]:
        """Unanswered questions and escalations addressed to the coordinator for this run/dispatch. Read-only."""
        run_id = ref.get("run_id")
        if not run_id:
            return []
        events = self._orchestration.inbox(str(run_id))
        dispatch_id = ref.get("dispatch_id")
        pending: list[dict] = []
        for event in events:
            if event.is_malformed or event.type not in ATTENTION_TYPES:
                continue
            if event.to and not event.to.startswith("run:"):
                continue
            if dispatch_id and event.dispatch_id and event.dispatch_id != dispatch_id:
                continue
            if event.type == "question" and event.handled:
                continue
            if event.thread_id and any(
                other.thread_id == event.thread_id
                and other.sequence > event.sequence
                and not other.is_malformed
                and other.type not in ATTENTION_TYPES
                for other in events
            ):
                continue
            pending.append({
                "message_id": event.message_id,
                "type": event.type,
                "subject": event.subject[:200],
                "body": event.body[:2000],
                "thread_id": event.thread_id,
                "created_at": event.created_at,
                "_sequence": event.sequence,
            })
        pending.sort(key=lambda item: item["_sequence"])
        for item in pending:
            item.pop("_sequence", None)
        return pending

    def reply_message(
        self,
        ref: dict,
        message_id: str,
        body: str,
        *,
        message_type: str = "question",
        subject: str = "",
        thread_id: str | None = None,
    ) -> dict:
        """Answer a worker question (`orchestration reply`) or escalation (`orchestration send --to dispatch:<id>`)."""
        run_id = ref.get("run_id")
        if message_type == "escalation":
            dispatch_id = ref.get("dispatch_id")
            if not dispatch_id:
                raise TransportError("no dispatch reference to reply to escalation", code="invalid_request")
            clean_subject = subject.strip()
            if not clean_subject:
                reply_subject = "Coordinator reply"
            elif clean_subject.lower().startswith("re:"):
                reply_subject = clean_subject[:200]
            else:
                reply_subject = f"Re: {clean_subject}"[:200]
            return self._orchestration.send_message(
                f"dispatch:{dispatch_id}",
                reply_subject,
                body,
                run_id=str(run_id) if run_id else None,
                thread_id=thread_id,
            )
        return self._orchestration.reply(message_id, body, run_id=str(run_id) if run_id else None)

    def send_peer_message(self, ref: dict, subject: str, body: str) -> None:
        """Write to a worker that is still open. See transport.py for what each error means."""
        dispatch_id = ref.get("dispatch_id")
        if not dispatch_id:
            raise TransportError("no dispatch reference to message", code="invalid_request")
        # For an ended worker the host would open a follow-up task instead of refusing, so look first.
        try:
            state = self._orchestration.worker_status(dispatch_id).state
        except TransportError as error:
            raise TransportError("the worker's state could not be read", code="host_unavailable") from error
        if state in FAILED_STATES | {"succeeded"}:
            raise TransportError("the worker already ended", code=PEER_WORKER_ENDED)
        run_id = ref.get("run_id")
        try:
            self._orchestration.send_message(
                f"dispatch:{dispatch_id}", subject, body, run_id=str(run_id) if run_id else None
            )
        except TransportError as error:
            if error.code in ("timeout", "bad_output"):
                raise AmbiguousSend("the reply to a peer message was lost", request_id=dispatch_id) from error
            raise

    # ---- completion ----------------------------------------------------------------------

    @staticmethod
    def _failed_reason(state: str, stage: str | None, has_tail: bool) -> str:
        if state == "failed":
            return (
                "worker failed on host without reporting"
                if has_tail
                else "worker failed on host with no terminal output"
            )
        base = f"worker {state} on host"
        return f"{base} (stage: {stage})" if stage else base

    def completion(self, session_ref: str, request_id: str, ref: dict) -> tuple[str, dict] | None:
        """Report running, succeeded or failed from durable dispatch state, or None while nothing is settled."""
        dispatch_id = ref.get("dispatch_id")
        if not dispatch_id:
            found = self._find_any(request_id)
            if found is None:
                return None
            ref = {"run_id": found.run_id, "task_id": found.task_id, "dispatch_id": found.dispatch_id}
            if found.profile:
                ref["profile"] = found.profile
            if found.model:
                ref["model"] = found.model
            dispatch_id = found.dispatch_id
        status = self._orchestration.worker_status(dispatch_id)
        evidence = {
            "via": "orca_worker_status",
            "ref": ref,
            "host_state": status.state,
            "stage": status.stage,
            "activity": status.activity,
            "liveness": status.liveness,
        }
        if status.state == "succeeded":
            return "succeeded", evidence
        if status.state in FAILED_STATES:
            rows = self._read_worker_tail(dispatch_id, limit=30)
            tail = format_tail(rows)
            if tail:
                evidence["terminal_tail"] = tail
            cause = classify_stop(rows)
            if cause is not None and cause.get("cause") in STOP_CAUSES:
                evidence["cause"] = cause["cause"]
                evidence["reason"] = cause["excerpt"]
                self._apply_stop_cause(session_ref, ref, cause)
            else:
                evidence["reason"] = self._failed_reason(status.state, status.stage, bool(tail))
            return "failed", evidence
        if status.state == "running" or (
            status.state == "ready"
            and status.stage == "input_accepted"
            and status.activity == "working"
            and status.liveness == "live"
        ):
            return "running", evidence
        return None
