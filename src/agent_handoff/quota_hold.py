"""Pure quota decisions for the Codex dispatch gate."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isclose

from .agent_quota import QuotaSnapshot
from .agents import AgentProfile


@dataclass(frozen=True)
class QuotaReading:
    """One fresh read, including a failed read represented by a missing snapshot."""

    snapshot: QuotaSnapshot | None
    read_at: datetime


@dataclass(frozen=True)
class Hold:
    reason: str
    until: datetime | None = None

    def view(self) -> dict:
        return {"reason": self.reason, "until": self.until.isoformat() if self.until else None}

    def retry_at(self, read_at: datetime) -> datetime:
        if self.until is not None and self.until <= read_at:
            return read_at + timedelta(seconds=60)
        deadline = read_at + timedelta(minutes=5)
        return min(deadline, self.until) if self.until else deadline


def quota_hold(profile: AgentProfile, snapshot: QuotaSnapshot | None) -> Hold | None:
    """One group needs room above the reserve in every window it reports."""
    estimates = []
    has_windows = False
    for group in snapshot.groups if snapshot else ():
        windows = [
            (window, reserve)
            for window, reserve in (
                (group.five_hour, max(.20, profile.reserve_five_hour)),
                (group.weekly, profile.reserve_weekly),
            )
            if window is not None
        ]
        if not windows:
            continue
        has_windows = True
        blocked = [window for window, reserve in windows
                   if window.remaining <= reserve or isclose(window.remaining, reserve, abs_tol=1e-12, rel_tol=0)]
        if not blocked:
            return None
        resets = [window.resets_at for window in blocked]
        if all(reset is not None for reset in resets):
            estimates.append(max(resets))
    if not has_windows:
        return Hold("quota_unknown")
    return Hold("quota_low", min(estimates, default=None))
