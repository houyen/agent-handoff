"""Pick the model for one send: the task's tier, among models whose quota group still has room.

Pure: it gets the reading, the catalog and the models already paused, and returns a choice with its reason. A tier is
a list of ranks; models inside one rank are treated as equals, so the one in the group with the most room wins and the
scarcer group is spared. Tiers follow the Claude scale (strong ~ Opus, balanced ~ Sonnet, fast ~ Haiku); which model
sits in which tier is data in the agent profile, not code.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field, replace
from datetime import datetime

from .agent_quota import ModelCatalog, QuotaSnapshot, window_left
from .errors import BoardError

TIER_ORDER = ("strong", "balanced", "fast")
DEFAULT_TIER = "balanced"


# What one attempt is expected to spend of its group's windows when the board has too few finished attempts to tell.
DEFAULT_SPEND = {"weekly": 0.03, "five_hour": 0.10}
SPEND_SAMPLES = 50  # the newest finished attempts of a group that the estimate reads
SPEND_MIN_SAMPLES = 5  # fewer than this and the default stands
SPEND_OUTLIER = 0.9  # a larger drop is a misread window (AT-331), not one attempt's work


class NoModelAvailable(BoardError):
    code = "no_model_available"


class QuotaBusy(NoModelAvailable):
    """Every model short of room is short only because of attempts still running on its group: wait, do not fail."""

    code = "quota_busy"


@dataclass(frozen=True)
class GroupLoad:
    """Attempts still running on one quota group of this account, and what each is expected to spend."""

    count: int
    weekly: float
    five_hour: float


def estimate_spend(samples) -> dict[str, dict[str, float]]:
    """{group: {"weekly": f, "five_hour": f}}: the median drop per attempt over the group's newest finished attempts.

    `samples` is oldest first: (group, reading before, reading after). Only the newest SPEND_SAMPLES of a group are
    read. A negative drop (the window reset in between) and a drop above SPEND_OUTLIER are ignored. A window with
    fewer than SPEND_MIN_SAMPLES usable drops keeps its default."""
    by_group: dict[str, list[tuple[dict, dict]]] = {}
    for group, before, after in samples:
        if group and isinstance(before, dict) and isinstance(after, dict):
            by_group.setdefault(group, []).append((before, after))
    estimates = {}
    for group, pairs in by_group.items():
        estimate = dict(DEFAULT_SPEND)
        for window in DEFAULT_SPEND:
            drops = [before[window] - after[window] for before, after in pairs[-SPEND_SAMPLES:]
                     if _number(before.get(window)) and _number(after.get(window))]
            drops = [drop for drop in drops if 0 <= drop <= SPEND_OUTLIER]
            if len(drops) >= SPEND_MIN_SAMPLES:
                estimate[window] = statistics.median(drops)
        estimates[group] = estimate
    return estimates


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class RouterConfig:
    tiers: dict  # {tier: [[model id, ...], ...]} each inner list is one rank of equals
    role_tiers: dict = field(default_factory=dict)  # {role: tier}
    reserve_weekly: float = 0.10  # a group with less than this fraction left in either window is not used
    reserve_five_hour: float = 0.25  # P10 calibration 22/12: covers a p90 attempt (about 23 points)


@dataclass(frozen=True)
class Choice:
    model: str
    tier: str
    group: str | None
    reason: str
    downgraded: bool = False
    headroom: float | None = None  # room left in the model's quota group; None when the reading did not say
    weekly: float | None = None  # the group's weekly and 5-hour fractions left when the model was chosen
    five_hour: float | None = None
    quota_stale: bool = False


def _pct(value: float) -> str:
    return f"{round(value * 100)}%"


def _try_tier(config: RouterConfig, tier: str, snapshot: QuotaSnapshot | None, catalog: ModelCatalog | None,
              blocked: set, now: datetime, *, allow_unknown: bool, rejected: dict[str, set[str]] | None,
              load: dict[str, GroupLoad] | None = None) -> tuple | None:
    for rank in config.tiers.get(tier, []):
        scored = []
        for index, model in enumerate(rank):
            if model in blocked:
                if rejected is not None:
                    rejected.setdefault("blocked_models", set()).add(model)
                continue
            group = snapshot.group_of(catalog, model) if snapshot is not None and catalog is not None else None
            if group is None:
                if rejected is not None:
                    rejected.setdefault("unknown_group_models", set()).add(model)
                if not allow_unknown:
                    continue
                note = "quota unknown, first listed" if snapshot is None else "quota group not in the reading"
                scored.append((-1.0, -index, model, None, note, None, None, None))
                continue
            weekly, five = (
                window.remaining if window is not None and window.resets_at is None else window_left(window, now)
                for window in (group.weekly, group.five_hour)
            )
            if weekly < config.reserve_weekly or five < config.reserve_five_hour:
                if rejected is not None:
                    rejected.setdefault("below_reserve_models", set()).add(model)
                continue
            raw = min(weekly, five)
            note = f"{group.name} has {_pct(raw)} left (week {_pct(weekly)}, 5h {_pct(five)})"
            running = (load or {}).get(group.name)
            headroom = raw
            if running is not None and running.count > 0:
                # Attempts still running here will spend from the same reading: count them before starting another.
                weekly_after = weekly - running.count * running.weekly
                five_after = five - running.count * running.five_hour
                if weekly_after < config.reserve_weekly or five_after < config.reserve_five_hour:
                    if rejected is not None:
                        rejected.setdefault("in_flight_models", set()).add(model)
                    continue
                headroom = min(weekly_after, five_after)
                note = f"{note}; {running.count} running here, {_pct(headroom)} left after them"
            scored.append((headroom, -index, model, group.name, note, headroom, weekly, five))
        if scored:
            best = max(scored)
            return best[2], best[3], best[4], best[5], best[6], best[7]
    return None


def keep_only(config: RouterConfig, wanted: str, catalog: ModelCatalog | None) -> RouterConfig:
    """The same config limited to what the user asked for: one model id, or a family such as `gemini`.

    An exact id, listed by the profile or offered by the account, stands in for every tier. A family keeps the listed
    models whose id starts with it, in their tiers and ranks. Nothing outside the request is ever left to fall back on."""
    listed = {m for ranks in config.tiers.values() for rank in ranks for m in rank}
    if wanted in listed or (catalog and catalog.display_name(wanted) is not None):
        return replace(config, tiers={tier: [[wanted]] for tier in config.tiers})
    tiers = {}
    for tier, ranks in config.tiers.items():
        kept = [[m for m in rank if m.startswith(f"{wanted}-")] for rank in ranks]
        if any(kept):
            tiers[tier] = [rank for rank in kept if rank]
    if not tiers:
        raise NoModelAvailable(f"this agent lists no model matching {wanted!r}")
    return replace(config, tiers=tiers)


def tiers_to_try(config: RouterConfig, role: str | None, tier: str | None) -> list[str]:
    """The listed tiers a send may use, in order. `tier` is the user's explicit choice; None follows the role."""
    if tier is not None:
        return [tier] if tier in config.tiers else []
    wanted = config.role_tiers.get(role or "", DEFAULT_TIER)
    if wanted not in config.tiers:
        wanted = next((t for t in TIER_ORDER if t in config.tiers), None)
    return [t for t in TIER_ORDER[TIER_ORDER.index(wanted):] if t in config.tiers] if wanted else []


