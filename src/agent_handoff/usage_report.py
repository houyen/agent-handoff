"""Read the usage log back as numbers: how much hand work the board takes, and where it stumbles.

Pure reading of `usage_events`. Hand actions are clicks or commands by the user or a coordinator; an agent's own
reports are not counted as hand work. Turnaround is the gap from an attempt ending to the next hand action on the
same card, a proxy for how long a finished result waits for a person.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime

from .board import Board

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
        args.append(since)
    rows = [dict(r) for r in board.store.conn.execute(sql + " ORDER BY ts, seq", args)]

    hand = [r for r in rows if r["event"] == "action" and r["actor"] in HAND_ACTORS]
    per_card: dict[str, dict] = defaultdict(lambda: {"hand_actions": 0, "first": None, "last": None})
    for row in rows:
        task = row["task_id"]
        if not task:
            continue
        card = per_card[task]
        card["first"] = card["first"] or row["ts"]
        card["last"] = row["ts"]
        if row in hand:
            card["hand_actions"] += 1
    cards = [
        {"task_id": task, "hand_actions": card["hand_actions"],
         "minutes_open": round((_time(card["last"]) - _time(card["first"])).total_seconds() / 60, 1)}
        for task, card in sorted(per_card.items())
    ]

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
    for row in rows:
        if row["event"] != "attempt_state" or row["outcome"] not in ("succeeded", "failed") or not row["task_id"]:
            continue
        nxt = next((h for h in hand if h["task_id"] == row["task_id"] and h["ts"] > row["ts"]), None)
        if nxt:
            gaps.append((_time(nxt["ts"]) - _time(row["ts"])).total_seconds() / 60)
    turnaround = {"count": len(gaps), "median": round(statistics.median(gaps), 1) if gaps else None,
                  "max": round(max(gaps), 1) if gaps else None}

    return {
        "events": len(rows),
        "cards": cards,
        "actions": [{"name": n, "count": c} for n, c in sorted(actions.items(), key=lambda kv: (-kv[1], kv[0]))],
        "attempts_by_role": attempts_by_role,
        "turnaround_minutes": turnaround,
        "errors": [{"code": n, "count": c} for n, c in sorted(errors.items(), key=lambda kv: (-kv[1], kv[0]))],
        "note": "hand actions are user or coordinator clicks and commands; turnaround is attempt end to the next hand action on the same card",
    }
