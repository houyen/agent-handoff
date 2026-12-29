"""What a finished card can teach the next one.

Signals are facts the board already recorded (a failed attempt, a verdict that was not a pass, requests the board
refused, a question, a stall). Collecting them is plain code: no model call. A coordinator may draft one short lesson
for a card that has signals. Nothing reaches a prompt until the user approves the draft, and an approved lesson
expires, so a wrong or outdated one does not stay forever.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from .agents import ROLES
from .blobs import verify_blob
from .errors import ArtifactMissing, ChecksumMismatch, InvalidInput, NotFound
from .store import Store, utc_now

MAX_SUMMARY_CHARS = 300
MAX_IN_PROMPT = 5
DEFAULT_DAYS = 60
MAX_DAYS = 365
REFUSED_REQUESTS_THRESHOLD = 3  # an agent that was refused fewer times found its own way
_MAX_EVIDENCE = 5
_CODE = re.compile(r"[^a-z0-9_.-]+")


def _code(value: object) -> str:
    return _CODE.sub("_", str(value).lower())[:48]


def _failure_code(evidence: dict) -> str:
    """One stable word for why an attempt failed: the board's own code, the stop cause, or who reported it."""
    if evidence.get("cause"):
        return _code(evidence["cause"])
    if evidence.get("code"):
        return _code(evidence["code"])
    if evidence.get("host_state"):
        return "worker_" + _code(evidence["host_state"])
    return "reported_by_agent"


def card_signals(store: Store, task_id: str) -> list[dict]:
    """[{"code", "count", "evidence"}] for one card, most frequent first. Empty when the card went smoothly."""
    from .views import verdict_counts  # views imports the board, which imports this module

    conn = store.conn
    found: dict[str, list[str]] = {}

    def add(code: str, evidence: str) -> None:
        found.setdefault(code, []).append(evidence)

    attempts = conn.execute(
        "SELECT a.attempt_id, a.state FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " WHERE i.task_id = ? ORDER BY a.seq", (task_id,)).fetchall()
    for attempt in attempts:
        attempt_id = attempt["attempt_id"]
        if attempt["state"] == "failed":
            event = conn.execute(
                "SELECT evidence_json FROM attempt_events WHERE attempt_id = ? AND to_state = 'failed'"
                " ORDER BY seq DESC LIMIT 1", (attempt_id,)).fetchone()
            add(f"attempt_failed.{_failure_code(json.loads(event['evidence_json']) if event else {})}", attempt_id)
        inbox = conn.execute("SELECT value FROM settings WHERE key = ?", (f"inbox:{attempt_id}",)).fetchone()
        for message in (json.loads(inbox["value"]).get("messages") or []) if inbox else []:
            if isinstance(message, dict) and message.get("type") == "question":
                add("agent_question", attempt_id)
    for row in conn.execute(
        "SELECT a.artifact_id, v.version, v.sha256 FROM artifacts a JOIN artifact_versions v"
        " ON v.artifact_id = a.artifact_id WHERE a.task_id = ? AND a.kind = 'verdict' ORDER BY a.seq, v.version",
        (task_id,),
    ):
        try:
            not_passed, _total = verdict_counts(verify_blob(store, row["sha256"]))
        except (ArtifactMissing, ChecksumMismatch):
            continue
        if not_passed:
            add("verdict_not_pass", f"{row['artifact_id']}:{row['version']}")
    for row in conn.execute("SELECT attempt_id FROM usage_events WHERE task_id = ? AND event = 'stall_flagged'"
                            " ORDER BY seq", (task_id,)):
        add("agent_stalled", row["attempt_id"] or task_id)
    signals = [{"code": code, "count": len(items), "evidence": list(dict.fromkeys(items))[:_MAX_EVIDENCE]}
               for code, items in found.items()]
    refused: dict[str, list[str]] = {}
    for row in conn.execute("SELECT outcome, attempt_id, detail_json FROM usage_events WHERE task_id = ?"
                            " AND event = 'api_error' AND actor = 'agent' ORDER BY seq", (task_id,)):
        detail = json.loads(row["detail_json"] or "{}")
        place = f"{detail['module']}.{detail['function']}" if detail.get("module") and detail.get("function") else None
        refused.setdefault(row["outcome"] or "error", []).append(place or row["attempt_id"] or task_id)
    signals += [{"code": f"request_refused.{_code(code)}", "count": len(items),
                 "evidence": list(dict.fromkeys(items))[:_MAX_EVIDENCE]}
                for code, items in refused.items() if len(items) >= REFUSED_REQUESTS_THRESHOLD]
    return sorted(signals, key=lambda signal: (-signal["count"], signal["code"]))


def _view(row: sqlite3.Row) -> dict:
    return {
        "lesson_id": row["lesson_id"], "task_id": row["task_id"], "repo_id": row["repo_id"], "signal": row["signal"],
        "signals": json.loads(row["signals_json"]), "summary": row["summary"], "role": row["role"],
        "state": row["state"], "days": row["days"], "expires_at": row["expires_at"], "decided_by": row["decided_by"],
        "user_said": row["user_said"], "created_at": row["created_at"], "decided_at": row["decided_at"],
    }


def _require(conn: sqlite3.Connection, lesson_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,)).fetchone()
    if row is None:
        raise NotFound(f"lesson {lesson_id} not found")
    return row