def models_not_offered(config: RouterConfig, role: str | None, tier: str | None,
                       catalog: ModelCatalog | None) -> list[str]:
    """Every model a send could use, when the account offers none of them; else an empty list.

    An empty or missing catalog proves nothing, so it also gives an empty list."""
    tried = list(dict.fromkeys(
        m for t in tiers_to_try(config, role, tier) for rank in config.tiers.get(t, []) for m in rank))
    return tried if catalog and all(catalog.display_name(m) is None for m in tried) else []


def choose_model(config: RouterConfig, role: str | None, tier: str | None, snapshot: QuotaSnapshot | None,
                 catalog: ModelCatalog | None, blocked: set, now: datetime, *, allow_unknown: bool = True,
                 rejected: dict[str, set[str]] | None = None, load: dict[str, GroupLoad] | None = None) -> Choice:
    """The model to start. `tier` is the user's explicit choice (never downgraded); None means Auto, which follows
    the role and may step down a tier when the wanted one has nothing available.

    `load` names, per quota group, the attempts still running on this account: their expected spend is taken off the
    reading first. When nothing is left and some model was refused only because of them, QuotaBusy says to wait."""
    explicit = tier is not None
    wanted = tier or config.role_tiers.get(role or "", DEFAULT_TIER)
    if wanted not in config.tiers:
        if explicit:
            raise NoModelAvailable(f"this agent has no {wanted!r} models listed")
        wanted = next((t for t in TIER_ORDER if t in config.tiers), None)
        if wanted is None:
            raise NoModelAvailable("this agent lists no models to choose from")
    order = [wanted] if explicit else [t for t in TIER_ORDER[TIER_ORDER.index(wanted):] if t in config.tiers]
    reasons = rejected if rejected is not None else {}
    for use_unknown in ((False, True) if allow_unknown else (False,)):
        for step, name in enumerate(order):
            found = _try_tier(config, name, snapshot, catalog, blocked, now, allow_unknown=use_unknown, rejected=reasons,
                              load=load)
            if found:
                model, group, note, headroom, weekly, five = found
                if step:
                    note = f"{wanted} tier unavailable, downgraded to {name}: {note}"
                return Choice(model, name, group, f"{model}: {note}", downgraded=bool(step), headroom=headroom,
                              weekly=weekly, five_hour=five)
    if reasons.get("in_flight_models"):
        raise QuotaBusy(f"every {wanted} model with room is waiting on attempts still running on its quota group")
    tried = list(dict.fromkeys(m for t in order for rank in config.tiers.get(t, []) for m in rank))
    if (
        catalog
        and not reasons.get("blocked_models")
        and not reasons.get("below_reserve_models")
        and reasons.get("unknown_group_models")
        and all(catalog.display_name(m) is None for m in tried)
    ):
        raise NoModelAvailable(
            f"this account does not offer any {wanted} model ({', '.join(tried)}); check model_tiers for this profile"
        )
    raise NoModelAvailable(
        f"no {wanted} model has quota left" + ("" if explicit else " (lower tiers are exhausted too)")
    )
