"""User-side HTTP client for driving the running board service (`agent-handoff board ...`).

Reads the user token directly from `<home>/service.json` and sends requests to the local HTTP API,
so coordinators never open the SQLite database directly or pass tokens on the command line.
Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone
from uuid import uuid4
from pathlib import Path
from typing import Callable, Collection
from urllib.parse import quote

from . import board_signin
from .errors import InvalidInput
from .remote_client import RemoteError, _call, _result

DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_WAIT_INTERVAL = 10.0
DEFAULT_WAIT_TIMEOUT = 1800.0
DEFAULT_QUOTA_INTERVAL = 300.0
DEFAULT_QUOTA_TIMEOUT = 21600.0
DEFAULT_MIN_FIVE_HOUR = 20.0
DEFAULT_MIN_WEEKLY = 10.0
WAIT_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "unknown_sent"})


def _read_user_token(home: Path | str) -> str:
    path = Path(home).expanduser() / board_signin.FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RemoteError(
            "missing_token",
            f"cannot read {board_signin.KEY} from {path}; start the board service first",
        ) from None
    token = data.get(board_signin.KEY) if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise RemoteError(
            "missing_token",
            f"no {board_signin.KEY} in {path}; start the board service first",
        )
    return token


def _settings(url: str | None, home: Path | str) -> tuple[str, str]:
    raw_url = (url or os.environ.get("AGENT_HANDOFF_URL") or DEFAULT_URL).strip()
    base = (raw_url or DEFAULT_URL).rstrip("/")
    token = _read_user_token(home)
    return base, token


def deterministic_event_id(action: str, path: str, body: dict, override: str | None = None) -> str:
    """Build a stable event_id from the action, path, and canonical JSON body (unless overridden)."""
    if override is not None:
        if not override.strip():
            raise InvalidInput("--event-id must not be empty")
        return override
    canonical = json.dumps({"path": path, "body": body}, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{action}\0{canonical}".encode("utf-8")).hexdigest()[:24]
    return f"board-{action}-{digest}"


def _post(
    url: str | None,
    home: Path | str,
    action: str,
    path: str,
    body: dict,
    *,
    event_id: str | None = None,
) -> dict:
    base, token = _settings(url, home)
    ev = deterministic_event_id(action, path, body, override=event_id)
    payload = {**body, "event_id": ev}
    return _result(_call("POST", base, token, path, payload, client="cli")[0])


def _get(url: str | None, home: Path | str, path: str) -> dict:
    base, token = _settings(url, home)
    return _result(_call("GET", base, token, path, client="cli")[0])


def cleanup_sessions(url: str | None, home: Path | str, *, apply: bool = False):
    """Yield each row in order, requesting one bounded service batch at a time."""
    base, token = _settings(url, home)
    after = 0
    while after is not None:
        path = f"/api/sessions/cleanup?after={after}"
        method, body = ("POST", {}) if apply else ("GET", None)
        batch = _result(_call(method, base, token, path, body, client="cli")[0])
        yield from batch["sessions"]
        after = batch["next_after"]


def create_card(
    url: str | None,
    home: Path | str,
    repo: str,
    title: str,
    *,
    event_id: str | None = None,
    open_workspace: bool = True,
) -> dict:
    repo_path = str(Path(repo).expanduser().resolve())
    body = {"repo_path": repo_path, "title": title}
    if not open_workspace:
        body["open_workspace"] = False
    return _post(url, home, "card-create", "/api/tasks", body, event_id=event_id)


def show_card(url: str | None, home: Path | str, task_id: str) -> dict:
    return _get(url, home, f"/api/tasks/{quote(task_id, safe='')}")


def set_card_closure(
    url: str | None, home: Path | str, task_id: str, action: str, *,
    note: str | None = None, event_id: str | None = None,
) -> dict:
    path = f"/api/tasks/{quote(task_id, safe='')}/{action}"
    body = {"note": note} if action == "close" else {}
    # The same card can be closed, reopened, and closed again with the same reason.
    return _post(url, home, f"card-{action}", path, body,
                 event_id=uuid4().hex if event_id is None else event_id)


def card_signals(url: str | None, home: Path | str, task_id: str) -> dict:
    return _get(url, home, f"/api/tasks/{quote(task_id, safe='')}/signals")


def list_lessons(url: str | None, home: Path | str, repo_id: str | None = None) -> dict:
    return _get(url, home, "/api/lessons" + (f"?repo={quote(repo_id, safe='')}" if repo_id else ""))


def draft_lesson(url: str | None, home: Path | str, task_id: str, summary: str, signal: str, *,
                 role: str | None = None, days: int | None = None, event_id: str | None = None) -> dict:
    body: dict = {"summary": summary, "signal": signal}
    if role is not None:
        body["role"] = role
    if days is not None:
        body["days"] = days
    return _post(url, home, "lesson-draft", f"/api/tasks/{quote(task_id, safe='')}/lessons", body,
                 event_id=uuid4().hex if event_id is None else event_id)  # a draft may return to earlier words


def decide_lesson(url: str | None, home: Path | str, lesson_id: str, action: str, *,
                  user_said: str | None = None, event_id: str | None = None) -> dict:
    body = {} if user_said is None else {"user_said": user_said}
    return _post(url, home, f"lesson-{action}", f"/api/lessons/{quote(lesson_id, safe='')}/{action}", body,
                 event_id=event_id)


def add_step(
    url: str | None,
    home: Path | str,
    task_id: str,
    title: str,
    role: str,
    acceptance: list[dict] | None = None,
    *,
    event_id: str | None = None,
) -> dict:
    path = f"/api/tasks/{quote(task_id, safe='')}/steps"
    body = {"title": title, "role": role, "acceptance": list(acceptance or [])}
    return _post(url, home, "step-add", path, body, event_id=event_id)


def done_step(
    url: str | None,
    home: Path | str,
    task_id: str,
    step_id: str,
    note: str = "",
    *,
    event_id: str | None = None,
) -> dict:
    path = f"/api/tasks/{quote(task_id, safe='')}/steps/{quote(step_id, safe='')}/done"
    return _post(url, home, "step-done", path, {"note": note}, event_id=event_id)


def _step_path(task_id: str, step_id: str, action: str) -> str:
    return f"/api/tasks/{quote(task_id, safe='')}/steps/{quote(step_id, safe='')}/{action}"


def update_step(
    url: str | None,
    home: Path | str,
    task_id: str,
    step_id: str,
    *,
    title: str | None = None,
    role: str | None = None,
    acceptance: list[dict] | None = None,
    event_id: str | None = None,
) -> dict:
    body = {key: value for key, value in (("title", title), ("role", role), ("acceptance", acceptance)) if value is not None}
    return _post(url, home, "step-update", _step_path(task_id, step_id, "update"), body, event_id=event_id)


def remove_step(
    url: str | None, home: Path | str, task_id: str, step_id: str, reason: str = "", *, event_id: str | None = None
) -> dict:
    return _post(url, home, "step-remove", _step_path(task_id, step_id, "remove"), {"reason": reason}, event_id=event_id)


def move_step(
    url: str | None, home: Path | str, task_id: str, step_id: str, direction: str, *, event_id: str | None = None
) -> dict:
    # Moving the same way twice is two real moves, so an unset event id is random, not derived from the body.
    return _post(url, home, "step-move", _step_path(task_id, step_id, "move"), {"direction": direction},
                 event_id=event_id or f"board-step-move-{uuid4().hex[:16]}")


def peer_step(url: str | None, home: Path | str, task_id: str, step_id: str, other: str | None, *,
              event_id: str | None = None) -> dict:
    # Pairing, undoing and pairing again are three real changes, so an unset event id is random.
    return _post(url, home, "step-peer", _step_path(task_id, step_id, "peer"), {"with": other},
                 event_id=event_id or f"board-step-peer-{uuid4().hex[:16]}")


def allow_peer_messages(url: str | None, home: Path | str, task_id: str, step_id: str, extra: int, *,
                        event_id: str | None = None) -> dict:
    # Allowing 2 more twice means 4 more, so an unset event id is random.
    return _post(url, home, "step-peer-allow", _step_path(task_id, step_id, "peer-allow"), {"extra": extra},
                 event_id=event_id or f"board-step-peer-allow-{uuid4().hex[:16]}")


def peer_messages(url: str | None, home: Path | str, task_id: str) -> dict:
    return _get(url, home, f"/api/tasks/{quote(task_id, safe='')}/peer-messages")


def rename_card(url: str | None, home: Path | str, task_id: str, title: str, *, event_id: str | None = None) -> dict:
    return _post(url, home, "card-rename", f"/api/tasks/{quote(task_id, safe='')}/rename", {"title": title}, event_id=event_id)


def _adapter_for_target(home: Path | str, target: str) -> str:
    from .adapters import adapter_for_profile
    from .agents import POOL_PREFIX, AgentRegistry, is_pool_ref
    from .errors import BoardError

    registry = AgentRegistry(Path(home).expanduser() / "agents.json")
    try:
        if is_pool_ref(target):
            members = registry.pool_members(target[len(POOL_PREFIX):])
            return adapter_for_profile(members[0]) if members else "orca-orchestration"
        return adapter_for_profile(registry.get(target))
    except BoardError:
        return "orca-orchestration"


def send_step(
    url: str | None,
    home: Path | str,
    task_id: str,
    step_id: str,
    target: str,
    isolation: str,
    text: str,
    *,
    tier: str | None = None,
    model: str | None = None,
    inputs: list[dict] | None = None,
    exclude: list[str] | None = None,
    event_id: str | None = None,
) -> dict:
    path = f"/api/tasks/{quote(task_id, safe='')}/dispatch"
    target_payload: dict[str, object] = {
        "adapter": _adapter_for_target(home, target),
        "session_ref": target,
        "isolation": isolation,
    }
    if tier is not None:
        target_payload["tier"] = tier
    if model is not None:
        target_payload["model"] = model
    body: dict[str, object] = {
        "step_id": step_id,
        "text": text,
        "target": target_payload,
    }
    if inputs is not None:
        body["inputs"] = inputs
    if exclude:
        body["exclude"] = exclude
    return _post(url, home, "send", path, body, event_id=event_id)


def wait_attempt(
    url: str | None,
    home: Path | str,
    attempt_id: str,
    *,
    timeout: float = DEFAULT_WAIT_TIMEOUT,
    interval: float = DEFAULT_WAIT_INTERVAL,
    seen: Collection[str] = (),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Wait until the attempt ends or needs someone. `seen` lists messages the caller already acted on: they no longer
    end the wait, and neither does an unsure send, which such a message explains (an agent at a trust prompt)."""
    if timeout < 0:
        raise InvalidInput("--timeout must be at least 0")
    if interval <= 0:
        raise InvalidInput("--interval must be greater than 0")
    base, token = _settings(url, home)
    path = f"/api/attempts/{quote(attempt_id, safe='')}"
    deadline = clock() + timeout
    while True:
        view = _result(_call("GET", base, token, path, client="cli")[0])
        state = view.get("state")
        if state in WAIT_TERMINAL_STATES and state != "unknown_sent":
            return {**view, "reason": "finished"}
        new = [message.get("message_id") for message in view.get("messages") or [] if message.get("message_id") not in seen]
        if new:
            return {**view, "reason": "needs_reply", "new_messages": new}
        if state == "unknown_sent" and not seen:
            return {**view, "reason": "finished"}
        remaining = deadline - clock()
        if remaining <= 0:
            return {**view, "reason": "timeout"}
        sleep(min(interval, remaining))


