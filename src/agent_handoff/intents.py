"""Dispatch intents and attempts, as functions over an open write transaction.

Callers (the Board facade) own the transaction; nothing here commits or nests one.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import attempt_worktrees
from .adapters import adapters_with_capability, has_capability
from .agents import AgentProfile, AgentRegistry
from .attempts import ACTIVE_STATES, DISPLAY, InvalidTransition, check_transition
from .lifecycle import READ_ONLY_ROLES
from .errors import BoardError, InvalidInput, NotFound, TransportError, VerifierNotIndependent
from .quota_hold import Hold, QuotaReading, quota_hold
from .store import host_action_pending, utc_now

CLAIM_STATE = "claimed"


class AttemptActive(BoardError):
    code = "attempt_active"


class SessionReleased(BoardError):
    code = "session_released"


class NotStalled(BoardError):
    code = "not_stalled"


class NotSupervised(BoardError):
    code = "not_supervised"


class AlreadyReplied(BoardError):
    code = "already_replied"


class IntentNotResendable(BoardError):
    code = "intent_not_resendable"


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def latest_decision_revision(conn: sqlite3.Connection, task_id: str) -> int | None:
    row = conn.execute("SELECT MAX(revision) AS r FROM decisions WHERE task_id = ?", (task_id,)).fetchone()
    return row["r"]


def superseding_decision_revision(
    conn: sqlite3.Connection, task_id: str, step_id: str, revision: int,
) -> int | None:
    # Old cards lack scope markers. A dispatch event identifies the original
    # owning step even when other intents explicitly reference the same revision.
    # The saved decision on a legacy user step can also identify its scope.
    row = conn.execute(
        """
        SELECT d.revision FROM decisions d
        LEFT JOIN settings scope ON scope.key = 'decision_step:' || d.task_id || ':' || d.revision
        WHERE d.task_id = ? AND d.revision > ?
          AND COALESCE(
              scope.value,
              (SELECT i.step_id FROM events e
               JOIN dispatch_intents i ON i.intent_key = json_extract(e.result_json, '$.intent_key')
               WHERE e.kind = 'decision.dispatch'
                 AND i.task_id = d.task_id AND i.decision_revision = d.revision),
              (SELECT s.step_id FROM steps s
               JOIN settings done ON done.key = 'step_done:' || s.step_id
               WHERE s.task_id = d.task_id
                 AND json_extract(done.value, '$.decision_revision') = d.revision),
              ''
          ) IN ('', ?)
        ORDER BY d.revision DESC LIMIT 1
        """,
        (task_id, revision, step_id),
    ).fetchone()
    return row["revision"] if row else None


def record_decision(
    conn: sqlite3.Connection, task_id: str, text: str, created_by: str, *, step_id: str | None = None,
) -> dict:
    if not text.strip():
        raise InvalidInput("decision text must not be empty")
    revision = (latest_decision_revision(conn, task_id) or 0) + 1
    now = utc_now()
    conn.execute(
        "INSERT INTO decisions (task_id, revision, text, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, revision, text.strip(), created_by, now),
    )
    # An empty value marks a card-wide decision. A missing key denotes legacy data.
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
        (f"decision_step:{task_id}:{revision}", step_id or "", now),
    )
    return {"task_id": task_id, "revision": revision}


_MODEL_LOCK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")


def _validate_inputs(
    conn: sqlite3.Connection, task_id: str, inputs: list[dict], *, preserve_order: bool = False,
) -> list[dict]:
    clean: list[dict] = []
    for ref in inputs:
        if "artifact_id" in ref:
            row = conn.execute(
                "SELECT 1 FROM artifact_versions v JOIN artifacts a ON a.artifact_id = v.artifact_id"
                " WHERE a.task_id = ? AND v.artifact_id = ? AND v.version = ?",
                (task_id, ref["artifact_id"], ref.get("version")),
            ).fetchone()
            if row is None:
                raise InvalidInput(f"artifact version not found on this task: {ref}")
            clean.append({"artifact_id": ref["artifact_id"], "version": int(ref["version"])})
        elif "artifact_name" in ref:
            clean.append({"artifact_name": str(ref["artifact_name"])})
        else:
            raise InvalidInput("each input needs 'artifact_id'+'version' or 'artifact_name'")
    return clean if preserve_order else sorted(clean, key=_canonical)


def _clean_target(target: dict) -> dict:
    clean = {"adapter": target["adapter"], "session_ref": target["session_ref"]}
    expect = target.get("expect")
    if expect:
        if not isinstance(expect, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in expect.items()):
            raise InvalidInput("target 'expect' must map text keys to text values")
        clean["expect"] = dict(sorted(expect.items()))
    tier = target.get("tier")
    if tier is not None:
        if tier not in ("auto", "strong", "balanced", "fast"):
            raise InvalidInput("target 'tier' must be auto, strong, balanced or fast")
        clean["tier"] = tier  # the model tier the user asked for; a transport that routes models reads it
    model = target.get("model")
    if model is not None:
        if tier is None or not isinstance(model, str) or not _MODEL_LOCK.match(model):
            raise InvalidInput("target 'model' must be a model id or family, for an agent that lists models by tier")
        clean["model"] = model  # the only model or family this send may use; part of the intent, so a resend keeps it
    if target.get("exclude"):
        clean["exclude"] = target["exclude"]
    return clean


def _require_independent_verifier(conn: sqlite3.Connection, task_id: str, step_id: str, target: dict) -> None:
    """A verifier session must never be a session that worked on the card, in either order (principle 5)."""
    role = conn.execute("SELECT role FROM steps WHERE step_id = ?", (step_id,)).fetchone()["role"]
    # Verifier steps may not reuse a worker's session; worker steps may not reuse a verifier's session.
    other_side = "s.role != 'verifier'" if role == "verifier" else "s.role = 'verifier'"
    for row in conn.execute(
        "SELECT i.input_json FROM dispatch_intents i JOIN steps s ON s.step_id = i.step_id"
        f" WHERE i.task_id = ? AND {other_side}",
        (task_id,),
    ):
        used = json.loads(row["input_json"])["target"]
        if used["adapter"] == target["adapter"] and used["session_ref"] == target["session_ref"]:
            raise VerifierNotIndependent(
                "a session that verified this card cannot also do its work, and the other way round"
            )


def create_intent(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    step_id: str,
    decision_revision: int | None,
    inputs: list[dict],
    target: dict,
    producer_intent: str | None,
    created_by: str,
    role_brief: dict | None = None,
    inherit_producer_inputs: bool = False,
) -> dict:
    """Create an intent, or return the existing one when the same bundle was already submitted.

    `role_brief` ({'role','sha256','text'}) is pinned: its hash joins the declared bundle, and the text is
    copied into `role_briefs`, so the exact brief a session received can always be shown again.
    """
    step = conn.execute("SELECT task_id FROM steps WHERE step_id = ?", (step_id,)).fetchone()
    if step is None or step["task_id"] != task_id:
        raise NotFound(f"step {step_id} does not belong to task {task_id}")
    require_open_task(conn, task_id)
    if decision_revision is not None:
        known = conn.execute(
            "SELECT 1 FROM decisions WHERE task_id = ? AND revision = ?", (task_id, decision_revision)
        ).fetchone()
        if known is None:
            raise InvalidInput(f"decision revision {decision_revision} does not exist on {task_id}")
    if not target.get("adapter") or not target.get("session_ref"):
        raise InvalidInput("target needs 'adapter' and 'session_ref'")
    _require_independent_verifier(conn, task_id, step_id, target)
    if producer_intent is not None:
        producer_row = conn.execute(
            "SELECT task_id FROM dispatch_intents WHERE intent_key = ?", (producer_intent,)
        ).fetchone()
        if producer_row is None:
            raise NotFound(f"producer intent {producer_intent} not found")
        if producer_row["task_id"] != task_id:
            raise InvalidInput("the producer intent belongs to a different card")

    bundle = {
        "task_id": task_id,
        "step_id": step_id,
        "decision_revision": decision_revision,
        "inputs": _validate_inputs(
            conn, task_id, inputs, preserve_order=target["session_ref"].partition("@")[2].startswith("isolated-diff:"),
        ),
        "target": _clean_target(target),
        "producer_intent": producer_intent,
    }
    if inherit_producer_inputs:
        if producer_intent is None:
            raise InvalidInput("inherit_producer_inputs needs a producer_intent")
        bundle["inherit_producer_inputs"] = True
    if role_brief is not None:
        bundle["role_brief_sha256"] = role_brief["sha256"]
        conn.execute(
            "INSERT OR IGNORE INTO role_briefs (sha256, role, text, created_at) VALUES (?, ?, ?, ?)",
            (role_brief["sha256"], role_brief["role"], role_brief["text"], utc_now()),
        )
    canonical = _canonical(bundle)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    intent_key = f"I-{digest[:16]}"

    existing = conn.execute("SELECT 1 FROM dispatch_intents WHERE intent_key = ?", (intent_key,)).fetchone()
    if existing is None:
        now = utc_now()
        conn.execute(
            "INSERT INTO dispatch_intents (intent_key, task_id, step_id, decision_revision, input_json, input_hash,"
            " status, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
            (intent_key, task_id, step_id, decision_revision, canonical, digest, created_by, now, now),
        )
        try_release(conn, intent_key)
    return {"intent_key": intent_key, "created": existing is None}


def latest_step_attempt(conn: sqlite3.Connection, step_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT a.attempt_id, a.state, i.status AS intent_status, i.intent_key FROM attempts a"
        " JOIN dispatch_intents i ON i.intent_key = a.intent_key JOIN steps s ON s.step_id = i.step_id"
        " WHERE i.step_id = ? AND s.voided_at IS NULL ORDER BY a.seq DESC LIMIT 1",
        (step_id,),
    ).fetchone()


def task_closure(conn: sqlite3.Connection, task_id: str) -> dict | None:
    saved = _setting(conn, f"task_closed:{task_id}")
    return json.loads(saved) if saved else None


def require_open_task(conn: sqlite3.Connection, task_id: str) -> None:
    if task_closure(conn, task_id):
        raise InvalidInput(f"card {task_id} is closed: reopen it first")


def result_acceptance(conn: sqlite3.Connection, attempt_id: str) -> dict | None:
    saved = _setting(conn, f"result_accepted:{attempt_id}")
    return json.loads(saved) if saved else None


def try_release(conn: sqlite3.Connection, intent_key: str) -> bool:
    """Release a waiting intent when its inputs exist and its producer has a usable result. Enqueues one attempt."""
    intent = conn.execute("SELECT * FROM dispatch_intents WHERE intent_key = ?", (intent_key,)).fetchone()
    if intent is None or intent["status"] != "waiting" or task_closure(conn, intent["task_id"]):
        return False
    bundle = json.loads(intent["input_json"])

    producer = bundle["producer_intent"]
    if producer is not None:
        latest = conn.execute(
            "SELECT a.attempt_id, a.state, i.step_id FROM attempts a JOIN dispatch_intents i"
            " ON i.intent_key = a.intent_key WHERE i.intent_key = ? ORDER BY a.number DESC LIMIT 1", (producer,)
        ).fetchone()
        if latest is None:
            return False
        if latest["state"] != "succeeded":
            current = latest_step_attempt(conn, latest["step_id"])
            if (current is None or current["attempt_id"] != latest["attempt_id"]
                    or not result_acceptance(conn, latest["attempt_id"])):
                return False

    resolved: list[dict] = []
    for ref in bundle["inputs"]:
        if "artifact_id" in ref:
            resolved.append(ref)
            continue
        row = conn.execute(
            "SELECT v.artifact_id, MAX(v.version) AS version FROM artifacts a JOIN artifact_versions v"
            " ON v.artifact_id = a.artifact_id WHERE a.task_id = ? AND a.name = ? GROUP BY v.artifact_id",
            (intent["task_id"], ref["artifact_name"]),
        ).fetchone()
        if row is None or row["artifact_id"] is None:
            return False
        resolved.append({"artifact_id": row["artifact_id"], "version": row["version"]})

    if bundle.get("inherit_producer_inputs") and producer is not None:
        # A verifier needs what the producer was given as well as what it produced (for example a baseline).
        row = conn.execute("SELECT resolved_json FROM dispatch_intents WHERE intent_key = ?", (producer,)).fetchone()
        for ref in json.loads(row["resolved_json"] or "[]") if row else []:
            if ref not in resolved:
                resolved.append(ref)

    now = utc_now()
    changed = conn.execute(
        "UPDATE dispatch_intents SET status = 'ready', resolved_json = ?, updated_at = ?"
        " WHERE intent_key = ? AND status = 'waiting'",
        (_canonical(resolved), now, intent_key),
    ).rowcount
    if changed != 1:
        return False
    enqueue_attempt(conn, intent_key, created_by="board")
    return True


def release_waiting_for_task(conn: sqlite3.Connection, task_id: str) -> int:
    keys = [r["intent_key"] for r in conn.execute(
        "SELECT intent_key FROM dispatch_intents WHERE task_id = ? AND status = 'waiting'", (task_id,)
    )]
    return sum(1 for key in keys if try_release(conn, key))


def enqueue_attempt(conn: sqlite3.Connection, intent_key: str, created_by: str) -> str:
    number = conn.execute(
        "SELECT COALESCE(MAX(number), 0) + 1 AS n FROM attempts WHERE intent_key = ?", (intent_key,)
    ).fetchone()["n"]
    now = utc_now()
    cursor = conn.execute(
        "INSERT INTO attempts (attempt_id, intent_key, number, state, request_id, created_by, created_at, updated_at)"
        " VALUES ('', ?, ?, 'queued', '', ?, ?, ?)",
        (intent_key, number, created_by, now, now),
    )
    attempt_id = f"AT-{cursor.lastrowid}"
    conn.execute(
        "UPDATE attempts SET attempt_id = ?, request_id = ? WHERE seq = ?",
        (attempt_id, f"req-{attempt_id}", cursor.lastrowid),
    )
    _log(conn, attempt_id, None, "queued", {"number": number, "created_by": created_by})
    return attempt_id


def _log(conn: sqlite3.Connection, attempt_id: str, from_state: str | None, to_state: str, evidence: dict) -> None:
    seq = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM attempt_events WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()["n"]
    conn.execute(
        "INSERT INTO attempt_events (attempt_id, seq, from_state, to_state, evidence_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (attempt_id, seq, from_state, to_state, _canonical(evidence), utc_now()),
    )


def transition(conn: sqlite3.Connection, attempt_id: str, to_state: str, evidence: dict) -> None:
    """Compare-and-swap state change. The WHERE clause on the current state makes a stale writer a no-op error."""
    row = conn.execute("SELECT state FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if row is None:
        raise NotFound(f"attempt {attempt_id} not found")
    current = row["state"]
    check_transition(current, to_state)
    clear_claim = to_state == "queued"
    changed = conn.execute(
        "UPDATE attempts SET state = ?, updated_at = ?,"
        " claimed_by = CASE WHEN ? THEN NULL ELSE claimed_by END,"
        " claimed_at = CASE WHEN ? THEN NULL ELSE claimed_at END"
        " WHERE attempt_id = ? AND state = ?",
        (to_state, utc_now(), clear_claim, clear_claim, attempt_id, current),
    ).rowcount
    if changed != 1:
        raise InvalidTransition(f"attempt {attempt_id} changed concurrently")
    if current == "queued":
        _delete_setting(conn, f"held:{attempt_id}")
        _delete_setting(conn, f"quota_busy:{attempt_id}")
    _log(conn, attempt_id, current, to_state, evidence)


def _setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _save_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
        " WHERE settings.value != excluded.value",
        (key, value, utc_now()),
    )


def _delete_setting(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM settings WHERE key = ?", (key,))


# The part after @ selects a worktree. All worktrees for one profile share its queue.
def _profile_attempts_sql(name: str) -> tuple[str, tuple[str, ...]]:
    adapters = adapters_with_capability("profiles")
    if not adapters:
        return " FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key WHERE 0", ()
    placeholders = ", ".join("?" for _ in adapters)
    sql = (
        " FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        f" WHERE json_extract(i.input_json, '$.target.adapter') IN ({placeholders})"
        " AND (json_extract(i.input_json, '$.target.session_ref') = ?"
        " OR instr(json_extract(i.input_json, '$.target.session_ref'), ?) = 1)"
    )
    return sql, (*adapters, name, f"{name}@")


def _profile_pause(
    conn: sqlite3.Connection, registry: AgentRegistry, profile: AgentProfile, now: datetime,
) -> tuple[AgentProfile | None, Hold | None, str | None]:
    """Return the usable profile, any pause, and any new failure to acknowledge."""
    name = profile.name
    ack = _setting(conn, f"hold_ack:{name}")
    pause = None
    try:
        registry.usable_model(name, now=now)
    except TransportError as error:
        if error.code in ("agent_disabled", "agent_expired", "unknown_agent"):
            return None, None, None
        auto_paused = ack and profile.blocks.get("*", {}).get("cause") == "failed"
        pause = Hold("previous_failed" if auto_paused else "paused")

    clause, params = _profile_attempts_sql(name)
    ended = conn.execute(
        "SELECT a.attempt_id, a.state" + clause
        + " AND a.state IN ('succeeded', 'failed', 'cancelled')"
        " AND NOT EXISTS (SELECT 1 FROM settings WHERE key = 'result_accepted:' || a.attempt_id)"
        " ORDER BY a.updated_at DESC,"
        " (SELECT MAX(e.rowid) FROM attempt_events e WHERE e.attempt_id = a.attempt_id AND e.to_state = a.state)"
        " DESC LIMIT 1",
        params,
    ).fetchone()
    failure = ended["attempt_id"] if ended and ended["state"] == "failed" and ended["attempt_id"] != ack else None
    if failure is not None:
        event = conn.execute(
            "SELECT evidence_json FROM attempt_events WHERE attempt_id = ? ORDER BY seq DESC LIMIT 1",
            (failure,),
        ).fetchone()
        try:
            evidence = json.loads(event["evidence_json"]) if event is not None else None
        except ValueError:
            evidence = None  # unreadable evidence proves nothing: keep the pause
        if isinstance(evidence, dict) and evidence.get("delivered") == "no":
            failure = None
    return profile, pause or (Hold("previous_failed") if failure is not None else None), failure


def _queue_hold(conn: sqlite3.Connection, profile: AgentProfile, now: datetime) -> Hold | None:
    name = profile.name
    clause, params = _profile_attempts_sql(name)
    active = conn.execute(
        "SELECT COUNT(*)" + clause + " AND a.state IN ('claimed', 'accepted', 'running', 'unknown_sent')",
        params,
    ).fetchone()[0]
    if active >= profile.max_active:
        return Hold("busy")

    saved = _setting(conn, f"hold_quota:{name}")
    if saved:
        entry = json.loads(saved)
        if now < datetime.fromisoformat(entry["retry_at"]):
            until = datetime.fromisoformat(entry["until"]) if entry["until"] else None
            return Hold(entry["reason"], until)
    return None


# An attempt put back because attempts still running on its quota group would leave too little room (F24). It is
# not claimed again until one of the attempts it waits on ends, or a collect pass releases every such wait.
QUOTA_BUSY = "quota_busy"
IN_FLIGHT_STATES = ("claimed", "accepted", "running")


def wait_for_quota(conn: sqlite3.Connection, attempt_id: str, evidence: dict, waiting_on: list[str]) -> None:
    """Put a claimed attempt that sent nothing back in the queue, held until room may have come back."""
    transition(conn, attempt_id, "queued", evidence)
    _save_setting(conn, f"quota_busy:{attempt_id}", json.dumps({"waiting_on": sorted(set(waiting_on))}))
    _save_setting(conn, f"held:{attempt_id}", json.dumps(Hold(QUOTA_BUSY).view()))


def _quota_busy(conn: sqlite3.Connection, attempt_id: str) -> bool:
    """True while every attempt this one waits on still runs. The wait ends (and is forgotten) when one of them ends."""
    saved = _setting(conn, f"quota_busy:{attempt_id}")
    if saved is None:
        return False
    try:
        waiting_on = sorted(set(json.loads(saved).get("waiting_on") or []))
    except (ValueError, AttributeError, TypeError):
        waiting_on = []
    if not waiting_on:
        return True  # nothing named to wait on: the next collect pass releases it
    marks = ", ".join("?" for _ in waiting_on)
    running = conn.execute(
        f"SELECT COUNT(*) FROM attempts WHERE attempt_id IN ({marks})"
        " AND state IN ('claimed', 'accepted', 'running', 'unknown_sent')",
        waiting_on,
    ).fetchone()[0]
    if running == len(waiting_on):
        return True
    _delete_setting(conn, f"quota_busy:{attempt_id}")
    return False


QUOTA_BUSY_RETRY_SECONDS = 120  # a wait no attempt has ended yet is retried this long after it began, not each pass


def release_quota_waits(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Let attempts that have waited at least QUOTA_BUSY_RETRY_SECONDS try again, even if what they wait on still
    runs (its spend may have been less than expected). Retrying on every 15 s collect pass would re-read the quota
    and log two events each time."""
    prefix = "quota_busy:"
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(seconds=QUOTA_BUSY_RETRY_SECONDS)).isoformat(
        timespec="seconds")
    return conn.execute(
        "DELETE FROM settings WHERE substr(key, 1, ?) = ? AND updated_at <= ?", (len(prefix), prefix, cutoff)
    ).rowcount


