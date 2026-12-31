"""Read models for the board UI: derived card status, the cross-repo overview and the card detail.

Everything here only reads. Status is derived from steps and attempts at read time, never stored, so a
stale column can never disagree with the attempts it summarizes.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from . import intents, peers
from .blobs import quick_check, verify_blob
from .errors import ArtifactMissing, ChecksumMismatch

if TYPE_CHECKING:
    from .board import Board

COLUMNS = ("ready", "in_progress", "needs_user", "done")
ACTIVE = frozenset({"queued", "claimed", "accepted", "running"})
HEALTH_HASH_LIMIT_BYTES = 50 * 1024 * 1024  # larger files are only size-checked in the card view


# `<criterion>: pass - <evidence>`; also accepts dash-separated lines such as `<criterion> - fail - <evidence>`
# (agents vary). The verdict word must sit between separators, so a word inside the evidence text never counts.
_VERDICT_LINE = re.compile(r"(?:[:\u2014\u2013-])\s*(pass|fail|inconclusive)\s*(?=[:\u2014\u2013-]|$)", re.IGNORECASE)
_TABLE_SEP_CELL = re.compile(r"^:?-+:?$")
_TABLE_VERDICT_CELL = re.compile(
    r"^(?:\*\*(pass|fail|inconclusive)\*\*|`(pass|fail|inconclusive)`|(pass|fail|inconclusive))(?:$|[ (])",
    re.IGNORECASE,
)
_VERDICT_HEADER = re.compile(r"\b(?:verdict|result|status|outcome|pass|fail|inconclusive)", re.IGNORECASE)
VERDICT_READ_LIMIT_BYTES = 64 * 1024


def _table_cells(line: str) -> list[str] | None:
    stripped = line.strip()
    if len(stripped) < 2 or not stripped.startswith("|") or not stripped.endswith("|"):
        return None
    return [cell.strip() for cell in stripped[1:-1].split("|")]


def _is_table_separator(cells: list[str] | None) -> bool:
    return bool(cells) and all(_TABLE_SEP_CELL.fullmatch(cell) for cell in cells)


def _cell_verdict(cell: str) -> str | None:
    text = cell.strip()
    while True:
        match = _TABLE_VERDICT_CELL.match(text)
        if match is not None:
            return (match.group(1) or match.group(2) or match.group(3)).lower()
        if len(text) > 4 and text.startswith("**") and text.endswith("**"):
            text = text[2:-2].strip()
        elif len(text) > 2 and text.startswith("`") and text.endswith("`"):
            text = text[1:-1].strip()
        else:
            return None


def _comparison_rows(parsed: list[list[str] | None]) -> set[int]:
    """Rows of tables that compare things side by side instead of giving one verdict per criterion.

    Such a table has a header without a verdict column and at least one row with several verdict cells.
    """
    rows: set[int] = set()
    start = 0
    while start < len(parsed):
        end = start
        while end < len(parsed) and parsed[end] is not None:
            end += 1
        if end - start > 2 and _is_table_separator(parsed[start + 1]):
            named = any(_VERDICT_HEADER.search(cell) for cell in parsed[start])
            several = any(
                sum(_cell_verdict(cell) is not None for cell in cells[1:]) > 1 for cells in parsed[start + 2:end]
            )
            if several and not named:
                rows.update(range(start, end))
        start = end + 1
    return rows


def _extract_verdicts(text: str) -> list[str]:
    lines = text.splitlines()
    parsed = [_table_cells(line) for line in lines]
    # One line may be only an overall summary, so a comparison table is left out only next to two or more.
    line_count = sum(cells is None and _VERDICT_LINE.search(line) is not None for line, cells in zip(lines, parsed))
    skipped = _comparison_rows(parsed) if line_count > 1 else set()
    verdicts: list[str] = []
    for index, (line, cells) in enumerate(zip(lines, parsed)):
        if index in skipped:
            continue
        if cells is not None:
            if _is_table_separator(cells):
                continue
            if index + 1 < len(parsed) and _is_table_separator(parsed[index + 1]):
                continue  # table header row
            for cell in cells[1:]:
                verdict = _cell_verdict(cell)
                if verdict is not None:
                    verdicts.append(verdict)
                    break
            continue
        match = _VERDICT_LINE.search(line)
        if match is not None:
            verdicts.append(match.group(1).lower())
    return verdicts


def _read_verdicts(path: Path) -> list[str]:
    with path.open("rb") as stream:
        text = stream.read(VERDICT_READ_LIMIT_BYTES).decode("utf-8", errors="replace")
    return _extract_verdicts(text)


def accepted_label(accepted: dict | None) -> str | None:
    """Say who accepted a verdict and on what grounds. Records from before the surface was kept do not say."""
    if accepted is None:
        return None
    if "surface" not in accepted:
        return "Accepted (source not recorded)"
    if accepted.get("grounds") == "superseded" and accepted.get("superseded_by"):
        artifact_id, _sep, version = str(accepted["superseded_by"]).partition(":")
        return f"Superseded by {artifact_id} v{version}"
    if accepted.get("grounds") == "on_behalf":
        return f"Accepted by coordinator on your behalf: '{accepted.get('user_said', '')}'"
    return "Accepted by the coordinator" if accepted.get("by") == "coordinator" else "Accepted by you"


def verdict_counts(path: Path) -> tuple[int, int]:
    verdicts = _read_verdicts(path)
    return sum(verdict != "pass" for verdict in verdicts), len(verdicts)


def _verdict_reasons(board: Board, conn: sqlite3.Connection, task_id: str) -> dict[str, tuple[str, int]]:
    """A verdict is one line or table row per criterion. Anything other than `pass` (or none) needs a person.

    The agent finishing its work is not the same as the work passing: an attempt can be `succeeded` while the
    verdict says `inconclusive`, and the card must not look done then.
    """
    reasons = {}
    for row in conn.execute(
        "SELECT a.artifact_id, v.version, v.sha256 FROM artifacts a"
        " JOIN artifact_versions v ON v.artifact_id = a.artifact_id"
        " WHERE a.task_id = ? AND a.kind = 'verdict' AND v.version ="
        " (SELECT MAX(version) FROM artifact_versions WHERE artifact_id = a.artifact_id)",
        (task_id,),
    ):
        artifact_id = row["artifact_id"]
        if board.verdict_accepted(artifact_id, row["version"]) is not None:
            continue
        try:
            path = verify_blob(board.store, row["sha256"])
        except (ArtifactMissing, ChecksumMismatch):
            continue  # reported by the artifact health check
        verdicts = _read_verdicts(path)
        total = len(verdicts)
        failed = verdicts.count("fail")
        inconclusive = verdicts.count("inconclusive")
        if not total:
            reason = "verdict has no per-criterion lines"
        elif failed:
            reason = f"verdict: {failed} of {total} criteria failed"
            if inconclusive:
                verb = "needs" if inconclusive == 1 else "need"
                reason += f", {inconclusive} {verb} your judgement"
        elif inconclusive:
            quantity = "1 of 1 criterion needs" if total == 1 else f"{inconclusive} of {total} criteria need"
            reason = f"verdict: {quantity} your judgement"
        else:
            continue
        reasons[artifact_id] = (reason, failed + inconclusive)
    return reasons


def _unhealthy_artifacts(board: Board, conn: sqlite3.Connection, task_id: str) -> list[str]:
    """Reasons for artifacts whose newest version is missing or visibly damaged (size check only)."""
    reasons = []
    for row in conn.execute(
        "SELECT a.name, v.version, v.sha256, v.size_bytes FROM artifacts a JOIN artifact_versions v"
        " ON v.artifact_id = a.artifact_id WHERE a.task_id = ? AND v.version ="
        " (SELECT MAX(version) FROM artifact_versions WHERE artifact_id = a.artifact_id)",
        (task_id,),
    ):
        health = quick_check(board.store, row["sha256"], row["size_bytes"])
        if health != "ok":
            reasons.append(f"artifact {row['name']} v{row['version']} is {health}")
    return reasons


def agent_label(shown: dict) -> str | None:
    """Who is working on an attempt, in a few words: the account and model the board chose, else the agent profile or
    terminal the user picked. None when a pool has not chosen an account yet (nothing was sent)."""
    choice = shown.get("model_choice")
    if choice and choice.get("profile"):
        return f"{choice['profile']} · {choice['model']}" if choice.get("model") else choice["profile"]
    ref = str((shown.get("target") or {}).get("session_ref") or "").partition("@")[0]
    if not ref or ref.startswith("pool:"):
        return None
    return f"{ref} · {shown['actual_model']}" if shown.get("actual_model") else ref


def _step_done(conn: sqlite3.Connection, step_id: str) -> dict | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"step_done:{step_id}",)).fetchone()
    return json.loads(row["value"]) if row else None


def _message_preview(message: dict, limit: int = 90) -> str:
    msg_type = message.get("type")
    subject = str(message.get("subject") or "").strip()
    body = str(message.get("body") or "").strip()
    if msg_type == "escalation":
        raw = subject or body
    else:
        raw = body or subject
    first_line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    collapsed = " ".join(first_line.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "\u2026"


def derive_status(conn: sqlite3.Connection, task_id: str, board: Board | None = None) -> dict:
    steps = conn.execute("SELECT step_id, position, role FROM steps WHERE task_id = ? AND voided_at IS NULL ORDER BY position", (task_id,)).fetchall()
    reasons: list[str] = []
    active_label: str | None = None
    waiting_label: str | None = None  # shown only when no other step is doing something
    active_agent: str | None = None
    holds: dict[str, dict] = {}
    step_states: list[str] = []  # one per step, in order: waiting, running, stalled, attention, done, failed
    done_steps = 0

    for step in steps:
        position = step["position"]
        if step["role"] == "user":
            if _step_done(conn, step["step_id"]) is not None:
                done_steps += 1
                step_states.append("done")
                continue
            needs_decision = all(state == "done" for state in step_states)
            if needs_decision:
                reasons.append(f"step {position}: a decision is needed")
            step_states.append("attention" if needs_decision else "waiting")
            continue
        latest = intents.latest_step_attempt(conn, step["step_id"])
        if latest is None:
            # A step nobody was sent counts as done once someone marked it done by hand, like a user step.
            if _step_done(conn, step["step_id"]) is not None:
                done_steps += 1
                step_states.append("done")
            else:
                step_states.append("waiting")
            continue
        state = latest["state"]
        if state == "failed" and intents.result_acceptance(conn, latest["attempt_id"]):
            done_steps += 1
            step_states.append("done")
            continue
        if state in ACTIVE:
            shown = intents.attempt_view(conn, latest["attempt_id"])
            if shown["held"]:
                holds[shown["attempt_id"]] = shown["held"]
            if shown["peer"] and shown["peer"]["status"] == "waiting":
                waiting_label = waiting_label or f"Waiting for step {shown['peer']['position']}"
            else:
                active_label = active_label or shown["label"]
            active_agent = active_agent or agent_label(shown)
            messages = shown.get("messages") or []
            has_question = any(m.get("type") == "question" for m in messages)
            has_escalation = any(m.get("type") == "escalation" for m in messages)
            if shown["stalled"]:
                step_states.append("attention" if has_question else "stalled")
            elif has_question or has_escalation:
                step_states.append("attention")
            else:
                step_states.append("running")
            limit = peers.limit_hit(conn, step["step_id"])
            if limit is not None:
                reasons.append(f"step {position}: used all its {limit} messages to the other step")
            for msg in messages:
                msg_type = msg.get("type")
                if msg_type == "question":
                    preview = _message_preview(msg)
                    reasons.append(f"step {position}: agent question: {preview}" if preview else f"step {position}: agent question")
                elif intents.is_pause(msg):
                    peer = shown["peer"]
                    also = f"; step {peer['position']} {peer['why']}" if peer and peer["why"] else ""
                    reasons.append(f"step {position}: the agent paused, no result yet{also}")
                elif msg_type == "escalation":
                    preview = _message_preview(msg)
                    reasons.append(
                        f"step {position}: agent escalation: {preview}" if preview else f"step {position}: agent escalation"
                    )
            if shown["stalled"]:
                if shown["stalled"].get("cause") == "quota":
                    reasons.append(f"step {position}: the agent hit a usage limit")
                elif shown["stalled"].get("cause") == "auth":
                    reasons.append(f"step {position}: the agent needs to sign in again")
                elif shown["stalled"].get("cause") == "model":
                    reasons.append(f"step {position}: the agent's model is not available; change the profile's model")
                else:
                    reasons.append(f"step {position}: the agent stopped without finishing")
        elif state == "succeeded":
            checks = intents.attempt_view(conn, latest["attempt_id"])["checks"]
            failed = [c for c in checks if c["status"] == "failed"]
            if failed:
                # The agent said it was done and the program disagrees: the user decides what happens next.
                reasons.append(f"step {position}: check failed: {failed[0]['text']}")
                step_states.append("attention")
            elif any(c["status"] == "pending" for c in checks):
                active_label = active_label or "Checking"
                step_states.append("running")
            else:
                done_steps += 1
                step_states.append("done")
        elif state == "unknown_sent":
            screen = intents.blocked_screen(intents.inbox_info(conn, latest["attempt_id"], state))
            reasons.append(f"step {position}: the agent has not started: answer the {screen} in its Orca terminal"
                           if screen else f"step {position}: not sure it was sent")
            step_states.append("attention")
        elif state in ("failed", "cancelled"):
            reasons.append(f"step {position}: {state}")
            step_states.append("failed")
        if latest["intent_status"] in ("stale", "blocked") and state not in ACTIVE and state != "succeeded":
            reasons.append(f"step {position}: input is {latest['intent_status']}")

    active_label = active_label or waiting_label
    closure = intents.task_closure(conn, task_id)
    verdict_reviews = {}
    if board is not None and closure is None:
        reasons += _unhealthy_artifacts(board, conn, task_id)
        verdict_reviews = _verdict_reasons(board, conn, task_id)
        reasons += [reason for reason, _ in verdict_reviews.values()]

    if closure is not None:
        status = "done"
        reasons = []
    elif reasons:
        status = "needs_user"
    elif active_label is not None:
        status = "in_progress"
    elif steps and done_steps == len(steps):
        status = "done"
    else:
        status = "ready"
    return {
        "status": status,
        "closure": closure,
        "reasons": reasons,
        "verdict_reviews": verdict_reviews,
        "steps_total": len(steps),
        "steps_done": done_steps,
        "active_label": active_label,
        "active_agent": active_agent,
        "held": holds or None,
        "step_states": step_states,
    }


def step_is_done(conn: sqlite3.Connection, task_id: str, step_id: str, board: Board | None = None) -> bool:
    """True when the step counts as done on its card."""
    live = [r["step_id"] for r in conn.execute(
        "SELECT step_id FROM steps WHERE task_id = ? AND voided_at IS NULL ORDER BY position", (task_id,))]
    if step_id not in live:
        return False
    return derive_status(conn, task_id, board)["step_states"][live.index(step_id)] == "done"


def board_overview(
    board: Board, repo_id: str | None = None, needs_user_only: bool = False, query: str | None = None
) -> dict:
    conn = board.store.conn
    repos = [
        {"repo_id": r["repo_id"], "display_name": r["display_name"], "kind": r["kind"]}
        for r in conn.execute("SELECT repo_id, display_name, kind FROM repos ORDER BY display_name, repo_id")
    ]
    names = {r["repo_id"]: r["display_name"] for r in repos}
    columns: dict[str, list[dict]] = {name: [] for name in COLUMNS}
    needle = (query or "").strip().lower()
    needs_user = 0  # before the search: it must not say that nothing waits for the user
    rows = conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC, seq DESC").fetchall()
    for task in rows:
        if repo_id and task["repo_id"] != repo_id:
            continue
        derived = derive_status(conn, task["task_id"], board)
        needs_user += derived["status"] == "needs_user"
        if needs_user_only and derived["status"] != "needs_user":
            continue
        haystack = " ".join([task["title"], task["task_id"], names.get(task["repo_id"], ""), *derived["reasons"]]).lower()
        if needle and needle not in haystack:
            reviews = derived["verdict_reviews"]
            if not reviews or not any(
                row["artifact_id"] in reviews and needle in row["name"].lower()
                for row in conn.execute(
                    "SELECT artifact_id, name FROM artifacts WHERE task_id = ? AND kind = 'verdict'",
                    (task["task_id"],),
                )
            ):
                continue
        columns[derived["status"]].append(
            {
                "task_id": task["task_id"],
                "title": task["title"],
                "repo_id": task["repo_id"],
                "repo_name": names.get(task["repo_id"], ""),
                "status": derived["status"],
                "closure": derived["closure"],
                "reasons": derived["reasons"],
                "revision": task["revision"],
                "updated_at": task["updated_at"],
                "steps_total": derived["steps_total"],
                "steps_done": derived["steps_done"],
                "active_label": derived["active_label"],
                "agent": derived["active_agent"],
                "step_states": derived["step_states"],
                "peer_activity": peers.activity(conn, task["task_id"]),
                "held": derived["held"],
            }
        )
    return {
        "repos": repos,
        "columns": columns,
        "counts": {name: len(cards) for name, cards in columns.items()},
        "needs_user_total": needs_user,
    }


TEXT_PREVIEW_EXTENSIONS = (".md", ".markdown", ".txt", ".diff", ".patch", ".json", ".log", ".yaml", ".yml")
TEXT_PREVIEW_KINDS = frozenset({"plan", "research_note", "verdict", "doc_update", "diff"})


def is_text_previewable(name: str, kind: str) -> bool:
    """Return True when a non-CSV artifact should offer and serve an inline text preview."""
    lowered = name.lower()
    if lowered.endswith(".csv"):
        return False
    return lowered.endswith(TEXT_PREVIEW_EXTENSIONS) or kind.lower() in TEXT_PREVIEW_KINDS


def _artifact_actions(name: str, kind: str, anchors: list[dict]) -> list[str]:
    actions = ["download"]
    if name.lower().endswith(".csv"):
        actions.insert(0, "open_csv")
    elif is_text_previewable(name, kind):
        actions.insert(0, "open_text")
    if anchors:
        actions.append("view_cells")  # only offered when the source coordinates are known
    return actions


def card_detail(board: Board, task_id: str) -> dict:
    conn = board.store.conn
    task = board.get_task(task_id)
    derived = derive_status(conn, task_id, board)
    repo = conn.execute("SELECT display_name FROM repos WHERE repo_id = ?", (task["repo_id"],)).fetchone()

    steps = []
    capabilities = board.step_capabilities(task_id)
    for step in task["steps"]:
        latest = conn.execute(
            "SELECT intent_key, status FROM dispatch_intents WHERE step_id = ? ORDER BY rowid DESC LIMIT 1",
            (step["step_id"],),
        ).fetchone()
        newest_attempt = intents.latest_step_attempt(conn, step["step_id"])
        if newest_attempt is not None and (latest["status"] != "waiting" or newest_attempt["state"] == "failed"):
            latest = newest_attempt
        earlier = conn.execute(
            "SELECT a.attempt_id FROM attempts a JOIN dispatch_intents i ON i.intent_key = a.intent_key"
            " WHERE i.step_id = ? AND i.intent_key != ? ORDER BY a.seq",
            (step["step_id"], latest["intent_key"]),
        ).fetchall() if latest else []
        steps.append({
            **step,
            "intent": intents.intent_view(conn, latest["intent_key"]) if latest else None,
            "earlier_attempts": [  # of sends before the one in `intent`
                {key: view[key] for key in ("attempt_id", "state", "label")}
                for view in (intents.attempt_view(conn, row["attempt_id"]) for row in earlier)
            ],
            "done": _step_done(conn, step["step_id"]),
            "edit": capabilities[step["step_id"]],
            "peer_usage": peers.usage(conn, step["step_id"]) if step["peer_step_id"] else None,
        })

    artifacts = []
    for artifact in task["artifacts"]:
        artifact_id = artifact["artifact_id"]
        version = artifact["latest_version"]
        verdict_reason, reason_count = derived["verdict_reviews"].get(artifact_id, (None, 0))
        versions = [
            {
                "version": v["version"],
                "sha256": v["sha256"],
                "size_bytes": v["size_bytes"],
                "attempt_id": v["attempt_id"],
                "created_by": v["created_by"],
                "created_at": v["created_at"],
                "anchors": json.loads(v["anchors_json"]) if v["anchors_json"] else [],
            }
            for v in conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? ORDER BY version", (artifact["artifact_id"],)
            )
        ]
        newest = versions[-1]["anchors"] if versions else []
        health = "unchecked"
        if versions and versions[-1]["size_bytes"] <= HEALTH_HASH_LIMIT_BYTES:
            try:
                verify_blob(board.store, versions[-1]["sha256"])
                health = "ok"
            except (ArtifactMissing, OSError):  # gone, or the system will not open it
                health = "missing"
            except ChecksumMismatch:
                health = "corrupt"
        accepted = board.verdict_accepted(artifact_id, version) if artifact["kind"] == "verdict" else None
        artifacts.append(
            {
                "artifact_id": artifact["artifact_id"],
                "name": artifact["name"],
                "kind": artifact["kind"],
                "latest_version": artifact["latest_version"],
                "attempt_id": versions[-1]["attempt_id"] if versions else None,
                "created_by": versions[-1]["created_by"] if versions else None,
                "health": health,
                "versions": versions,
                "actions": _artifact_actions(artifact["name"], artifact["kind"], newest),
                "accepted": accepted,
                "accepted_label": accepted_label(accepted),
                "verdict_reason": verdict_reason,
                "verdict_reason_count": reason_count,
            }
        )

    decisions = [
        {"revision": d["revision"], "text": d["text"], "created_by": d["created_by"], "created_at": d["created_at"]}
        for d in conn.execute("SELECT * FROM decisions WHERE task_id = ? ORDER BY revision", (task_id,))
    ]
    comments = [
        {
            "comment_id": c["comment_id"],
            "author": c["author"],
            "author_kind": c["author_kind"],
            "body": c["body"],
            "created_at": c["created_at"],
        }
        for c in conn.execute("SELECT * FROM comments WHERE task_id = ? ORDER BY comment_id", (task_id,))
    ]
    return {
        "task": {
            "task_id": task["task_id"],
            "title": task["title"],
            "repo_id": task["repo_id"],
            "repo_name": repo["display_name"] if repo else "",
            "status": derived["status"],
            "closure": derived["closure"],
            "reasons": derived["reasons"],
            "revision": task["revision"],
        },
        "steps": steps,
        "artifacts": artifacts,
        "decisions": decisions,
        "comments": comments,
        "peer_messages": board.peer_messages(task_id),
        "peer_overlaps": peers.overlaps(conn, board.store, steps),
        "checks": board.repo_checks(task_id),
    }


def attempt_detail(board: Board, attempt_id: str) -> dict:
    """Compact view of one attempt for user-side polling, reusing `intents.attempt_view`."""
    view = intents.attempt_view(board.store.conn, attempt_id)
    last = view["events"][-1] if view["events"] else None
    worktree = view["worktree"]
    return {
        "attempt_id": view["attempt_id"],
        "task_id": view["task_id"],
        "step_id": view["step_id"],
        "state": view["state"],
        "held": view["held"],
        "number": view["number"],
        "last_event": None if last is None else {"to": last["to"], "evidence": last["evidence"], "at": last["at"]},
        "messages": view["messages"],
        "artifacts": view["artifacts"],
        "worktree": (
            None
            if worktree is None
            else {
                "state": worktree["state"],
                "name": worktree["name"],
                "diff_artifact_id": worktree["diff_artifact_id"],
                **({"untracked": worktree["untracked"]} if "untracked" in worktree else {}),
                **({"diff_base_commit": worktree["diff_base_commit"]} if "diff_base_commit" in worktree else {}),
            }
        ),
    }
