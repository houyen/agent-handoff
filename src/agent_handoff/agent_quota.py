"""Read how much quota an Antigravity account has left, per model group and window.

Source: `<agy command> -p "/usage" --output-format json`. Observed on this machine: it asks Google's servers
each time (about 3 seconds; with no network it fails instead of repeating an old number), so it also shows what another
machine spent on the same account. It runs no model turn (`num_turns: 0`, zero tokens), and the account is chosen by the
command itself (`agy` and the `agy2` wrapper keep separate logins, so their numbers differ). The data holds, per group of models, a
weekly and a 5-hour bucket with the fraction left and when it refreshes.

Everything here fails closed to "unknown": a command that cannot run, output that does not parse, or a model the
reading does not mention all mean the caller falls back to its reactive handling instead of guessing.
"""

from __future__ import annotations

import errno
import json
import os
import re
import select
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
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

    def ids(self) -> list[str]:
        return list(self._labels)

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
# The one retry of a send is cut short: the send holds a host lock, and a normal read takes about 4 seconds. The
# command's own limit must stay below this so it ends first.
RETRY_TIMEOUT_SECONDS = 8.0
RETRY_PRINT_TIMEOUT = "6s"
_PERMANENT_ERRORS = frozenset({"command not found", "Codex CLI not found"})


def _default_ttl() -> float:
    try:
        value = float(os.environ.get("AGENT_HANDOFF_QUOTA_TTL_SECONDS", DEFAULT_TTL_SECONDS))
    except ValueError:
        return DEFAULT_TTL_SECONDS
    return value if value > 0 else DEFAULT_TTL_SECONDS


def _is_executable_file(path: str | Path) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _fallback_command_dirs() -> tuple[Path, ...]:
    home = Path.home()
    return (
        home / ".local" / "bin",
        home / "bin",
        home / ".gemini" / "antigravity-cli" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    )


def resolve_quota_command(command: str) -> str | None:
    """Resolve a quota command name or path, falling back to standard user install directories."""
    if not _PLAIN_WORD.match(command or ""):
        return None
    if "/" in command:
        return command if _is_executable_file(command) else None
    found = shutil.which(command)
    if found and _is_executable_file(found):
        return found
    for directory in _fallback_command_dirs():
        candidate = directory / command
        if _is_executable_file(candidate):
            return str(candidate)
    return None


def subprocess_run(argv: list, timeout_s: float) -> tuple[int, str]:
    resolved = resolve_quota_command(str(argv[0])) if argv else None
    if resolved is None:
        name = argv[0] if argv else ""
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    parent = os.path.dirname(os.path.abspath(resolved))
    path_env = os.environ.get("PATH", "")
    path_parts = path_env.split(os.pathsep) if path_env else []
    env = None
    if parent and parent not in path_parts:
        env = dict(os.environ)
        env["PATH"] = f"{parent}{os.pathsep}{path_env}" if path_env else parent
    done = subprocess.run([resolved, *argv[1:]], capture_output=True, text=True, timeout=timeout_s, check=False, env=env)
    return done.returncode, done.stdout