def in_flight_choices(conn: sqlite3.Connection, exclude: str | None = None) -> list[tuple[str, dict]]:
    """(attempt id, model choice) of every attempt in flight whose model the board chose, oldest first."""
    rows = conn.execute(
        "SELECT a.attempt_id, json_extract(e.evidence_json, '$.model_choice') AS choice"
        " FROM attempts a JOIN attempt_events e ON e.attempt_id = a.attempt_id"
        f" WHERE a.state IN ({', '.join('?' for _ in IN_FLIGHT_STATES)})"
        " AND json_extract(e.evidence_json, '$.model_choice') IS NOT NULL ORDER BY a.seq, e.seq",
        IN_FLIGHT_STATES,
    ).fetchall()
    found: dict[str, dict] = {}
    for row in rows:
        if row["attempt_id"] == exclude or row["attempt_id"] in found:
            continue  # the first recorded choice is the attempt's choice, as in the attempt view
        try:
            choice = json.loads(row["choice"])
        except (TypeError, ValueError):
            continue
        if isinstance(choice, dict):
            found[row["attempt_id"]] = choice
    return list(found.items())


def spend_samples(conn: sqlite3.Connection) -> list[tuple[str, dict, dict]]:
    """(group, reading before, reading after) of finished attempts that have both readings, oldest first."""
    rows = conn.execute(
        "SELECT a.attempt_id, json_extract(e.evidence_json, '$.model_choice') AS choice, s.value AS after"
        " FROM attempts a JOIN attempt_events e ON e.attempt_id = a.attempt_id"
        " JOIN settings s ON s.key = 'quota:' || a.attempt_id"
        " WHERE a.state IN ('succeeded', 'failed', 'cancelled')"
        " AND json_extract(e.evidence_json, '$.model_choice.quota_before') IS NOT NULL ORDER BY a.seq, e.seq"
    ).fetchall()
    samples, seen = [], set()
    for row in rows:
        if row["attempt_id"] in seen:
            continue
        seen.add(row["attempt_id"])
        try:
            choice, after = json.loads(row["choice"]), json.loads(row["after"])
        except (TypeError, ValueError):
            continue
        if not isinstance(choice, dict) or not isinstance(after, dict) or after.get("unreadable"):
            continue
        if after.get("group") is not None and after.get("group") != choice.get("group"):
            continue  # the reading after is of another group: the two cannot be compared
        samples.append((choice.get("group"), choice.get("quota_before"), after))
    return samples