def _quota_readiness(account: dict, min_five_hour: float, min_weekly: float) -> tuple[bool, str | None]:
    if account.get("error") or not account.get("enabled", True) or not account.get("usable", True):
        return False, None

    estimates: list[tuple[datetime, str]] = []
    for group in account.get("groups") or []:
        windows = [
            (window, minimum)
            for key, minimum in (("five_hour", min_five_hour), ("weekly", min_weekly))
            if (window := group.get(key)) is not None
        ]
        if not windows:
            continue
        blocked = [
            window for window, minimum in windows
            if not (isinstance(window.get("remaining"), (int, float)) and window["remaining"] >= minimum)
        ]
        if not blocked:
            return True, None

        resets: list[tuple[datetime, str]] = []
        for window in blocked:
            reset = window.get("resets_at")
            if not isinstance(reset, str):
                break
            try:
                instant = datetime.fromisoformat(reset)
            except ValueError:
                break
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            resets.append((instant, reset))
        else:
            estimates.append(max(resets))

    return False, min(estimates)[1] if estimates else None


def quota(
    url: str | None,
    home: Path | str,
    *,
    account: str | None = None,
    wait: bool = False,
    timeout: float = DEFAULT_QUOTA_TIMEOUT,
    interval: float = DEFAULT_QUOTA_INTERVAL,
    min_five_hour: float = DEFAULT_MIN_FIVE_HOUR,
    min_weekly: float = DEFAULT_MIN_WEEKLY,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    if wait and account is None:
        raise InvalidInput("--wait requires --account")
    if not math.isfinite(timeout) or timeout < 0:
        raise InvalidInput("--timeout must be finite and at least 0")
    if not math.isfinite(interval) or interval <= 0:
        raise InvalidInput("--interval must be finite and greater than 0")
    for flag, minimum in (("--min-five-hour", min_five_hour), ("--min-weekly", min_weekly)):
        if not 0 <= minimum <= 100:
            raise InvalidInput(f"{flag} must be between 0 and 100")

    base, token = _settings(url, home)
    deadline = clock() + timeout
    while True:
        view = _result(_call("GET", base, token, "/api/quota", client="cli")[0])
        if account is None:
            return view
        accounts = view.get("accounts", [])
        selected = next((item for item in accounts if item["name"].casefold() == account.casefold()), None)
        if selected is None:
            known = ", ".join(item["name"] for item in accounts) or "none"
            raise InvalidInput(f"unknown quota account {account!r}; known names: {known}")
        if not wait:
            return {**view, "accounts": [selected]}

        ready, ready_at = _quota_readiness(selected, min_five_hour, min_weekly)
        if ready:
            return {**selected, "reason": "ready"}
        remaining = deadline - clock()
        if remaining <= 0:
            return {**selected, "reason": "timeout", "ready_at": ready_at}
        sleep(min(interval, remaining))


def withdraw_attempt(url: str | None, home: Path | str, attempt_id: str) -> dict:
    path = f"/api/attempts/{quote(attempt_id, safe='')}/abandon"
    return _post(url, home, "withdraw", path, {})

def resend_attempt(url: str | None, home: Path | str, attempt_id: str, *, event_id: str | None = None) -> dict:
    path = f"/api/attempts/{quote(attempt_id, safe='')}/resend"
    return _post(url, home, "resend", path, {}, event_id=event_id)


def reply_attempt(
    url: str | None,
    home: Path | str,
    attempt_id: str,
    message_id: str,
    text: str,
    *,
    event_id: str | None = None,
) -> dict:
    path = f"/api/attempts/{quote(attempt_id, safe='')}/reply"
    return _post(url, home, "reply", path, {"message_id": message_id, "body": text}, event_id=event_id)


def remove_worktree(
    url: str | None,
    home: Path | str,
    attempt_id: str,
    *,
    discard_ignored: bool = False,
    event_id: str | None = None,
) -> dict:
    path = f"/api/attempts/{quote(attempt_id, safe='')}/worktree/remove"
    body = {"discard_ignored": True} if discard_ignored else {}
    return _post(url, home, "worktree-remove", path, body, event_id=event_id)


def get_artifact(
    url: str | None, home: Path | str, artifact_id: str, version: int | None = None, output: str | None = None,
    *, attempt: str | None = None,
) -> dict | bytes:
    if version is not None and (type(version) is not int or version < 1):
        raise InvalidInput("--version must be a positive integer")
    if attempt is not None:
        if not isinstance(attempt, str) or not attempt.strip():
            raise InvalidInput("--attempt must not be empty")
        attempt = attempt.strip()
    if version is not None and attempt is not None:
        raise InvalidInput("give either --version or --attempt, not both")
    base, token = _settings(url, home)
    selector = version if version is not None else "latest"
    path = f"/api/artifacts/{quote(artifact_id, safe='')}/versions/{selector}/content"
    if attempt is not None:
        path += f"?attempt={quote(attempt, safe='')}"
    raw, _ = _call("GET", base, token, path, client="cli")
    if output is None:
        return raw
    target = Path(output).expanduser()
    try:
        with target.open("xb") as stream:
            stream.write(raw)
    except FileExistsError:
        raise InvalidInput(f"output file already exists: {target}") from None
    except OSError as error:
        raise InvalidInput(f"cannot write output file {target}: {error.strerror or error}") from None
    result = {"artifact_id": artifact_id, "version": selector, "path": str(target), "size_bytes": len(raw)}
    if attempt is not None:
        result["attempt_id"] = attempt
    return result


def apply_artifact(
    url: str | None,
    home: Path | str,
    artifact_id: str,
    version: int,
    *,
    event_id: str | None = None,
    check: bool = False,
) -> dict:
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise InvalidInput("--version must be a positive integer")
    path = f"/api/artifacts/{quote(artifact_id, safe='')}/versions/{version}/apply"
    return _post(url, home, "artifact-apply", path, {"check": True} if check else {}, event_id=event_id)


def accept_artifact(
    url: str | None,
    home: Path | str,
    artifact_id: str,
    version: int,
    note: str = "",
    *,
    event_id: str | None = None,
    superseded_by: str | None = None,
    user_said: str | None = None,
) -> dict:
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise InvalidInput("--version must be a positive integer")
    path = f"/api/artifacts/{quote(artifact_id, safe='')}/versions/{version}/accept"
    body: dict = {"note": note}
    if superseded_by is not None:
        body["superseded_by"] = superseded_by
    if user_said is not None:
        body["user_said"] = user_said
    return _post(url, home, "artifact-accept", path, body, event_id=event_id)


def accept_result(
    url: str | None, home: Path | str, attempt_id: str, *, note: str = "", keep_worktree: bool = False,
    event_id: str | None = None,
) -> dict:
    path = f"/api/attempts/{quote(attempt_id, safe='')}/accept-result"
    body = {"note": note, "keep_worktree": keep_worktree}
    return _post(url, home, "attempt-accept-result", path, body, event_id=event_id)


def update_check(
    url: str | None,
    home: Path | str,
    attempt_id: str,
    index: int,
    action: str,
    *,
    note: str = "",
    event_id: str | None = None,
) -> dict:
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise InvalidInput("--index must be a non-negative integer")
    if action not in ("rerun", "accept", "approve"):
        raise InvalidInput("unknown check action")
    path = f"/api/attempts/{quote(attempt_id, safe='')}/checks/{index}/{action}"
    body = {"note": note} if action in ("accept", "approve") else {}
    # The same command may act on a later check result after another run.
    event = f"board-check-{action}-{uuid4().hex}" if event_id is None else event_id
    return _post(url, home, f"check-{action}", path, body, event_id=event)