class QuotaReader:
    """Reads and remembers quota per account command, so a burst of sends costs one read, not one each."""

    def __init__(self, run: Run = subprocess_run, ttl_seconds: float | None = None,
                 failure_ttl_seconds: float = DEFAULT_FAILURE_TTL_SECONDS, timeout_seconds: float = 20.0,
                 clock: Callable[[], datetime] | None = None,
                 log: Callable[[str], None] | None = None):
        self._run = run
        self._ttl = ttl_seconds if ttl_seconds is not None else _default_ttl()
        self._failure_ttl = failure_ttl_seconds
        self._timeout = timeout_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._log = log
        self._refreshing: set[str] = set()
        self._listing: set[str] = set()  # accounts whose model catalog is being read in the background
        self._guard = threading.Lock()
        self._usage: dict[str, tuple[float, QuotaSnapshot | None]] = {}
        self._last_good: dict[str, tuple[float, QuotaSnapshot]] = {}
        self._catalogs: dict[str, ModelCatalog] = {}
        self._last_error: dict[str, str] = {}
        self._started: dict[str, int] = {}  # per command: how many reads have started
        self._recorded: dict[str, int] = {}  # per command: the start order of the newest read whose result was kept

    def _begin_read(self, command: str) -> int:
        """Number a read by when it starts, so a result that arrives late cannot replace a newer one."""
        with self._guard:
            order = self._started.get(command, 0) + 1
            self._started[command] = order
            return order

    def _now(self) -> float:
        return self._clock().timestamp()

    def current_time(self) -> datetime:
        """The reader's clock, so a summary judges reset times by the same instant as the reading."""
        return self._clock()

    def _is_fresh(self, cached: tuple[float, QuotaSnapshot | None] | None) -> bool:
        if cached is None:
            return False
        stamp, snapshot = cached
        return self._now() - stamp < (self._ttl if snapshot is not None else self._failure_ttl)

    def _run_command(self, argv: list[str], timeout_s: float | None = None) -> tuple[str | None, str | None]:
        try:
            code, out = self._run(argv, self._timeout if timeout_s is None else timeout_s)
        except FileNotFoundError:
            return None, "command not found"
        except OSError:
            return None, "command failed"
        except subprocess.TimeoutExpired:
            return None, "timeout"
        if code != 0:
            return None, f"exit {code}"
        return out, None

    def _emit_error(self, command: str, reason: str) -> None:
        if self._log is not None:
            self._log(f"quota read failed for {command}: {reason}")

    def last_error(self, command: str) -> str | None:
        """Return the last non-sensitive failure reason for `command`, or None when the last read succeeded."""
        with self._guard:
            return self._last_error.get(command)

    def _fetch(self, command: str, retry: bool = False) -> tuple[QuotaSnapshot | None, str | None]:
        if retry:
            limit = min(self._timeout, RETRY_TIMEOUT_SECONDS)
            argv = [command, "-p", "/usage", "--output-format", "json", "--print-timeout", RETRY_PRINT_TIMEOUT]
            out, error = self._run_command(argv, limit)
        else:
            out, error = self._run_command(
                [command, "-p", "/usage", "--output-format", "json", "--print-timeout", "15s"])
        if out is None:
            return None, error
        snapshot = parse_usage(out)
        return snapshot, None if snapshot else "invalid output"

    def _record_result(self, command: str, snapshot: QuotaSnapshot | None, error: str | None,
                       order: int | None = None) -> QuotaSnapshot | None:
        """Keep a result unless a read that started later has already been kept. The caller gets its own result."""
        if snapshot is not None:
            snapshot = QuotaSnapshot(snapshot.groups, read_at=self._clock())
        now = self._now()
        with self._guard:
            if order is not None:
                if order < self._recorded.get(command, 0):
                    return snapshot
                self._recorded[command] = order
            self._usage[command] = (now, snapshot)
            if snapshot is not None:
                self._last_good[command] = (now, snapshot)
            if error is None:
                self._last_error.pop(command, None)
            else:
                self._last_error[command] = error
        if error is not None:
            self._emit_error(command, error)
        return snapshot

    def _usable_last_good(self, command: str) -> QuotaSnapshot | None:
        with self._guard:
            good = self._last_good.get(command)
        if good is None:
            return None
        stamp, snapshot = good
        return snapshot if self._now() - stamp <= self._ttl else None

    def read(self, command: str, fresh: bool = False) -> QuotaSnapshot | None:
        """The account's reading, from the command or from memory. `fresh` skips memory: used right after work, when
        the point is to see what the work cost."""
        if not _PLAIN_WORD.match(command or ""):
            return None
        if not fresh:
            with self._guard:
                cached = self._usage.get(command)
            if self._is_fresh(cached):
                return cached[1]
        order = self._begin_read(command)
        snapshot, error = self._fetch(command)
        return self._record_result(command, snapshot, error, order)

    def read_for_send(self, command: str) -> tuple[QuotaSnapshot | None, bool]:
        """Read quota for routing a send, falling back to a recent good reading or a single retry on failure.

        Returns `(snapshot, stale)`. A failed read still updates `last_error` and `_usage` without destroying the
        remembered good reading."""
        if not _PLAIN_WORD.match(command or ""):
            return None, False
        order = self._begin_read(command)
        snapshot, error = self._fetch(command)
        snapshot = self._record_result(command, snapshot, error, order)
        if snapshot is not None:
            return snapshot, False
        fallback = self._usable_last_good(command)
        if fallback is not None:
            return fallback, True
        if error not in _PERMANENT_ERRORS:
            order = self._begin_read(command)
            snapshot, error = self._fetch(command, retry=True)
            snapshot = self._record_result(command, snapshot, error, order)
            if snapshot is not None:
                return snapshot, False
        return None, False

    def peek(self, command: str) -> QuotaSnapshot | None:
        """What is remembered for this account, at once. Never waits for the command.

        A reading that is missing or older than the time to live is refreshed in the background (one refresh per
        account at a time), and the old reading, if any, is returned meanwhile. Used where a person is waiting on a page."""
        if not _PLAIN_WORD.match(command or ""):
            return None
        with self._guard:
            cached = self._usage.get(command)
            start = False
            if not self._is_fresh(cached) and command not in self._refreshing:
                self._refreshing.add(command)
                start = True
        if start:
            threading.Thread(target=self._refresh, args=(command,), name="agent-quota-refresh", daemon=True).start()
        return cached[1] if cached is not None else None

    def _refresh(self, command: str) -> None:
        try:
            # read() checks freshness itself: a reading that became fresh since the refresh was requested is kept.
            self.read(command)
        finally:
            with self._guard:
                self._refreshing.discard(command)

    def known_catalog(self, command: str) -> ModelCatalog | None:
        """The catalog remembered for this account, at once; None when it is not known yet.

        A missing catalog is read in the background, so a request that a person waits on never runs the command."""
        if not _PLAIN_WORD.match(command or ""):
            return None
        with self._guard:
            known = self._catalogs.get(command)
            start = known is None and command not in self._listing
            if start:
                self._listing.add(command)
        if start:
            threading.Thread(target=self._list_models, args=(command,), name="agent-models-read", daemon=True).start()
        return known or None

    def _list_models(self, command: str) -> None:
        try:
            self.catalog(command)
        finally:
            with self._guard:
                self._listing.discard(command)

    def catalog(self, command: str) -> ModelCatalog:
        if not _PLAIN_WORD.match(command or ""):
            return ModelCatalog({})
        with self._guard:
            existing = self._catalogs.get(command)
        if existing:
            return existing
        catalog = ModelCatalog({})
        out, error = self._run_command([command, "models"])
        if out is not None:
            catalog = ModelCatalog.parse(out)
            if not catalog:
                error = "invalid output"
        with self._guard:
            current = self._catalogs.get(command)
            if current:
                return current
            self._catalogs[command] = catalog
            if error is not None:
                self._last_error.setdefault(command, error)
        if error is not None:
            self._emit_error(command, error)
        return catalog