def _queued_attempts(conn: sqlite3.Connection):
    return conn.execute(
        "SELECT a.attempt_id, json_extract(i.input_json, '$.target.adapter') AS adapter,"
        " json_extract(i.input_json, '$.target.session_ref') AS session_ref"
        " FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " WHERE a.state = 'queued' ORDER BY a.seq"
    )


def _accepted_profile_pause(conn: sqlite3.Connection, profile: AgentProfile) -> bool:
    ack = _setting(conn, f"hold_ack:{profile.name}")
    return (profile.blocks.get("*", {}).get("cause") == "failed"
            and ack is not None and result_acceptance(conn, ack) is not None)


def lift_accepted_failure_block(conn: sqlite3.Connection, registry: AgentRegistry, attempt: dict) -> str | None:
    target = attempt["target"]
    if not has_capability(target["adapter"], "profiles"):
        return None
    name = target["session_ref"].partition("@")[0]
    if _setting(conn, f"hold_ack:{name}") != attempt["attempt_id"]:
        return None
    try:
        profile = registry.get(name)
        if profile.blocks.get("*", {}).get("cause") == "failed":
            registry.clear_blocked(name, model="*", cause="failed")
            return name
    except NotFound:
        pass  # The profile may have been removed.
    return None


def quota_read_needed(conn: sqlite3.Connection, registry: AgentRegistry, now: datetime) -> bool:
    profiles = {profile.name: profile for profile in registry.list() if profile.hold_for_quota}
    seen = set()
    for row in _queued_attempts(conn):
        if not has_capability(row["adapter"], "profiles"):
            return False
        name = row["session_ref"].partition("@")[0]
        if name in seen:
            continue
        seen.add(name)
        profile = profiles.get(name)
        if profile is None:
            return False
        if _accepted_profile_pause(conn, profile):
            if _queue_hold(conn, profile, now) is None:
                return True
            continue
        profile, paused, _ = _profile_pause(conn, registry, profile, now)
        if paused is None:
            if profile is None:
                return False
            if _queue_hold(conn, profile, now) is None:
                return True
    return False