def draft(store: Store, conn: sqlite3.Connection, task: sqlite3.Row, *, summary: object, signal: object,
          role: object = None, days: object = DEFAULT_DAYS) -> dict:
    """Save the card's one lesson as a draft. A draft may be written again; a decided lesson may not."""
    if not isinstance(summary, str) or not summary.strip():
        raise InvalidInput("summary must not be empty")
    text = " ".join(summary.split())  # one line: a lesson cannot pose as another section of a prompt
    if len(text) > MAX_SUMMARY_CHARS:
        raise InvalidInput(f"summary must be at most {MAX_SUMMARY_CHARS} characters")
    if role is not None and role not in ROLES:
        raise InvalidInput("role must be a role that agents take")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise InvalidInput(f"days must be a whole number from 1 to {MAX_DAYS}")
    signals = card_signals(store, task["task_id"])
    if not signals:
        raise InvalidInput("this card has no recorded problem to learn from")
    codes = [entry["code"] for entry in signals]
    if signal not in codes:
        raise InvalidInput(f"signal must be one of this card's signals: {', '.join(codes)}")
    existing = conn.execute("SELECT * FROM lessons WHERE task_id = ?", (task["task_id"],)).fetchone()
    if existing is not None and existing["state"] != "draft":
        raise InvalidInput(f"this card already has a lesson that was decided: {existing['lesson_id']}")
    values = (signal, json.dumps(signals), text, role, days, utc_now())
    if existing is not None:
        conn.execute("UPDATE lessons SET signal = ?, signals_json = ?, summary = ?, role = ?, days = ?, created_at = ?"
                     " WHERE lesson_id = ?", (*values, existing["lesson_id"]))
        return _view(_require(conn, existing["lesson_id"]))
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM lessons").fetchone()[0]
    conn.execute("INSERT INTO lessons (seq, lesson_id, repo_id, task_id, signal, signals_json, summary, role, days,"
                 " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (seq, f"L-{seq}", task["repo_id"], task["task_id"], *values))
    return _view(_require(conn, f"L-{seq}"))


_DECISIONS = {"approve": ("draft", "approved"), "reject": ("draft", "rejected"), "retire": ("approved", "retired")}


def decide(conn: sqlite3.Connection, lesson_id: str, action: str, *, surface: str, user_said: object = None) -> dict:
    """Approve, reject or retire a lesson. Approval is the user's: a coordinator must quote the user's own words."""
    if action not in _DECISIONS:
        raise InvalidInput(f"action must be one of {sorted(_DECISIONS)}")
    if user_said is not None and not isinstance(user_said, str):
        raise InvalidInput("user_said must be text")
    said = (user_said or "").strip() or None
    row = _require(conn, lesson_id)
    before, after = _DECISIONS[action]
    if row["state"] != before:
        raise InvalidInput(f"lesson {lesson_id} is {row['state']}: only a lesson that is {before} can be {after}")
    if action == "approve" and surface != "ui" and said is None:
        raise InvalidInput("only the user approves a lesson: quote the user's words (--user-said)")
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(days=row["days"])).isoformat(timespec="seconds") if action == "approve" else row["expires_at"]
    conn.execute("UPDATE lessons SET state = ?, expires_at = ?, decided_by = ?, user_said = COALESCE(?, user_said),"
                 " decided_at = ? WHERE lesson_id = ?",
                 (after, expires, "user" if surface == "ui" else "coordinator", said,
                  now.isoformat(timespec="seconds"), lesson_id))
    return _view(_require(conn, lesson_id))


def in_force(conn: sqlite3.Connection, repo_id: str, role: str | None = None, now: datetime | None = None) -> list[dict]:
    """Approved lessons a prompt for this repo and role should carry, newest first, at most MAX_IN_PROMPT."""
    moment = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT * FROM lessons WHERE repo_id = ? AND state = 'approved' AND expires_at > ?"
        " AND (role IS NULL OR role = ?) ORDER BY decided_at DESC, seq DESC LIMIT ?",
        (repo_id, moment, role, MAX_IN_PROMPT))
    return [_view(row) for row in rows]


def listing(store: Store, repo_id: str | None = None) -> list[dict]:
    """Every lesson, newest first. An approved one names the later cards of its repo where its signal came back."""
    conn = store.conn
    where, values = ("WHERE repo_id = ?", (repo_id,)) if repo_id else ("", ())
    lessons = [_view(row) for row in conn.execute(f"SELECT * FROM lessons {where} ORDER BY seq DESC", values)]
    now = utc_now()
    seen: dict[str, set[str]] = {}
    for lesson in lessons:
        if lesson["state"] != "approved":
            continue
        lesson["expired"] = lesson["expires_at"] <= now
        again = []
        for row in conn.execute("SELECT task_id FROM tasks WHERE repo_id = ? AND created_at > ? ORDER BY seq",
                                (lesson["repo_id"], lesson["decided_at"])):
            if row["task_id"] not in seen:
                seen[row["task_id"]] = {signal["code"] for signal in card_signals(store, row["task_id"])}
            if lesson["signal"] in seen[row["task_id"]]:
                again.append(row["task_id"])
        lesson["seen_again"] = again
    return lessons
