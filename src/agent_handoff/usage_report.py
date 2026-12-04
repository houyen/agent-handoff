"""Read the usage log back as numbers: how much hand work the board takes, and where it stumbles.

Pure reading of `usage_events`. Hand actions are clicks or commands by the user or a coordinator; an agent's own
reports are not counted as hand work. Turnaround is the gap from an attempt ending to the next hand action on the
same card, a proxy for how long a finished result waits for a person.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone

from .board import Board

BUSINESS_EVENTS = frozenset({
    "task_created", "task_renamed", "step_added", "step_updated", "step_removed",
    "step_moved", "step_done", "dispatch_submitted",
})
HAND_ACTORS = ("user", "coordinator")
ENDED = ("succeeded", "failed", "cancelled")


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def usage_report(board: Board, repo_id: str | None = None, since: str | None = None) -> dict:
    sql, args = "SELECT * FROM usage_events WHERE 1=1", []
    if repo_id:
        sql += " AND repo_id = ?"
        args.append(repo_id)
    if since:
        sql += " AND ts >= ?"
        instant = _time(since)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        args.append(instant.astimezone(timezone.utc).isoformat(timespec="seconds"))
    rows = [dict(r) for r in board.store.conn.execute(sql + " ORDER BY ts, seq", args)]

    posts = [r for r in rows if r["event"] == "action"]
    hand = [r for r in posts if r["actor"] in HAND_ACTORS]
    hand_sequences = {r["seq"] for r in hand}
    per_card: dict[str, dict] = defaultdict(lambda: {"hand_actions": 0, "first": None, "last": None})
    for row in rows:
        task = row["task_id"]
        if not task:
            continue
        card = per_card[task]
        card["first"] = card["first"] or row["ts"]
        card["last"] = row["ts"]
        if row["seq"] in hand_sequences:
            card["hand_actions"] += 1
    cards = []
    for task, card in sorted(per_card.items()):
        span = round((_time(card["last"]) - _time(card["first"])).total_seconds() / 60, 1)
        cards.append({"task_id": task, "hand_actions": card["hand_actions"], "minutes_open": span,
                      "human_post_requests": card["hand_actions"], "observed_span_minutes": span})

    actions = Counter(r["outcome"] for r in hand if r["outcome"])
    errors = Counter(r["outcome"] for r in rows if r["event"] == "api_error" and r["outcome"])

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

    return {
        "events": len(rows),
        "cards": cards,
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
        "attempts_by_role": attempts_by_role,
        "turnaround_minutes": turnaround,
        "errors": [{"code": n, "count": c} for n, c in sorted(errors.items(), key=lambda kv: (-kv[1], kv[0]))],
        "note": "Actions count successful POST requests, including replays. Turnaround is the gap to the next human POST on the same card. Card span covers the events in this report window.",
    }