def claim_next(
    conn: sqlite3.Connection, worker_id: str, registry: AgentRegistry,
    reading: QuotaReading | None = None, now: datetime | None = None,
) -> dict | None:
    """Check capacity and claim the oldest eligible attempt inside the same write transaction."""
    moment = now or datetime.now(timezone.utc)
    pauses = {}
    for registered in registry.list():
        if not registered.hold_for_quota:
            continue
        name = registered.name
        if _accepted_profile_pause(conn, registered):
            registry.clear_blocked(name, model="*", cause="failed")
            registered = registry.get(name)
        profile, paused, failure = _profile_pause(conn, registry, registered, moment)
        if failure is not None:
            if paused.reason == "previous_failed":
                registry.block(name, "failed", when=moment)
            else:
                _delete_setting(conn, f"hold_quota:{name}")
            _save_setting(conn, f"hold_ack:{name}", failure)
        pauses[name] = (profile, paused)

    decisions: dict[str, Hold | None] = {}
    for row in _queued_attempts(conn):
        attempt_id = row["attempt_id"]
        if _quota_busy(conn, attempt_id):
            _save_setting(conn, f"held:{attempt_id}", json.dumps(Hold(QUOTA_BUSY).view()))
            continue
        held = None
        if has_capability(row["adapter"], "profiles"):
            name = row["session_ref"].partition("@")[0]
            if name not in decisions:
                profile, held = pauses.get(name, (None, None))
                if profile is not None and held is None:
                    held = _queue_hold(conn, profile, moment)
                if profile is not None and held is None:
                    held = quota_hold(profile, reading.snapshot if reading else None)
                    key = f"hold_quota:{name}"
                    if reading and held:
                        entry = {**held.view(), "retry_at": held.retry_at(reading.read_at).isoformat()}
                        _save_setting(conn, key, json.dumps(entry))
                    elif held is None:
                        _delete_setting(conn, key)
                decisions[name] = held
            held = decisions[name]
        if held is None:
            return _claim(conn, worker_id, attempt_id)
        _save_setting(conn, f"held:{attempt_id}", json.dumps(held.view()))
    return None


