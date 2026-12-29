"""Read the usage log back as numbers: how much hand work the board takes, and where it stumbles.

Pure reading of `usage_events`. Hand actions are clicks or commands by the user or a coordinator; an agent's own
reports are not counted as hand work. Turnaround is the gap from an attempt ending to the next hand action on the
same card, a proxy for how long a finished result waits for a person.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone

from . import views
from .board import Board
from .session_cleanup import OPEN_MARKS

BUSINESS_EVENTS = frozenset({
    "task_created", "task_renamed", "step_added", "step_updated", "step_removed",
    "step_moved", "step_done", "dispatch_submitted",
})
HAND_ACTORS = ("user", "coordinator")
ENDED = ("succeeded", "failed", "cancelled")
STALE_SESSION_LIMIT = 50
LAG_STAGE_ORDER = ("queue_wait", "handoff", "to_running", "work", "total")
ATTEMPT_LAG_NOTE = (
    "queue_wait includes time held for quota, and to_running is missing for transports that never report running."
)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _utc_time(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    instant = _time(value) if isinstance(value, str) else value
    if instant.tzinfo is None:
        return instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc)


def _collect_stale_sessions(
    board: Board, older_than_hours: float = 2.0, now: datetime | str | None = None
) -> list[dict]:
    moment = _utc_time(now)
    conn = board.store.conn
    rows = conn.execute(
        "SELECT a.attempt_id, i.task_id, s.role, sm.value AS mark, t.updated_at"
        " FROM attempts a"
        " JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " JOIN steps s ON s.step_id = i.step_id"
        " JOIN tasks t ON t.task_id = i.task_id"
        " JOIN settings sm ON sm.key = 'session:' || a.attempt_id"
        " LEFT JOIN settings ko ON ko.key = 'keepopen:' || a.attempt_id"
        " WHERE a.state = 'succeeded'"
        "   AND sm.value IN (?, ?)"
        "   AND ko.key IS NULL",
        OPEN_MARKS,
    ).fetchall()
    done_by_task: dict[str, bool] = {}
    entries: list[dict] = []
    for row in rows:
        age_hours = (moment - _utc_time(row["updated_at"])).total_seconds() / 3600
        if age_hours <= older_than_hours:
            continue
        task_id = row["task_id"]
        is_done = done_by_task.get(task_id)
        if is_done is None:
            is_done = views.derive_status(conn, task_id, board)["status"] == "done"
            done_by_task[task_id] = is_done
        if not is_done:
            continue
        entries.append({
            "attempt_id": row["attempt_id"],
            "task_id": task_id,
            "role": row["role"],
            "mark": row["mark"],
            "hours_since_card_done": round(age_hours, 2),
        })
    entries.sort(key=lambda entry: (-entry["hours_since_card_done"], entry["attempt_id"]))
    return entries


def stale_sessions(board: Board, older_than_hours: float = 2.0, now: datetime | str | None = None) -> list[dict]:
    """Return succeeded attempts on done cards whose sessions stayed open without a user keep-open request."""
    return _collect_stale_sessions(board, older_than_hours=older_than_hours, now=now)[:STALE_SESSION_LIMIT]


def _adapter_from_input(input_json: str) -> str:
    try:
        payload = json.loads(input_json)
    except (TypeError, ValueError):
        return "unknown"
    if not isinstance(payload, dict):
        return "unknown"
    target = payload.get("target")
    if not isinstance(target, dict):
        return "unknown"
    adapter = target.get("adapter")
    return adapter if isinstance(adapter, str) and adapter else "unknown"


def _ms_between(start: datetime, end: datetime) -> int:
    delta = end - start
    ms = (delta.days * 86_400_000) + (delta.seconds * 1000) + round(delta.microseconds / 1000)
    return max(0, ms)


def _attempt_instants(events: list[tuple[str, str]]) -> tuple[dict[str, datetime], str | None] | None:
    instants: dict[str, datetime] = {}
    end_state: str | None = None
    for to_state, created_at in events:
        if "queued" not in instants:
            if to_state == "queued":
                instants["queued"] = _utc_time(created_at)
            continue
        if to_state in ("claimed", "accepted", "running"):
            instants.setdefault(to_state, _utc_time(created_at))
        elif to_state in ENDED and "ended" not in instants:
            instants["ended"] = _utc_time(created_at)
            end_state = to_state
    if "queued" not in instants:
        return None
    return instants, end_state


def _stage_summary(stage: str, values: list[int]) -> dict:
    ordered = sorted(values)
    p90_index = math.ceil(0.9 * len(ordered)) - 1
    return {
        "stage": stage,
        "count": len(ordered),
        "median": statistics.median(ordered),
        "p90": ordered[p90_index],
        "max": ordered[-1],
    }


def _attempt_lag_ms(board: Board, repo_id: str | None = None, since_utc: datetime | None = None) -> dict:
    """Compute per-adapter, per-stage attempt latency statistics from attempt_events."""
    sql = (
        "SELECT a.attempt_id, i.input_json, e.to_state, e.created_at"
        " FROM attempts a"
        " JOIN dispatch_intents i ON i.intent_key = a.intent_key"
        " JOIN tasks t ON t.task_id = i.task_id"
        " JOIN attempt_events e ON e.attempt_id = a.attempt_id"
        " WHERE 1=1"
    )
    args: list[str] = []
    if repo_id:
        sql += " AND t.repo_id = ?"
        args.append(repo_id)
    sql += " ORDER BY a.attempt_id, e.seq"

    grouped: dict[str, tuple[str, list[tuple[str, str]]]] = {}
    for row in board.store.conn.execute(sql, args):
        attempt_id = row["attempt_id"]
        entry = grouped.get(attempt_id)
        if entry is None:
            grouped[attempt_id] = (row["input_json"], [(row["to_state"], row["created_at"])])
        else:
            entry[1].append((row["to_state"], row["created_at"]))

    per_adapter: dict[str, dict] = {}
    for input_json, events in grouped.values():
        parsed = _attempt_instants(events)
        if parsed is None:
            continue
        instants, end_state = parsed
        queued = instants["queued"]
        if since_utc is not None and queued < since_utc:
            continue

        adapter = _adapter_from_input(input_json)
        bucket = per_adapter.setdefault(
            adapter,
            {"attempts": 0, "reached_running": 0, "stages": defaultdict(list)},
        )
        bucket["attempts"] += 1
        running = instants.get("running")
        if running is not None:
            bucket["reached_running"] += 1

        claimed = instants.get("claimed")
        accepted = instants.get("accepted")
        ended = instants.get("ended")
        handoff_end = accepted if accepted is not None else running
        work_start = accepted if accepted is not None else running

        stage_bounds = (
            ("queue_wait", queued, claimed),
            ("handoff", claimed, handoff_end),
            ("to_running", queued, running),
            ("work", work_start, ended if end_state in ("succeeded", "failed") else None),
            ("total", queued, ended if end_state in ("succeeded", "failed") else None),
        )
        for stage, start, end in stage_bounds:
            if start is not None and end is not None:
                bucket["stages"][stage].append(_ms_between(start, end))

    by_adapter = []
    for adapter in sorted(per_adapter):
        bucket = per_adapter[adapter]
        stages = [
            _stage_summary(stage, bucket["stages"][stage])
            for stage in LAG_STAGE_ORDER
            if bucket["stages"][stage]
        ]
        by_adapter.append({
            "adapter": adapter,
            "attempts": bucket["attempts"],
            "reached_running": bucket["reached_running"],
            "stages": stages,
        })
    return {"by_adapter": by_adapter, "note": ATTEMPT_LAG_NOTE}


def _model_routing(rows: list[dict]) -> dict:
    decisions: Counter = Counter()
    account_outcomes: Counter = Counter()
    rejections: Counter = Counter()
    selected: dict[tuple[str, str], list[dict]] = defaultdict(list)
    limited_attempts = set()
    routes_by_attempt = {}
    for row in rows:
        if row["event"] == "model_route":
            decisions[row["outcome"]] += 1
            if row["outcome"] in ("selected", "fixed_profile"):
                detail = json.loads(row["detail_json"])
                key = (detail.get("provider", ""), detail.get("model", ""))
                selected[key].append(detail)
                if row["attempt_id"]:
                    routes_by_attempt[row["attempt_id"]] = key
        elif row["event"] == "model_route_account":
            account_outcomes[row["outcome"]] += 1
            detail = json.loads(row["detail_json"])
            for reason in ("blocked_models", "unknown_group_models", "below_reserve_models", "in_flight_models",
                           "paused_quota_groups"):
                rejections[reason] += detail.get(reason, 0)
        elif row["event"] == "model_quota_limit" and row["attempt_id"]:
            limited_attempts.add(row["attempt_id"])
    limits_by_model = Counter(routes_by_attempt[attempt] for attempt in limited_attempts if attempt in routes_by_attempt)
    models = []
    for (provider, model), choices in sorted(selected.items()):
        quota = {}
        for window in ("weekly_pct", "five_hour_pct"):
            values = [choice[window] for choice in choices if window in choice]
            quota[window] = {"count": len(values), "min": min(values, default=None),
                             "median": statistics.median(values) if values else None}
        models.append({"provider": provider or None, "model": model or None, "count": len(choices),
                       "downgraded": sum(choice.get("downgraded", False) for choice in choices),
                       "remaining_quota": quota, "attempts_hitting_quota": limits_by_model[(provider, model)]})
    return {"decisions": dict(sorted(decisions.items())), "account_outcomes": dict(sorted(account_outcomes.items())),
            "candidate_rejections": dict(sorted(rejections.items())), "selected_models": models,
            "attempts_hitting_quota": len(limited_attempts),
            "quota_busy_waits": decisions.get("quota_busy", 0),  # sends put back to wait for attempts still running
            "quota_limits_without_route": len(limited_attempts - routes_by_attempt.keys())}


def _median_p90(values: list[int]) -> dict:
    if not values:
        return {"median": None, "p90": None}
    ordered = sorted(values)
    return {"median": statistics.median(ordered), "p90": ordered[math.ceil(0.9 * len(ordered)) - 1]}


def _stalls(rows: list[dict]) -> dict:
    """How often agents were flagged as stopped, and how those flags ended: a flag cleared by activity was a false
    alarm. Idle seconds at flag time show whether the stall threshold is set right."""
    flagged_idle: list[int] = []
    flagged = cleared_by_activity = 0
    cleared_by_end: Counter = Counter()
    for row in rows:
        if row["event"] not in ("stall_flagged", "stall_cleared"):
            continue
        detail = json.loads(row["detail_json"] or "{}")
        if row["event"] == "stall_flagged":
            flagged += 1
            idle = detail.get("idle_seconds")
            if isinstance(idle, (int, float)) and not isinstance(idle, bool):
                flagged_idle.append(idle)
        elif detail.get("reason") == "activity":
            cleared_by_activity += 1
        elif detail.get("reason") == "ended":
            cleared_by_end[detail.get("final_state") or "unknown"] += 1
    return {"flagged": flagged, "cleared_by_activity": cleared_by_activity,
            "cleared_by_end": dict(sorted(cleared_by_end.items())), "idle_seconds_at_flag": _median_p90(flagged_idle)}


def _user_effort(board: Board, cards: list[dict]) -> dict:
    """Summarise hand work over the cards in the window that are done now, by the status the views derive."""
    conn = board.store.conn
    done = [card for card in cards if views.derive_status(conn, card["task_id"], board)["status"] == "done"]
    user_ui = [card["user_ui_actions"] for card in done]
    return {
        "done_cards": len(done),
        "user_ui_actions": _median_p90(user_ui),
        "coordinator_actions": _median_p90([card["coordinator_actions"] for card in done]),
        "share_without_user_ui_actions": round(user_ui.count(0) / len(done), 3) if done else None,
    }


def usage_report(board: Board, repo_id: str | None = None, since: str | None = None,
                 *, session_observations: dict | None = None) -> dict:
    sql, args = "SELECT * FROM usage_events WHERE 1=1", []
    if repo_id:
        sql += " AND repo_id = ?"
        args.append(repo_id)
    since_cutoff: datetime | None = None
    if since:
        sql += " AND ts >= ?"
        since_iso = _utc_time(since).isoformat(timespec="seconds")
        args.append(since_iso)
        since_cutoff = _utc_time(since_iso)
    rows = [dict(r) for r in board.store.conn.execute(sql + " ORDER BY ts, seq", args)]

    posts = [r for r in rows if r["event"] == "action"]
    hand = [r for r in posts if r["actor"] in HAND_ACTORS]
    hand_sequences = {r["seq"] for r in hand}
    per_card: dict[str, dict] = defaultdict(
        lambda: {"hand_actions": 0, "user_ui_actions": 0, "coordinator_actions": 0, "first": None, "last": None})
    for row in rows:
        task = row["task_id"]
        if not task:
            continue
        card = per_card[task]
        card["first"] = card["first"] or row["ts"]
        card["last"] = row["ts"]
        if row["seq"] in hand_sequences:
            card["hand_actions"] += 1
            if row["actor"] == "user" and row["surface"] == "ui":
                card["user_ui_actions"] += 1
            elif row["actor"] == "coordinator":
                card["coordinator_actions"] += 1
    cards = []
    for task, card in sorted(per_card.items()):
        span = round((_time(card["last"]) - _time(card["first"])).total_seconds() / 60, 1)
        cards.append({"task_id": task, "hand_actions": card["hand_actions"], "minutes_open": span,
                      "human_post_requests": card["hand_actions"], "observed_span_minutes": span,
                      "user_ui_actions": card["user_ui_actions"],
                      "coordinator_actions": card["coordinator_actions"]})

    actions = Counter(r["outcome"] for r in hand if r["outcome"])
    errors = Counter(r["outcome"] for r in rows if r["event"] == "api_error" and r["outcome"])
    places: Counter = Counter()
    for row in rows:
        if row["event"] == "api_error" and row["outcome"]:
            detail = json.loads(row["detail_json"] or "{}")
            if detail.get("module") and detail.get("function"):
                places[(row["outcome"], row["actor"], f"{detail['module']}.{detail['function']}:{detail.get('line')}")] += 1

    by_role: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        if row["event"] == "attempt_state" and row["outcome"] in ENDED and row["step_role"]:
            by_role[row["step_role"]][row["outcome"]] += 1
    attempts_by_role = [
        {"role": role, **{state: counts.get(state, 0) for state in ENDED}} for role, counts in sorted(by_role.items())
    ]

    gaps = []
    unmatched = 0
    timings: dict[str, list[int]] = defaultdict(list)
    next_post: dict[str, str] = {}
    for row in reversed(rows):
        task = row["task_id"]
        if task and row["seq"] in hand_sequences:
            next_post[task] = row["ts"]
        if row["event"] == "attempt_state" and row["outcome"] in ("succeeded", "failed"):
            if task in next_post:
                gaps.append((_time(next_post[task]) - _time(row["ts"])).total_seconds() / 60)
            else:
                unmatched += 1
        if row["event"] == "dispatch_timing" and row["duration_ms"] is not None and row["outcome"]:
            timings[row["outcome"]].append(row["duration_ms"])
        if row["event"] == "action" and row["outcome"] == "dispatch":
            detail = json.loads(row["detail_json"])
            if row["duration_ms"] is not None and "handler_ms" in detail and "log_lock_ms" in detail:
                timings["api_handler"].append(detail["handler_ms"])
                timings["api_log_lock"].append(detail["log_lock_ms"])
                timings["api_before_response"].append(row["duration_ms"])
    turnaround = {"count": len(gaps), "median": round(statistics.median(gaps), 1) if gaps else None,
                  "max": round(max(gaps), 1) if gaps else None}
    all_stale = _collect_stale_sessions(board)
    observations = session_observations or {}
    session_counts = Counter(observations.get(row["attempt_id"], {}).get("presence", "unconfirmed")
                             for row in all_stale)

    return {
        "events": len(rows),
        "model_routing": _model_routing(rows),
        "stalls": _stalls(rows),
        "cards": cards,
        "user_effort": _user_effort(board, cards),
        "successful_post_requests": len(posts),
        "human_post_requests": len(hand),
        "business_events": dict(sorted(Counter(r["event"] for r in rows if r["event"] in BUSINESS_EVENTS).items())),
        "post_requests_missing_task": sum(r["task_id"] is None for r in posts),
        "post_requests_missing_repo": sum(r["repo_id"] is None for r in posts),
        "attempts_without_later_human_post": unmatched,
        "dispatch_stage_ms": [
            {"stage": stage, "count": len(values), "median": statistics.median(values), "max": max(values)}
            for stage, values in sorted(timings.items())
        ],
        "actions": [{"name": n, "count": c} for n, c in sorted(actions.items(), key=lambda kv: (-kv[1], kv[0]))],
        "error_places": [{"code": code, "actor": actor, "place": place, "count": count}
                         for (code, actor, place), count in sorted(places.items(), key=lambda kv: (-kv[1], kv[0]))],
        "attempts_by_role": attempts_by_role,
        "turnaround_minutes": turnaround,
        "errors": [{"code": n, "count": c} for n, c in sorted(errors.items(), key=lambda kv: (-kv[1], kv[0]))],
        "stale_sessions": all_stale[:STALE_SESSION_LIMIT],
        "stale_sessions_total": len(all_stale),
        "stale_sessions_confirmed_open": session_counts["open"],
        "stale_sessions_confirmed_gone": session_counts["gone"],
        "stale_sessions_unconfirmed": session_counts["unconfirmed"],
        "attempt_lag_ms": _attempt_lag_ms(board, repo_id=repo_id, since_utc=since_cutoff),
        "note": "Actions count successful POST requests, including replays. Turnaround is the gap to the next human POST on the same card. Card span covers the events in this report window.",
    }
