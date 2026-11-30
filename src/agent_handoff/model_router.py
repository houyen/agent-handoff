"""Pick the model for one send: the task's tier, among models whose quota group still has room.

Pure: it gets the reading, the catalog and the models already paused, and returns a choice with its reason. A tier is
a list of ranks; models inside one rank are treated as equals, so the one in the group with the most room wins and the
scarcer group is spared. Tiers follow the Claude scale (strong ~ Opus, balanced ~ Sonnet, fast ~ Haiku); which model
sits in which tier is data in the agent profile, not code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .agent_quota import ModelCatalog, QuotaSnapshot, group_headroom, window_left
from .errors import BoardError

TIER_ORDER = ("strong", "balanced", "fast")
DEFAULT_TIER = "balanced"


class NoModelAvailable(BoardError):
    code = "no_model_available"


@dataclass(frozen=True)
class RouterConfig:
    tiers: dict  # {tier: [[model id, ...], ...]} each inner list is one rank of equals
    role_tiers: dict = field(default_factory=dict)  # {role: tier}
    reserve_weekly: float = 0.10  # a group with less than this fraction left in either window is not used
    reserve_five_hour: float = 0.10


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


def _pct(value: float) -> str:
    return f"{round(value * 100)}%"


def _try_tier(config: RouterConfig, tier: str, snapshot: QuotaSnapshot | None, catalog: ModelCatalog,
              blocked: set, now: datetime) -> tuple | None:
    for rank in config.tiers.get(tier, []):
        scored = []
        for index, model in enumerate(rank):
            if model in blocked:
                continue
            group = snapshot.group_of(catalog, model) if snapshot is not None else None
            if group is None:
                note = "quota unknown, first listed" if snapshot is None else "quota group not in the reading"
                scored.append((1.0, -index, model, None, note, None, None, None))
                continue
            weekly, five = window_left(group.weekly, now), window_left(group.five_hour, now)
            if weekly < config.reserve_weekly or five < config.reserve_five_hour:
                continue
            note = f"{group.name} has {_pct(group_headroom(group, now))} left (week {_pct(weekly)}, 5h {_pct(five)})"
            scored.append((group_headroom(group, now), -index, model, group.name, note, group_headroom(group, now), weekly, five))
        if scored:
            best = max(scored)
            return best[2], best[3], best[4], best[5], best[6], best[7]
    return None


def choose_model(config: RouterConfig, role: str | None, tier: str | None, snapshot: QuotaSnapshot | None,
                 catalog: ModelCatalog, blocked: set, now: datetime) -> Choice:
    """The model to start. `tier` is the user's explicit choice (never downgraded); None means Auto, which follows
    the role and may step down a tier when the wanted one has nothing available."""
    explicit = tier is not None
    wanted = tier or config.role_tiers.get(role or "", DEFAULT_TIER)
    if wanted not in config.tiers:
        if explicit:
            raise NoModelAvailable(f"this agent has no {wanted!r} models listed")
        wanted = next((t for t in TIER_ORDER if t in config.tiers), None)
        if wanted is None:
            raise NoModelAvailable("this agent lists no models to choose from")
    order = [wanted] if explicit else [t for t in TIER_ORDER[TIER_ORDER.index(wanted):] if t in config.tiers]
    for step, name in enumerate(order):
        found = _try_tier(config, name, snapshot, catalog, blocked, now)
        if found:
            model, group, note, headroom, weekly, five = found
            if step:
                note = f"{wanted} tier unavailable, downgraded to {name}: {note}"
            return Choice(model, name, group, f"{model}: {note}", downgraded=bool(step), headroom=headroom,
                          weekly=weekly, five_hour=five)
    raise NoModelAvailable(
        f"no {wanted} model has quota left" + ("" if explicit else " (lower tiers are exhausted too)")
    )