def _claim(conn: sqlite3.Connection, worker_id: str, attempt_id: str) -> dict | None:
    now = utc_now()
    changed = conn.execute(
        "UPDATE attempts SET state = 'claimed', claimed_by = ?, claimed_at = ?, updated_at = ?"
        " WHERE attempt_id = ? AND state = 'queued'",
        (worker_id, now, now, attempt_id),
    ).rowcount
    if changed != 1:
        return None
    _delete_setting(conn, f"held:{attempt_id}")
    _log(conn, attempt_id, "queued", CLAIM_STATE, {"worker": worker_id})
    return attempt_view(conn, attempt_id)


def latest_intent_attempt(conn: sqlite3.Connection, intent_key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT attempt_id, state FROM attempts WHERE intent_key = ? ORDER BY number DESC LIMIT 1", (intent_key,)
    ).fetchone()


def resend(conn: sqlite3.Connection, intent_key: str, created_by: str, confirm_unknown: bool = False,
           *, from_attempt: str | None = None) -> dict:
    """User-initiated new attempt with its own history. Never automatic, never while one is live."""
    intent = conn.execute("SELECT * FROM dispatch_intents WHERE intent_key = ?", (intent_key,)).fetchone()
    if intent is None:
        raise NotFound(f"intent {intent_key} not found")
    require_open_task(conn, intent["task_id"])
    if intent["status"] in ("stale", "cancelled", "waiting"):
        raise IntentNotResendable(f"intent is {intent['status']}; create a new intent from the current inputs")
    latest = latest_intent_attempt(conn, intent_key)
    if from_attempt is not None and (latest is None or latest["attempt_id"] != from_attempt):
        raise IntentNotResendable(f"attempt {from_attempt} is no longer the latest attempt for this intent")
    if latest is not None and latest["state"] in ACTIVE_STATES:
        if latest["state"] == "unknown_sent" and confirm_unknown:
            transition(
                conn, latest["attempt_id"], "cancelled",
                {"reason": "superseded_by_user", "delivery": "unknown", "by": created_by},
            )
        else:
            raise AttemptActive(f"attempt {latest['attempt_id']} is {latest['state']}")
    elif latest is not None and latest["state"] == "succeeded":
        raise IntentNotResendable("the latest attempt already succeeded")
    if intent["status"] == "blocked":
        conn.execute(
            "UPDATE dispatch_intents SET status = 'ready', status_reason = NULL, updated_at = ? WHERE intent_key = ?",
            (utc_now(), intent_key),
        )
    attempt_id = enqueue_attempt(conn, intent_key, created_by=created_by)
    return {"attempt_id": attempt_id, "intent_key": intent_key}


