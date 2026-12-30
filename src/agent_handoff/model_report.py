"""What the board knows about how each model did, from the attempts it ran: the data for tuning tiers and reserves.

Everything here is read from records the board already keeps: the model choice and the reading taken before the work,
the outcome and its time, and the reading taken after. The quota figures are differences between two readings of the
whole account, so they also include anything else that used the account in between; read them as an upper bound
on what the work cost, and as a trend over many attempts, not as a measurement of one.
"""

from __future__ import annotations

from datetime import datetime

from . import intents
from .board import Board

TERMINAL = ("succeeded", "failed", "cancelled")
NOTE = ("quota figures are percentage points of the model group's limit between a reading before and after the "
        "attempt; they include other work that used the account meanwhile")


def _seconds(events: list[dict]) -> float | None:
    start = next((e["at"] for e in events if e["to"] == "claimed"), None)
    stop = events[-1]["at"] if events else None
    if not start or not stop:
        return None
    return (datetime.fromisoformat(stop) - datetime.fromisoformat(start)).total_seconds()


def _spent(before: dict | None, after: dict | None, window: str) -> float | None:
    if not before or not after or after.get("unreadable") or before.get(window) is None or after.get(window) is None:
        return None
    return (before[window] - after[window]) * 100


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def model_report(board: Board) -> dict:
    conn = board.store.conn
    rows: dict[str, dict] = {}
    for record in conn.execute(
        f"SELECT attempt_id FROM attempts WHERE state IN ({','.join('?' for _ in TERMINAL)}) ORDER BY seq", TERMINAL
    ).fetchall():
        view = intents.attempt_view(conn, record["attempt_id"])
        choice = view.get("model_choice") or ({"model": view["actual_model"]} if view["actual_model"] else None)
        if not choice:
            continue
        row = rows.setdefault(choice["model"], {
            "model": choice["model"], "tier": choice.get("tier"), "group": choice.get("group"), "attempts": 0,
            "succeeded": 0, "failed": 0, "cancelled": 0, "downgraded": 0, "_seconds": [], "_weekly": [], "_five": [],
        })
        row["attempts"] += 1
        row[view["state"]] += 1
        row["downgraded"] += 1 if choice.get("downgraded") else 0
        seconds = _seconds(view["events"])
        if seconds is not None:
            row["_seconds"].append(seconds)
        after = board.quota_mark(record["attempt_id"])
        for window, key in (("weekly", "_weekly"), ("five_hour", "_five")):
            spent = _spent(choice.get("quota_before"), after, window)
            if spent is not None:
                row[key].append(spent)
    models = []
    for row in sorted(rows.values(), key=lambda r: (-r["attempts"], r["model"])):
        seconds, weekly, five = row.pop("_seconds"), row.pop("_weekly"), row.pop("_five")
        row["avg_seconds"] = _mean(seconds)
        row["avg_weekly_spent_points"] = _mean(weekly)
        row["avg_five_hour_spent_points"] = _mean(five)
        row["quota_readings"] = len(weekly)
        models.append(row)
    return {"models": models, "note": NOTE}
