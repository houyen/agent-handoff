"""SessionTransport that runs headless `claude`, `codex`, or `antigravity` CLIs directly as detached subprocesses.

`session_ref` follows the same shape as `OrcaWorkerTransport`:
    claude-headless                      working directory defaults to current / configured cwd
    claude-headless@path:/work/copy      working directory is /work/copy (prepared by Dispatcher/WorktreeManager)
    pool:my-pool@path:/work/copy         pool member selected at send time via shared model routing

Delivery follows the SessionTransport contract:
  * A durable JSON record is written atomically with state="starting" BEFORE any process is spawned.
  * Absence of a record therefore proves the request was never delivered (`ABSENT` with `absence_is_proof=True`).
  * Sending the same request_id with the same prompt replays the stored receipt without spawning again; different text
    raises `TransportError(code="request_mismatch")`.
  * The prompt is piped over stdin only and never written to argv, records, or logs.
  * `python -m agent_handoff.subprocess_runner --record <path>` runs detached (`start_new_session=True`) so service
    restarts never kill the running agent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .agent_quota import QuotaReader, resolve_quota_command
from .agents import AgentProfile, AgentRegistry, SUBPROCESS_CLIS, is_pool_ref, pick_listed_model, quota_command_of
from .errors import TransportError
from .orca_worker_transport import KIND_BY_AGENT_CLI, ProfileRoutingMixin, require_still_wanted, split_ref
from .stop_cause import STOP_CAUSES, classify_stop, format_tail
from .subprocess_runner import is_same_process_alive, pid_start_time, read_record, write_record_atomic
from .transport import (
    AmbiguousSend,
    Presence,
    Receipt,
    ReconcileResult,
    TargetInfo,
    TargetKind,
    Tri,
)

START_TIMEOUT_S = 10.0
STOP_GRACE_S = 5.0
POLL_INTERVAL_S = 0.02
LOG_READ_MAX_BYTES = 65536
LOG_TAIL_READ_LINES = 30
_SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def _safe_filename(request_key: str) -> str:
    if _SAFE_KEY.match(request_key) and ".." not in request_key:
        return request_key
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", request_key).strip("._-")[:80] or "req"
    suffix = hashlib.sha256(request_key.encode("utf-8")).hexdigest()[:16]
    return f"{cleaned}-{suffix}"


def _read_log_lines(log_path: str | Path | None, *, max_bytes: int = LOG_READ_MAX_BYTES, limit: int = LOG_TAIL_READ_LINES) -> list[str]:
    if not log_path:
        return []
    path = Path(log_path)
    try:
        size = path.stat().st_size
        if size <= 0:
            return []
        with path.open("rb") as stream:
            trimmed = size > max_bytes
            if trimmed:
                stream.seek(size - max_bytes)
            raw = stream.read(max_bytes)
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if trimmed and len(lines) > 1:
        lines = lines[1:]
    return lines[-limit:] if limit > 0 else lines


def _write_stdin_bounded(stream, payload: bytes, deadline: float, monotonic: Callable[[], float]) -> int:
    """Write `payload` to a pipe stream without blocking past `deadline`, then close it.

    Returns the number of bytes written.
    """
    sent = 0
    try:
        if not payload or stream is None:
            return 0
        fd = stream.fileno()
        try:
            os.set_blocking(fd, False)
        except OSError:
            written = stream.write(payload)
            stream.flush()
            return len(payload) if written is None else int(written)
        view = memoryview(payload)
        sel = selectors.DefaultSelector()
        try:
            sel.register(fd, selectors.EVENT_WRITE)
            while sent < len(payload):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return sent
                events = sel.select(timeout=remaining)
                if not events:
                    return sent
                try:
                    written = os.write(fd, view[sent:])
                except BlockingIOError:
                    continue
                except (BrokenPipeError, OSError):
                    return sent
                if written <= 0:
                    return sent
                sent += written
            return sent
        finally:
            sel.close()
    except (BrokenPipeError, OSError):
        return sent
    finally:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


class SubprocessTransport(ProfileRoutingMixin):
    adapter_name = "subprocess"
    accepts_hints = True

    def __init__(
        self,
        registry: AgentRegistry,
        state_dir: Path | str | None = None,
        namespace: str = "",
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        quota: QuotaReader | None = None,
        clock: Callable[[], datetime] | None = None,
        which: Callable[[str], str | None] = shutil.which,
        python_executable: str | None = None,
        start_timeout_s: float = START_TIMEOUT_S,
        stop_grace_s: float = STOP_GRACE_S,
        poll_interval_s: float = POLL_INTERVAL_S,
        default_cwd: Path | str | None = None,
        pid_probe: Callable[[int], str | None] = pid_start_time,
    ):
        if any(c in namespace for c in "#]"):
            raise ValueError("namespace must not contain '#' or ']'")
        self._registry = registry
        self._state_dir = Path(state_dir) if state_dir is not None else registry.path.parent / "subprocess"
        self._namespace = namespace
        self._sleep = sleep
        self._monotonic = monotonic
        self._quota = quota or QuotaReader()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._which = which
        self._python_executable = python_executable or sys.executable
        self._start_timeout_s = float(start_timeout_s)
        self._stop_grace_s = float(stop_grace_s)
        self._poll_interval_s = float(poll_interval_s)
        self._default_cwd = Path(default_cwd) if default_cwd is not None else None
        self._pid_probe = pid_probe
        self._pending_runners: list[subprocess.Popen] = []

    def _key(self, request_id: str) -> str:
        return f"{self._namespace}.{request_id}" if self._namespace else request_id

    def _record_path(self, request_key: str) -> Path:
        return self._state_dir / f"{_safe_filename(request_key)}.json"

    def _log_path(self, request_key: str) -> Path:
        return self._state_dir / f"{_safe_filename(request_key)}.log"

    def _reap_runners(self) -> None:
        if not self._pending_runners:
            return
        self._pending_runners = [proc for proc in self._pending_runners if proc.poll() is None]

    @staticmethod
    def _cli_command(profile: AgentProfile) -> str:
        if profile.agent_cli == "antigravity":
            return quota_command_of(profile) or "agy"
        return profile.agent_cli

    def _resolve_executable(self, profile: AgentProfile) -> str | None:
        command = self._cli_command(profile)
        found = self._which(command)
        if found is not None:
            return found
        if self._which is shutil.which:
            return resolve_quota_command(command)
        return None

    def _is_runnable_profile(self, profile: AgentProfile) -> bool:
        return profile.agent_cli in SUBPROCESS_CLIS and self._resolve_executable(profile) is not None

    def _runner_env(self) -> dict[str, str]:
        env = dict(os.environ)
        pkg_root = str(Path(__file__).resolve().parents[1])
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p]
        if pkg_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([pkg_root, *parts]) if parts else pkg_root
        return env

    # ---- describe ------------------------------------------------------------------------

    def describe(self, session_ref: str) -> TargetInfo:
        name, worktree = split_ref(session_ref)
        if is_pool_ref(name):
            return self._describe_pool(session_ref, name, worktree)
        try:
            profile, active = self._registry.gate(name)
            if not profile.model_tiers:
                pick_listed_model(profile, active)
        except TransportError as error:
            return TargetInfo(session_ref, TargetKind.UNKNOWN, live=False, attributes={"unavailable_code": error.code})
        kind = KIND_BY_AGENT_CLI.get(profile.agent_cli, TargetKind.UNKNOWN)
        attributes = {
            "agent": profile.name,
            "agent_cli": profile.agent_cli,
            "worktree": worktree,
            "launch": profile.launch,
        }
        if profile.agent_cli not in SUBPROCESS_CLIS:
            attributes["unavailable_code"] = "unsupported_target"
            return TargetInfo(session_ref, kind, live=False, attributes=attributes)
        if self._resolve_executable(profile) is None:
            attributes["unavailable_code"] = "not_writable"
            return TargetInfo(session_ref, kind, live=False, attributes=attributes)
        return TargetInfo(session_ref, kind, live=True, attributes=attributes)

    def _describe_pool(self, session_ref: str, pool_ref: str, worktree: str) -> TargetInfo:
        pool_name = pool_ref[len("pool:"):]
        members = self._registry.pool_members(pool_name)
        usable = []
        for member in members:
            try:
                profile, _ = self._registry.gate(member.name)
            except TransportError:
                continue
            if profile.model_tiers and self._is_runnable_profile(profile):
                usable.append(profile)
        if not usable:
            code = "agent_unavailable" if members else "unknown_agent"
            return TargetInfo(session_ref, TargetKind.UNKNOWN, live=False, attributes={"unavailable_code": code})
        kind = KIND_BY_AGENT_CLI.get(usable[0].agent_cli, TargetKind.UNKNOWN)
        return TargetInfo(
            session_ref,
            kind,
            live=True,
            attributes={
                "agent": pool_ref,
                "agent_cli": usable[0].agent_cli,
                "worktree": worktree,
                "launch": "pool",
            },
        )

    # ---- argv & cwd ----------------------------------------------------------------------

    @staticmethod
    def _build_argv(exe: str, profile: AgentProfile, model: str | None, cwd: str | None = None) -> list[str]:
        if profile.agent_cli == "claude":
            argv = [exe, "-p"]
            if model:
                argv.extend(["--model", model])
            argv.extend(profile.launch_args)
            return argv
        if profile.agent_cli == "codex":
            argv = [exe, "exec"]
            if model:
                argv.extend(["-m", model])
            effort = profile.effort if profile.effort and model == profile.model else None
            if effort:
                argv.extend(["-c", f"model_reasoning_effort={effort}"])
            argv.extend(profile.launch_args)
            return argv
        if profile.agent_cli == "antigravity":
            argv = [exe, "--input-format", "stream-json", "--output-format", "stream-json"]
            if model:
                argv.extend(["--model", model])
            effort = profile.effort if profile.effort and model == profile.model else None
            if effort:
                argv.extend(["--effort", effort])
            has_settings = any(arg == "--settings" or arg.startswith("--settings=") for arg in profile.launch_args)
            if cwd and not has_settings:
                settings = json.dumps({"trustedWorkspaces": [cwd]}, separators=(",", ":"))
                argv.extend(["--settings", settings])
            argv.extend(profile.launch_args)
            return argv
        raise TransportError(f"unsupported subprocess agent CLI: {profile.agent_cli!r}", code="unsupported_target")

    @staticmethod
    def _encode_prompt(profile: AgentProfile, text: str) -> bytes:
        if profile.agent_cli == "antigravity":
            payload = json.dumps({"event": "user", "message": {"content": text}}, ensure_ascii=False) + "\n"
            return payload.encode("utf-8")
        return text.encode("utf-8")

    def _resolve_cwd(self, worktree: str) -> str:
        if worktree == "current":
            cwd = self._default_cwd if self._default_cwd is not None else Path.cwd()
            if not cwd.is_dir():
                raise TransportError(f"working copy does not exist: {cwd}", code="worktree_not_found")
            return str(cwd)
        if worktree.startswith("path:"):
            raw = worktree[len("path:"):]
            if not raw or not Path(raw).is_dir():
                raise TransportError(f"working copy does not exist: {raw}", code="worktree_not_found")
            return raw
        raise TransportError(f"unsupported worktree selector: {worktree!r}", code="invalid_request")

    # ---- records & receipts --------------------------------------------------------------

    @staticmethod
    def _ref_from_record(record: dict) -> dict:
        ref: dict = {"request_key": record["request_key"]}
        for key in ("pid", "pid_started_at", "pgid", "log_path", "profile", "model"):
            if record.get(key) is not None:
                ref[key] = record[key]
        return ref

    @classmethod
    def _receipt(cls, request_id: str, record: dict) -> Receipt:
        return Receipt(
            request_id=request_id,
            accepted=Tri.YES,
            submitted=Tri.YES,
            started=Tri.YES,
            detail="subprocess started",
            ref=cls._ref_from_record(record),
        )

    def _load_record_for(self, request_id: str | None, ref: dict | None) -> dict | None:
        keys: list[str] = []
        if ref and ref.get("request_key"):
            keys.append(str(ref["request_key"]))
        if request_id:
            computed = self._key(request_id)
            if computed not in keys:
                keys.append(computed)
        for key in keys:
            rec = read_record(self._record_path(key))
            if rec is not None:
                return rec
        return None

    def _wait_for_started(self, record_path: Path, request_id: str, deadline: float) -> dict:
        while True:
            record = read_record(record_path)
            if record is not None:
                if record.get("pid") is not None:
                    return record
                if record.get("state") == "failed_to_start":
                    msg = record.get("error") or "failed to start agent subprocess"
                    raise TransportError(msg, code="spawn_failed")
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                latest = record or {}
                state = latest.get("state", "starting")
                tail = format_tail(_read_log_lines(latest.get("log_path")))
                ref = self._ref_from_record(latest) if latest.get("request_key") else None
                raise AmbiguousSend(
                    f"subprocess stayed in state {state!r}; reconcile before retrying",
                    request_id=request_id,
                    ref=ref,
                    detail=tail,
                )
            self._sleep(min(self._poll_interval_s, remaining))

    # ---- send ----------------------------------------------------------------------------

    def send(self, session_ref: str, text: str, request_id: str, hints: dict | None = None) -> Receipt:
        self._reap_runners()
        name, worktree = split_ref(session_ref)
        pooled = is_pool_ref(name)
        routing_events = hints.get("routing_events") if hints is not None else None
        timings = hints.get("timings_ms") if hints is not None else None

        request_key = self._key(request_id)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        record_path = self._record_path(request_key)

        existing = read_record(record_path)
        if existing is not None:
            if existing.get("text_sha256") != digest:
                raise TransportError("request_id already used with different text", code="request_mismatch")
            if existing.get("pid") is not None:
                if routing_events is not None:
                    routing_events.append(("model_route", "reused", {"pooled": pooled}, None))
                return self._receipt(request_id, existing)
            if existing.get("state") == "starting":
                started = self._wait_for_started(record_path, request_id, self._monotonic() + self._start_timeout_s)
                if routing_events is not None:
                    routing_events.append(("model_route", "reused", {"pooled": pooled}, None))
                return self._receipt(request_id, started)
            raise AmbiguousSend(
                f"previous send ended in state {existing.get('state')!r}; reconcile before retrying",
                request_id=request_id,
                ref=self._ref_from_record(existing),
                detail=format_tail(_read_log_lines(existing.get("log_path"))),
            )

        profile: AgentProfile | None = None
        active: dict | None = None
        if not pooled:
            try:
                profile, active = self._registry.gate(name)
            except TransportError as error:
                if routing_events is not None:
                    routing_events.append(("model_route", error.code, {"pooled": False}, None))
                raise
            if profile.agent_cli not in SUBPROCESS_CLIS:
                raise TransportError(f"unsupported subprocess agent CLI: {profile.agent_cli!r}", code="unsupported_target")
            if self._resolve_executable(profile) is None:
                raise TransportError(f"{self._cli_command(profile)} CLI not found on PATH", code="not_writable")

        profile, model = self._route_for_send(
            name,
            pooled,
            profile,
            active,
            hints,
            eligible=self._is_runnable_profile,
        )
        exe = self._resolve_executable(profile)
        if exe is None:
            raise TransportError(f"{self._cli_command(profile)} CLI not found on PATH", code="not_writable")

        cwd = self._resolve_cwd(worktree)
        argv = self._build_argv(exe, profile, model, cwd=cwd)
        log_path = self._log_path(request_key)
        require_still_wanted(hints)  # routing may have read quota for a long time; no record, no process yet

        initial_record = {
            "request_key": request_key,
            "text_sha256": digest,
            "argv": argv,
            "cwd": cwd,
            "state": "starting",
            "pid": None,
            "pid_started_at": None,
            "pgid": None,
            "exit_code": None,
            "log_path": str(log_path),
            "started_at": None,
            "ended_at": None,
            "profile": profile.name,
            "model": model,
        }
        write_record_atomic(record_path, initial_record)

        start_called = time.monotonic()
        deadline = self._monotonic() + self._start_timeout_s
        try:
            proc = subprocess.Popen(
                [
                    self._python_executable,
                    "-m",
                    "agent_handoff.subprocess_runner",
                    "--record",
                    str(record_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
                env=self._runner_env(),
            )
        except OSError as error:
            try:
                record_path.unlink()
            except OSError:
                pass
            raise TransportError(f"failed to start subprocess runner: {error}", code="spawn_failed") from error

        try:
            payload = self._encode_prompt(profile, text)
            written = _write_stdin_bounded(proc.stdin, payload, deadline, self._monotonic)
            remaining = deadline - self._monotonic()
            wait_limit = remaining if written == len(payload) else min(remaining, 0.1)
            if wait_limit > 0:
                try:
                    proc.wait(timeout=wait_limit)
                except subprocess.TimeoutExpired:
                    self._pending_runners.append(proc)
            elif proc.poll() is None:
                self._pending_runners.append(proc)

            if written < len(payload):
                latest = read_record(record_path) or initial_record
                msg = f"prompt cut short: wrote {written} of {len(payload)} bytes"
                tail = format_tail(_read_log_lines(latest.get("log_path")))
                detail = f"{msg}; {tail}" if tail else msg
                raise AmbiguousSend(
                    f"{msg}; reconcile before retrying",
                    request_id=request_id,
                    ref=self._ref_from_record(latest),
                    detail=detail,
                )

            started = self._wait_for_started(record_path, request_id, deadline)
        finally:
            if timings is not None:
                timings["subprocess_start_call"] = int((time.monotonic() - start_called) * 1000)
        return self._receipt(request_id, started)

    # ---- reconcile -----------------------------------------------------------------------

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        """Read-only. Record with a pid -> DELIVERED; no record -> ABSENT (proof); starting -> UNKNOWN."""
        self._reap_runners()
        record = read_record(self._record_path(self._key(request_id)))
        if record is None:
            return ReconcileResult(Presence.ABSENT, absence_is_proof=True)
        if record.get("pid") is not None:
            return ReconcileResult(Presence.DELIVERED, receipt=self._receipt(request_id, record))
        return ReconcileResult(Presence.UNKNOWN)

    # ---- completion & observation --------------------------------------------------------

    def _failed_completion(self, session_ref: str, record: dict, resolved_ref: dict) -> tuple[str, dict]:
        lines = _read_log_lines(record.get("log_path"))
        tail = format_tail(lines)
        evidence: dict = {
            "via": "subprocess_status",
            "ref": resolved_ref,
            "host_state": record.get("state") or "exited",
            "exit_code": record.get("exit_code"),
        }
        if tail:
            evidence["terminal_tail"] = tail
        cause = classify_stop(lines)
        if cause is not None and cause.get("cause") in STOP_CAUSES:
            evidence["cause"] = cause["cause"]
            evidence["reason"] = cause["excerpt"]
            self._apply_stop_cause(session_ref, resolved_ref, cause)
        else:
            evidence["reason"] = "agent exited without reporting"
        return "failed", evidence

    def completion(self, session_ref: str, request_id: str, ref: dict) -> tuple[str, dict] | None:
        """Return `running` while the recorded PID is alive (and not reused), or `failed` once exited without reporting."""
        self._reap_runners()
        record = self._load_record_for(request_id, ref)
        if record is None:
            return None
        resolved_ref = self._ref_from_record(record)
        pid = record.get("pid")
        if pid is None:
            if record.get("state") == "failed_to_start":
                return self._failed_completion(session_ref, record, resolved_ref)
            return None
        if record.get("state") == "exited" or record.get("exit_code") is not None:
            return self._failed_completion(session_ref, record, resolved_ref)
        if is_same_process_alive(pid, record.get("pid_started_at"), self._pid_probe):
            return "running", {
                "via": "subprocess_status",
                "ref": resolved_ref,
                "pid": pid,
                "host_state": "running",
            }
        # Re-read once in case the runner finished writing exit_code right as the process died.
        refreshed = self._load_record_for(request_id, ref) or record
        return self._failed_completion(session_ref, refreshed, self._ref_from_record(refreshed))

    def observe(self, ref: dict) -> dict:
        """Report whether the subprocess behind `ref` is still running or has exited."""
        self._reap_runners()
        record = self._load_record_for(None, ref)
        pid = record.get("pid") if record is not None else ref.get("pid")
        expected = record.get("pid_started_at") if record is not None else ref.get("pid_started_at")
        if record is None and pid is None:
            return {"idle": False, "state": None, "stage": None, "liveness": "unknown", "activity": "unknown", "gone": False}
        if record is not None and (record.get("state") == "exited" or record.get("exit_code") is not None):
            return {
                "idle": True,
                "state": "failed",
                "stage": "exited",
                "liveness": "exited",
                "activity": "done",
                "gone": True,
                "exit_code": record.get("exit_code"),
            }
        if pid is None:
            return {
                "idle": False,
                "state": record.get("state") if record else None,
                "stage": "starting",
                "liveness": "starting",
                "activity": "starting",
                "gone": False,
            }
        if is_same_process_alive(pid, expected, self._pid_probe):
            return {
                "idle": False,
                "state": "running",
                "stage": "running",
                "liveness": "running",
                "activity": "working",
                "gone": False,
            }
        return {
            "idle": True,
            "state": "failed",
            "stage": "exited",
            "liveness": "exited",
            "activity": "done",
            "gone": True,
            "exit_code": record.get("exit_code") if record else None,
        }

    def idle(self, ref: dict) -> bool:
        return bool(self.observe(ref)["idle"])

    def settled(self, ref: dict) -> bool:
        return bool(self.observe(ref).get("gone"))

    def read_stop_cause(self, ref: dict) -> dict | None:
        record = self._load_record_for(None, ref)
        log_path = (record.get("log_path") if record else None) or ref.get("log_path")
        return classify_stop(_read_log_lines(log_path)) if log_path else None

    def record_stop_cause(self, session_ref: str, ref: dict, found: dict) -> None:
        self._apply_stop_cause(session_ref, ref, found)

    def diagnose_stop(self, session_ref: str, ref: dict) -> dict | None:
        found = self.read_stop_cause(ref)
        if found is not None:
            self.record_stop_cause(session_ref, ref, found)
        return found

    # ---- stop ----------------------------------------------------------------------------

    def _can_signal_process_group(self, pid: int, expected: str | None, pgid: int | None) -> tuple[bool, str | None]:
        """Confirm `pid` is the recorded process and leads its own process group before signalling."""
        if not isinstance(expected, str) or not expected.strip():
            return False, "unsure_identity"
        if not is_same_process_alive(pid, expected, self._pid_probe):
            return False, "not_alive"
        if pgid is not None and int(pgid) != pid:
            return False, "pgid_mismatch"
        try:
            actual_pgid = os.getpgid(pid)
        except ProcessLookupError:
            return False, "not_alive"
        except PermissionError as error:
            raise TransportError(f"cannot inspect subprocess group for {pid}: {error}", code="stop_failed") from error
        if actual_pgid != pid:
            return False, "pgid_mismatch"
        return True, None

    def stop(self, ref: dict) -> dict:
        """Stop a running subprocess by sending SIGTERM to its process group, then SIGKILL after a grace period."""
        self._reap_runners()
        record = self._load_record_for(None, ref)
        pid = (record.get("pid") if record is not None else None) or ref.get("pid")
        expected = record.get("pid_started_at") if record is not None else ref.get("pid_started_at")
        pgid = record.get("pgid") if record is not None else None
        if pgid is None:
            pgid = ref.get("pgid")
        if pgid is None:
            pgid = pid
        if not isinstance(pid, int) or pid <= 0:
            raise TransportError("no subprocess reference to stop", code="invalid_request")

        ok, reason = self._can_signal_process_group(pid, expected, pgid)
        if not ok:
            if reason != "not_alive":
                # Never signal a process the board cannot prove it started, and never report it as stopped either:
                # the caller would record the session as released while the process may still run.
                raise TransportError(f"cannot prove pid {pid} is the board's process ({reason}); not stopped",
                                     code="stop_unsure")
            return {"signalled": False, "reason": reason}

        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return {"signalled": False, "reason": "not_alive"}
        except PermissionError as error:
            raise TransportError(f"cannot signal subprocess group {pid}: {error}", code="stop_failed") from error

        deadline = self._monotonic() + self._stop_grace_s
        while is_same_process_alive(pid, expected, self._pid_probe):
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            self._sleep(min(self._poll_interval_s, remaining))

        ok, _ = self._can_signal_process_group(pid, expected, pgid)
        if not ok:
            return {"signalled": True, "signal": "SIGTERM"}

        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            return {"signalled": True, "signal": "SIGTERM"}
        except PermissionError as error:
            raise TransportError(f"cannot kill subprocess group {pid}: {error}", code="stop_failed") from error

        kill_deadline = self._monotonic() + min(1.0, max(0.2, self._stop_grace_s))
        while is_same_process_alive(pid, expected, self._pid_probe):
            remaining = kill_deadline - self._monotonic()
            if remaining <= 0:
                break
            self._sleep(min(self._poll_interval_s, remaining))
        return {"signalled": True, "signal": "SIGKILL"}