def attempt_artifacts(conn: sqlite3.Connection, attempt_id: str) -> list[dict]:
    """Artifacts submitted by `attempt_id`, returning each artifact's latest version from that attempt."""
    rows = conn.execute(
        "SELECT a.artifact_id, a.name, a.kind, v.version, v.created_at"
        " FROM artifact_versions v JOIN artifacts a ON a.artifact_id = v.artifact_id"
        " WHERE v.attempt_id = ?"
        "   AND v.version = (SELECT MAX(v2.version) FROM artifact_versions v2"
        "                    WHERE v2.artifact_id = v.artifact_id AND v2.attempt_id = ?)"
        " ORDER BY a.seq",
        (attempt_id, attempt_id),
    ).fetchall()
    return [
        {
            "artifact_id": r["artifact_id"],
            "name": r["name"],
            "kind": r["kind"],
            "version": r["version"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def attempt_view(conn: sqlite3.Connection, attempt_id: str) -> dict:
    row = conn.execute(
        "SELECT a.*, i.task_id, i.step_id, i.decision_revision, i.status AS intent_status, i.input_json,"
        " i.resolved_json FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " WHERE a.attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"attempt {attempt_id} not found")
    bundle = json.loads(row["input_json"])
    events = [
        {
            "from": e["from_state"],
            "to": e["to_state"],
            "evidence": json.loads(e["evidence_json"]),
            "at": e["created_at"],
        }
        for e in conn.execute("SELECT * FROM attempt_events WHERE attempt_id = ? ORDER BY seq", (attempt_id,))
    ]
    display = DISPLAY[row["state"]]
    latest = latest_step_attempt(conn, row["step_id"]) if row["state"] == "failed" else None
    current_failure = latest is not None and latest["attempt_id"] == attempt_id
    acceptance = result_acceptance(conn, attempt_id) if row["state"] == "failed" else None
    accepted = acceptance if current_failure else None
    session = session_info(conn, attempt_id, events, row["state"], bool(accepted))
    worktree = worktree_info(conn, attempt_id, row["state"])
    stalled = stall_info(conn, attempt_id, row["state"])
    held = _setting(conn, f"held:{attempt_id}") if row["state"] == "queued" else None
    try:  # the reading taken once the attempt ended, if any
        quota_after = json.loads(_setting(conn, f"quota:{attempt_id}") or "null")
    except ValueError:
        quota_after = None
    messages = inbox_info(conn, attempt_id, row["state"])
    peer = None
    if row["state"] in ACTIVE_STATES:
        from .peers import wait_state  # peers builds on this module

        peer = wait_state(conn, attempt_id, row["step_id"])
        if peer is not None and peer["status"] != "stuck":  # a pause here is normal: the peer will wake the agent
            messages = [message for message in messages if not is_pause(message)]
            stalled = None
    checks = check_info(conn, attempt_id, row["step_id"], row["state"], bool(acceptance))
    label, primary_action = display.label, display.primary_action
    if row["state"] == "unknown_sent" and blocked_screen(messages):
        label, primary_action = "Needs you in its terminal", None  # sending again would stop at the same screen
    return {
        "attempt_id": row["attempt_id"],
        "intent_key": row["intent_key"],
        "number": row["number"],
        "state": row["state"],
        "label": "Failed, result accepted" if accepted else label,
        "result_accepted": accepted,
        "quota_after": quota_after,
        "actual_model": _setting(conn, f"model:{attempt_id}") or None,
        "can_accept_result": current_failure and accepted is None,
        "primary_action": primary_action,
        "can_resend": display.can_resend,
        "request_id": row["request_id"],
        "claimed_by": row["claimed_by"],
        "claimed_at": row["claimed_at"],
        "task_id": row["task_id"],
        "step_id": row["step_id"],
        "decision_revision": row["decision_revision"],
        "intent_status": row["intent_status"],
        "target": bundle["target"],
        "role_brief_sha256": bundle.get("role_brief_sha256"),
        "resolved_inputs": json.loads(row["resolved_json"]) if row["resolved_json"] else [],
        "events": events,
        "session": session,
        "worktree": worktree,
        "stalled": stalled,
        "held": json.loads(held) if held else None,
        "messages": messages,
        "peer": peer,
        "artifacts": attempt_artifacts(conn, attempt_id),
        "model_choice": _model_choice(events),
        "checks": checks,
    }


def check_working_copy(conn: sqlite3.Connection, attempt_id: str) -> str | None:
    row = attempt_worktrees.get(conn, attempt_id)
    if (row is not None and row["state"] != "removed"
            and not host_action_pending(conn, "worktree", attempt_id) and Path(row["path"]).is_dir()):
        return row["path"]
    return None


def check_info(conn: sqlite3.Connection, attempt_id: str, step_id: str, attempt_state: str,
               result_accepted: bool = False) -> list[dict]:
    """One entry per acceptance criterion of the step, saying whether the program has checked it.

    status: human (a person judges it), approved (a person judged it and said it holds),
    unchecked (marked machine but with no command, so nothing checks it),
    waiting (the attempt has not succeeded yet), skipped (the user accepted the result), pending (ready to run),
    passed, failed, or accepted."""
    row = conn.execute("SELECT acceptance_json FROM steps WHERE step_id = ?", (step_id,)).fetchone()
    items = json.loads(row["acceptance_json"]) if row else []
    out = []
    runs_in = None
    for index, item in enumerate(items):
        entry = {"text": item["text"], "check": item["check"]}
        if item["check"] == "human":
            entry["status"] = "human"
            mark = conn.execute("SELECT value FROM settings WHERE key = ?", (f"check:{attempt_id}:{index}",)).fetchone()
            approved = json.loads(mark["value"]).get("approved") if mark is not None else None
            if approved:
                entry.update(status="approved", approved=approved)
        elif not item.get("run"):
            entry["status"] = "unchecked"
        else:
            entry["run"] = item["run"]
            mark = conn.execute("SELECT value FROM settings WHERE key = ?", (f"check:{attempt_id}:{index}",)).fetchone()
            if mark is not None:
                result = json.loads(mark["value"])
                entry.update(exit=result["exit"], seconds=result.get("seconds"), timed_out=result.get("timed_out", False),
                             tail=result.get("tail", ""))
                entry["status"] = "passed" if result["exit"] == 0 and not result.get("timed_out") else "failed"
                if "accepted" in result:
                    entry.update(status="accepted", accepted=result["accepted"])
            elif result_accepted:
                entry["status"] = "skipped"
            else:
                entry["status"] = "pending" if attempt_state == "succeeded" else "waiting"
                if entry["status"] == "pending":
                    runs_in = runs_in or ("working copy" if check_working_copy(conn, attempt_id) else "checkout")
                    pinned = _setting(conn, f"check-checkout:{attempt_id}:{index}")
                    entry["runs_in"] = "checkout" if pinned else runs_in
        out.append(entry)
    return out


def _model_choice(events: list[dict]) -> dict | None:
    """Which model the board picked for this attempt and why, as recorded when the send was accepted."""
    for event in events:
        choice = (event.get("evidence") or {}).get("model_choice")
        if choice:
            return choice
    return None


def latest_host_ref(events: list[dict]) -> dict:
    for event in reversed(events):
        ref = (event.get("evidence") or {}).get("ref")
        if ref:
            return ref
    return {}


def session_info(conn: sqlite3.Connection, attempt_id: str, events: list[dict], attempt_state: str = "",
                 result_accepted: bool = False) -> dict | None:
    """What the user may do about the host session behind an attempt, or None when the board does not supervise one."""
    ref = latest_host_ref(events)
    if not ref:
        return None
    if ref.get("reused_terminal"):
        # A terminal shared by many attempts outlives any one of them; the board neither closes nor needs to keep it.
        return {"can_keep_open": False, "keep_open_requested": False, "released": False, "reusable": True,
                "closes_after_result": False}
    role = conn.execute(
        "SELECT s.role FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " JOIN steps s ON s.step_id = i.step_id WHERE a.attempt_id = ?", (attempt_id,)
    ).fetchone()
    # The lifecycle policy closes only read-only roles; a writing role's session is left open for the user.
    closes = result_accepted or (role is not None and role["role"] in READ_ONLY_ROLES)
    marks = {
        r["key"]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM settings WHERE key IN (?, ?)", (f"session:{attempt_id}", f"keepopen:{attempt_id}")
        )
    }
    released = marks.get(f"session:{attempt_id}") == "released" or host_action_pending(conn, "session", attempt_id)
    requested = marks.get(f"keepopen:{attempt_id}") == "1"
    return {"can_keep_open": closes and not released and not requested and attempt_state != "cancelled", "keep_open_requested": requested,
            "released": released, "reusable": False, "closes_after_result": closes}


def stall_info(conn: sqlite3.Connection, attempt_id: str, attempt_state: str) -> dict | None:
    """Set when the host has shown the agent idle for long enough that it has probably stopped. Only while active."""
    if attempt_state not in ACTIVE_STATES:
        return None
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"stall:{attempt_id}",)).fetchone()
    if row is None:
        return None
    mark = json.loads(row["value"])
    if not mark.get("flagged"):
        return None
    # idle_seconds is "as of the last check" (last_seen - first_idle), so reading never depends on today's clock.
    idle = (datetime.fromisoformat(mark["last_seen"]) - datetime.fromisoformat(mark["first_idle"])).total_seconds()
    return {"since": mark["first_idle"], "idle_seconds": int(idle), "host_state": mark.get("host_state"),
            "stage": mark.get("stage"),
            "cause": mark.get("cause"), "excerpt": mark.get("excerpt")}