def parse_codex_limits(result: dict) -> QuotaSnapshot | None:
    """Normalize the subscription buckets supported by the quota view."""
    limits = result.get("rateLimitsByLimitId")
    rates = list(limits.values()) if isinstance(limits, dict) and limits else [result.get("rateLimits")]
    groups = []
    for rate in rates:
        if not isinstance(rate, dict):
            continue
        windows = {}
        for key in ("primary", "secondary"):
            bucket = rate.get(key)
            if not isinstance(bucket, dict):
                continue
            minutes = bucket.get("windowDurationMins")
            used = bucket.get("usedPercent")
            reset = bucket.get("resetsAt")
            if minutes not in (300, 10080) or type(used) not in (int, float) or not 0 <= used <= 100:
                continue
            try:
                resets_at = datetime.fromtimestamp(reset, timezone.utc) if reset else None
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            windows[minutes] = Window(1 - used / 100, resets_at)
        if windows:
            name = rate.get("limitName") or rate.get("limitId") or "Codex"
            groups.append(QuotaGroup(str(name), weekly=windows.get(10080), five_hour=windows.get(300)))
    return QuotaSnapshot(groups) if groups else None


class CodexQuotaReader(QuotaReader):
    """Read the board host's signed-in Codex CLI account through the official App Server."""

    def __init__(self):
        super().__init__(timeout_seconds=5.0)
        self._read_lock = threading.Lock()

    def read(self, command: str = "codex", fresh: bool = False) -> QuotaSnapshot | None:
        with self._read_lock:
            return super().read(command, fresh=fresh)

    def read_for_send(self, command: str = "codex") -> tuple[QuotaSnapshot | None, bool]:
        with self._read_lock:
            return super().read_for_send(command)

    def _fetch(self, command: str, retry: bool = False) -> tuple[QuotaSnapshot | None, str | None]:
        resolved = resolve_quota_command(command)
        if resolved is None:
            return None, "Codex CLI not found"
        try:
            with subprocess.Popen([resolved, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as process:
                try:
                    return self._read_limits(process)
                finally:
                    if process.poll() is None:
                        process.kill()
        except OSError:
            return None, "Codex App Server failed"

    def _read_limits(self, process) -> tuple[QuotaSnapshot | None, str | None]:
        deadline = time.monotonic() + self._timeout
        process.stdin.write(b'{"id":1,"method":"initialize","params":{"clientInfo":{"name":"agent-handoff","version":"1"}}}\n')
        process.stdin.flush()
        pending = b""
        initialized = False
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                return None, "Codex App Server timed out"
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                return None, "Codex App Server exited"
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                try:
                    reply = json.loads(line)
                except (ValueError, UnicodeError):
                    return None, "invalid Codex App Server response"
                if not isinstance(reply, dict):
                    continue
                result = reply.get("result")
                if reply.get("id") == 1 and not initialized:
                    if not isinstance(result, dict):
                        return None, "Codex App Server initialization failed"
                    initialized = True
                    process.stdin.write(b'{"method":"initialized"}\n{"id":2,"method":"account/rateLimits/read"}\n')
                    process.stdin.flush()
                elif reply.get("id") == 2 and initialized:
                    snapshot = parse_codex_limits(result) if isinstance(result, dict) else None
                    return snapshot, None if snapshot else "no Codex subscription limits available"
