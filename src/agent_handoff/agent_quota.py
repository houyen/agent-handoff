"""Read how much quota an Antigravity account has left, per model group and window.

Source: `<agy command> -p "/usage" --output-format json`. Observed on this machine: it answers from local state in a
fraction of a second, runs no model turn (`num_turns: 0`, zero tokens), and the account is chosen by the command itself
(`agy` and the `agy2` wrapper keep separate logins, so their numbers differ). The data holds, per group of models, a
weekly and a 5-hour bucket with the fraction left and when it refreshes.

Everything here fails closed to "unknown": a command that cannot run, output that does not parse, or a model the
reading does not mention all mean the caller falls back to its reactive handling instead of guessing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

_PLAIN_WORD = re.compile(r"^[A-Za-z0-9_./=:@,+-]+$")
_EFFORT_SUFFIX = re.compile(r"\s*\((?:Low|Medium|High|XHigh|Max)\)$")
_GROUP_MODELS = re.compile(r"Models within this group:\s*(.+)$", re.IGNORECASE | re.DOTALL)
_EPOCH_YEAR = 1971  # the host reports "no window yet" as 1970-01-01T00:00:00Z


@dataclass(frozen=True)
class Window:
    remaining: float  # fraction left, 0.0 to 1.0
    resets_at: datetime | None  # None: the window has not started


@dataclass(frozen=True)
class QuotaGroup:
    name: str
    models: list = field(default_factory=list)  # display names, without effort
    weekly: Window | None = None
    five_hour: Window | None = None


@dataclass(frozen=True)
class QuotaSnapshot:
    groups: list
    read_at: datetime | None = None

    def group_of(self, catalog: "ModelCatalog", model_id: str) -> QuotaGroup | None:
        label = catalog.display_name(model_id)
        if label is None:
            return None
        for group in self.groups:
            if label in group.models:
                return group
        return None


class ModelCatalog:
    """Model id to display name, from `agy models` ("<id>\\t<Display Name (Effort)>")."""

    def __init__(self, labels: dict[str, str]):
        self._labels = labels

    @classmethod
    def parse(cls, text: str) -> "ModelCatalog":
        labels = {}
        for line in (text or "").splitlines():
            model_id, sep, label = line.partition("\t")
            if sep and model_id.strip() and label.strip():
                labels[model_id.strip()] = _EFFORT_SUFFIX.sub("", label.strip())
        return cls(labels)

    def display_name(self, model_id: str) -> str | None:
        return self._labels.get(model_id)

    def __bool__(self) -> bool:
        return bool(self._labels)


def _window(bucket: object) -> Window | None:
    if not isinstance(bucket, dict) or not isinstance(bucket.get("remaining_fraction"), (int, float)):
        return None
    raw = bucket.get("reset_time")
    resets = None
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            resets = parsed if parsed.year >= _EPOCH_YEAR else None
        except ValueError:
            resets = None
    return Window(max(0.0, min(1.0, float(bucket["remaining_fraction"]))), resets)


def parse_usage(text: str) -> QuotaSnapshot | None:
    """The reading in `/usage` JSON output, or None when it is not what was expected."""
    try:
        groups_raw = json.loads(text)["command"]["data"]["groups"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(groups_raw, list):
        return None
    groups = []
    for raw in groups_raw:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
            return None
        by_window = {b.get("window"): _window(b) for b in raw.get("buckets") or [] if isinstance(b, dict)}
        weekly, five_hour = by_window.get("weekly"), by_window.get("5h")
        if weekly is None and five_hour is None:
            return None
        found = _GROUP_MODELS.search(str(raw.get("description") or ""))
        models = [m.strip() for m in found.group(1).split(", ")] if found else []
        groups.append(QuotaGroup(raw["name"], models, weekly, five_hour))
    return QuotaSnapshot(groups) if groups else None


def _left(window: Window | None, now: datetime) -> float:
    """What is left in a window. One whose refresh time has passed, or that has not started, counts as full."""
    if window is None or window.resets_at is None or now >= window.resets_at:
        return 1.0
    return window.remaining


def window_left(window: Window | None, now: datetime) -> float:
    return _left(window, now)


def group_headroom(group: QuotaGroup, now: datetime) -> float:
    """The scarcer of the two windows: the group is only as available as its tightest limit."""
    return min(_left(group.weekly, now), _left(group.five_hour, now))


Run = Callable[[list, float], "tuple[int, str]"]

# Every fresh read of an account can refresh its token, and a token the agent cannot store in a keychain makes macOS ask
# about it (observed with a profile that has its own HOME), so a reading is kept for a long time. Quota moves slowly
# against a 5-hour and a weekly limit; the cost of a stale reading is a choice made on numbers a few minutes old, and the
# reactive pause after a real failure is the safety net.
DEFAULT_TTL_SECONDS = 600.0
DEFAULT_FAILURE_TTL_SECONDS = 120.0


def _default_ttl() -> float:
    try:
        value = float(os.environ.get("AGENT_HANDOFF_QUOTA_TTL_SECONDS", DEFAULT_TTL_SECONDS))
    except ValueError:
        return DEFAULT_TTL_SECONDS
    return value if value > 0 else DEFAULT_TTL_SECONDS


def subprocess_run(argv: list, timeout_s: float) -> tuple[int, str]:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    return done.returncode, done.stdout


class QuotaReader:
    """Reads and remembers quota per account command, so a burst of sends costs one read, not one each."""

    def __init__(self, run: Run = subprocess_run, ttl_seconds: float | None = None,
                 failure_ttl_seconds: float = DEFAULT_FAILURE_TTL_SECONDS, timeout_seconds: float = 20.0,
                 clock: Callable[[], datetime] | None = None):
        self._run = run
        self._ttl = ttl_seconds if ttl_seconds is not None else _default_ttl()
        self._failure_ttl = failure_ttl_seconds
        self._timeout = timeout_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._refreshing: set[str] = set()
        self._guard = threading.Lock()
        self._usage: dict[str, tuple[float, QuotaSnapshot | None]] = {}
        self._catalogs: dict[str, ModelCatalog] = {}

    def _now(self) -> float:
        return self._clock().timestamp()

    def read(self, command: str, fresh: bool = False) -> QuotaSnapshot | None:
        """The account's reading, from the command or from memory. `fresh` skips memory: used right after work, when
        the point is to see what the work cost."""
        if not _PLAIN_WORD.match(command or ""):
            return None
        cached = None if fresh else self._usage.get(command)
        if cached is not None:
            stamp, snapshot = cached
            if self._now() - stamp < (self._ttl if snapshot is not None else self._failure_ttl):
                return snapshot
        snapshot = None
        try:
            code, out = self._run([command, "-p", "/usage", "--output-format", "json", "--print-timeout", "15s"],
                                  self._timeout)
            if code == 0:
                snapshot = parse_usage(out)
        except (OSError, subprocess.TimeoutExpired):
            snapshot = None
        if snapshot is not None:
            snapshot = QuotaSnapshot(snapshot.groups, read_at=self._clock())
        self._usage[command] = (self._now(), snapshot)
        return snapshot

    def peek(self, command: str) -> QuotaSnapshot | None:
        """What is remembered for this account, at once. Never waits for the command.

        A reading that is missing or older than the time to live is refreshed in the background (one refresh per
        account at a time), and the old reading, if any, is returned meanwhile. Used where a person is waiting on a page."""
        if not _PLAIN_WORD.match(command or ""):
            return None
        cached = self._usage.get(command)
        fresh = cached is not None and self._now() - cached[0] < (self._ttl if cached[1] is not None else self._failure_ttl)
        if not fresh:
            with self._guard:
                start = command not in self._refreshing
                self._refreshing.add(command)
            if start:
                threading.Thread(target=self._refresh, args=(command,), name="agent-quota-refresh", daemon=True).start()
        return cached[1] if cached is not None else None

    def _refresh(self, command: str) -> None:
        try:
            stamp = self._usage.get(command)
            if stamp is not None:
                self._usage[command] = (0.0, stamp[1])  # expired, so read() asks the command again
            self.read(command)
        finally:
            with self._guard:
                self._refreshing.discard(command)

    def catalog(self, command: str) -> ModelCatalog:
        if not _PLAIN_WORD.match(command or ""):
            return ModelCatalog({})
        if command not in self._catalogs or not self._catalogs[command]:
            try:
                code, out = self._run([command, "models"], self._timeout)
                self._catalogs[command] = ModelCatalog.parse(out) if code == 0 else ModelCatalog({})
            except (OSError, subprocess.TimeoutExpired):
                self._catalogs[command] = ModelCatalog({})
        return self._catalogs[command]