# Subject the Orca host puts on that notice; web/app.js matches the same text.
PAUSED_SUBJECT = "Worker stopped without reporting"


def is_pause(message: dict) -> bool:
    """The host reports a worker that ended its turn with the task still open. That is a pause, not an error:
    the agent may be waiting on purpose. A lost or failed worker arrives with another subject."""
    return message.get("type") == "escalation" and str(message.get("subject") or "").strip() == PAUSED_SUBJECT


BLOCKED_START_SUBJECT = "Worker needs a person before it can start"
_BLOCKED_SCREEN = re.compile(r"its agent is showing an? ([^.\n]{1,60})\.")


def blocked_screen(messages: list[dict]) -> str | None:
    """What an agent shows before it can take the brief, such as a trust prompt. The host typed nothing yet, and only
    the user may answer. None when no message says so."""
    for message in messages:
        if message.get("type") == "escalation" and str(message.get("subject") or "").strip() == BLOCKED_START_SUBJECT:
            found = _BLOCKED_SCREEN.search(str(message.get("body") or ""))
            return found.group(1) if found else "question"
    return None


def inbox_info(conn: sqlite3.Connection, attempt_id: str, attempt_state: str) -> list[dict]:
    """Pending agent questions and escalations for this attempt. Empty once the attempt finishes."""
    if attempt_state not in ACTIVE_STATES:
        return []
    return pending_inbox(conn, attempt_id)


def pending_inbox(conn: sqlite3.Connection, attempt_id: str) -> list[dict]:
    saved = _setting(conn, f"inbox:{attempt_id}")
    if not saved:
        return []
    state = json.loads(saved)
    replied = set(state.get("replied_ids") or [])
    return [
        msg for msg in (state.get("messages") or [])
        if isinstance(msg, dict) and msg.get("message_id") and msg["message_id"] not in replied
    ]


def _left_out(conn: sqlite3.Connection, attempt_id: str) -> list[str]:
    """Untracked files the board kept out of the agent's copy because they looked like secrets (paths only)."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"leftout:{attempt_id}",)).fetchone()
    return json.loads(row["value"]) if row else []


def worktree_info(conn: sqlite3.Connection, attempt_id: str, attempt_state: str) -> dict | None:
    """The attempt's own working copy as the user sees it (no absolute path), or None when it has none."""
    row = conn.execute(
        "SELECT name, path, branch, state, diff_artifact_id, note, base_mode FROM attempt_worktrees WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()
    if row is None:
        return None
    state = "removed" if host_action_pending(conn, "worktree", attempt_id) else row["state"]
    branch = row["branch"][len("refs/heads/"):] if (row["branch"] or "").startswith("refs/heads/") else row["branch"]
    untracked = _setting(conn, f"untracked:{attempt_id}")
    diff_base = _setting(conn, f"diff_base:{attempt_id}")
    return {
        "state": state, "name": row["name"], "branch": branch,
        # Removal needs the attempt finished and its changes saved first, unless the folder is already gone.
        "can_remove": (state in ("captured", "kept") or (state == "needs_attention" and attempt_worktrees.is_missing(row)))
        and attempt_state in ("succeeded", "failed", "cancelled"),
        "diff_artifact_id": row["diff_artifact_id"], "note": row["note"], "base": row["base_mode"],
        "left_out": _left_out(conn, attempt_id),
        **({"untracked": json.loads(untracked)} if untracked is not None else {}),
        **({"diff_base_commit": diff_base} if diff_base is not None else {}),
    }


def intent_view(conn: sqlite3.Connection, intent_key: str) -> dict:
    intent = conn.execute("SELECT * FROM dispatch_intents WHERE intent_key = ?", (intent_key,)).fetchone()
    if intent is None:
        raise NotFound(f"intent {intent_key} not found")
    attempts = [
        attempt_view(conn, r["attempt_id"])
        for r in conn.execute("SELECT attempt_id FROM attempts WHERE intent_key = ? ORDER BY number", (intent_key,))
    ]
    return {
        "intent_key": intent_key,
        "task_id": intent["task_id"],
        "step_id": intent["step_id"],
        "status": intent["status"],
        "status_reason": intent["status_reason"],
        "attempts": attempts,
    }


def mark_intent(conn: sqlite3.Connection, intent_key: str, status: str, reason: str) -> None:
    conn.execute(
        "UPDATE dispatch_intents SET status = ?, status_reason = ?, updated_at = ? WHERE intent_key = ?",
        (status, reason, utc_now(), intent_key),
    )


__all__ = [
    "AlreadyReplied",
    "AttemptActive",
    "IntentNotResendable",
    "InvalidTransition",
    "attempt_view",
    "claim_next",
    "create_intent",
    "enqueue_attempt",
    "intent_view",
    "latest_decision_revision",
    "mark_intent",
    "record_decision",
    "release_waiting_for_task",
    "resend",
    "transition",
    "try_release",
]
