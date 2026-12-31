"""Command line entry point. Errors go to stderr as JSON with exit code 2."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .board import ACCEPTANCE_CHECKS, ARTIFACT_KINDS, ROLES, Board
from .errors import BoardError, InvalidInput

DEFAULT_HOME = "~/.agent-handoff"


def _reserve_percentage(value: str) -> float:
    message = "expected a whole percentage from 0 to 99"
    try:
        percentage = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    if not 0 <= percentage <= 99:
        raise argparse.ArgumentTypeError(message)
    return percentage / 100


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-handoff")
    parser.add_argument("--home", default=os.environ.get("AGENT_HANDOFF_HOME", DEFAULT_HOME), help="data directory")
    groups = parser.add_subparsers(dest="group", required=True)

    task = groups.add_parser("task").add_subparsers(dest="action", required=True)
    create = task.add_parser("create")
    create.add_argument("--repo", required=True, help="any path inside the repo or folder")
    create.add_argument("--title", required=True)
    create.add_argument("--event-id")
    create.add_argument("--no-workspace", action="store_true", help="do not open the repo as an Orca workspace")
    bind = task.add_parser("bind")
    bind.add_argument("--task", required=True)
    bind.add_argument("--adapter", required=True)
    bind.add_argument("--session", required=True)
    show = task.add_parser("show")
    show.add_argument("--task", required=True)
    rename = task.add_parser("rename", help="change a card's title")
    rename.add_argument("--task", required=True)
    rename.add_argument("--title", required=True)
    rename.add_argument("--event-id")

    step = groups.add_parser("step").add_subparsers(dest="action", required=True)
    edit_step = step.add_parser("edit", help="change a step's title; role and acceptance too while it was never sent")
    edit_step.add_argument("--task", required=True)
    edit_step.add_argument("--step", required=True)
    edit_step.add_argument("--title")
    edit_step.add_argument("--role", choices=ROLES)
    edit_step.add_argument("--accept", action="append", default=None, help="TEXT:human (replaces the list)")
    edit_step.add_argument("--accept-run", action="append", default=None, help="replaces the list, with machine commands")
    edit_step.add_argument("--event-id")
    remove_step = step.add_parser("remove", help="erase a never-sent step, or void one that was sent")
    remove_step.add_argument("--task", required=True)
    remove_step.add_argument("--step", required=True)
    remove_step.add_argument("--reason", default="")
    remove_step.add_argument("--event-id")
    move_step = step.add_parser("move", help="swap a never-sent step with its neighbour")
    move_step.add_argument("--task", required=True)
    move_step.add_argument("--step", required=True)
    move_step.add_argument("--direction", required=True, choices=("up", "down"))
    move_step.add_argument("--event-id")
    add_step = step.add_parser("add")
    add_step.add_argument("--task", required=True)
    add_step.add_argument("--title", required=True)
    add_step.add_argument("--role", required=True, choices=ROLES)
    add_step.add_argument("--accept", action="append", default=[], help="TEXT:machine or TEXT:human")
    add_step.add_argument("--accept-run", action="append", default=[],
                          help="'TEXT|COMMAND ARGS': a machine criterion the board runs itself after the attempt succeeds")
    add_step.add_argument("--max-loops", type=int, default=2)
    done_step = step.add_parser("done")
    done_step.add_argument("--task", required=True)
    done_step.add_argument("--step", required=True)
    done_step.add_argument("--note", default="")
    done_step.add_argument("--by", default="user")
    done_step.add_argument("--event-id")

    artifact = groups.add_parser("artifact").add_subparsers(dest="action", required=True)
    add = artifact.add_parser("add")
    add.add_argument("--task", required=True)
    add.add_argument("--file", required=True)
    add.add_argument("--kind", required=True, choices=ARTIFACT_KINDS)
    add.add_argument("--name")
    add.add_argument("--attempt")
    add.add_argument("--by", default="unknown")
    add.add_argument("--event-id")
    export = artifact.add_parser("export")
    export.add_argument("--artifact", required=True)
    export.add_argument("--version", type=int, required=True)
    export.add_argument("--to", required=True, help="directory to copy the verified file into, under its own name")
    open_cmd = artifact.add_parser("open")
    open_cmd.add_argument("--artifact", required=True)
    open_cmd.add_argument("--version", type=int)
    open_cmd.add_argument("--attempt")
    decision = groups.add_parser("decision").add_subparsers(dest="action", required=True)
    add_decision = decision.add_parser("add")
    add_decision.add_argument("--task", required=True)
    add_decision.add_argument("--text", required=True)
    add_decision.add_argument("--step")
    add_decision.add_argument("--by", default="user")
    add_decision.add_argument("--event-id")

    intent = groups.add_parser("intent").add_subparsers(dest="action", required=True)
    submit = intent.add_parser("submit")
    submit.add_argument("--task", required=True)
    submit.add_argument("--step", required=True)
    submit.add_argument("--adapter", required=True)
    submit.add_argument("--session", required=True)
    submit.add_argument("--expect", action="append", default=[], help="KEY=VALUE the target must match")
    submit.add_argument("--tier", choices=("auto", "strong", "balanced", "fast"), help="model tier, for an agent profile that lists models by tier")
    submit.add_argument("--input", action="append", default=[], help="ARTIFACT_ID:VERSION or name:ARTIFACT_NAME")
    submit.add_argument("--decision-revision", type=int)
    submit.add_argument("--producer")
    submit.add_argument("--inherit-producer-inputs", action="store_true",
                        help="also give this step the inputs the producer received (for a verifier)")
    submit.add_argument("--by", default="user")
    submit.add_argument("--event-id")
    show_intent = intent.add_parser("show")
    show_intent.add_argument("--key", required=True)

    attempt = groups.add_parser("attempt").add_subparsers(dest="action", required=True)
    show_attempt = attempt.add_parser("show")
    show_attempt.add_argument("--attempt", required=True)
    complete = attempt.add_parser("complete")
    complete.add_argument("--attempt", required=True)
    complete.add_argument("--outcome", required=True, choices=("succeeded", "failed"))
    complete.add_argument("--note", default="")
    complete.add_argument("--by", default="agent")
    abandon = attempt.add_parser("abandon", help="cancel a queued or stalled attempt")
    abandon.add_argument("--attempt", required=True)
    resend = attempt.add_parser("resend")
    resend.add_argument("--intent", required=True)
    resend.add_argument("--confirm-unknown", action="store_true")
    resend.add_argument("--by", default="user")
    resend.add_argument("--event-id")

    note = groups.add_parser("note").add_subparsers(dest="action", required=True)
    add_note = note.add_parser("add")
    add_note.add_argument("--repo", required=True, help="any path inside the repo")
    add_note.add_argument("--kind", required=True, choices=("convention", "tool"))
    add_note.add_argument("--key", required=True)
    add_note.add_argument("--summary", required=True)
    add_note.add_argument("--doc", help="document inside the repo that holds the details")
    add_note.add_argument("--evidence-artifact")
    add_note.add_argument("--run", help="approved command and arguments for a tool note with a check: key (no shell)")
    add_note.add_argument("--by", default="user")
    list_notes = note.add_parser("list")
    list_notes.add_argument("--task", required=True)

    backup = groups.add_parser("backup").add_subparsers(dest="action", required=True)
    make_backup = backup.add_parser("create")
    make_backup.add_argument("--dest", required=True)
    make_backup.add_argument("--git-bundles", action="store_true")
    check_backup = backup.add_parser("verify")
    check_backup.add_argument("--src", required=True)

    restore = groups.add_parser("restore")
    restore.add_argument("--src", required=True)
    restore.add_argument("--map", action="append", default=[], help="REPO_ID=NEW_PATH")

    worktree = groups.add_parser("worktree").add_subparsers(dest="action", required=True)
    remove_worktree = worktree.add_parser("remove")
    remove_worktree.add_argument("--attempt", required=True)
    remove_worktree.add_argument("--discard-ignored", action="store_true",
                                 help="remove the working copy even if unsaved Git-ignored files remain")
    worktree.add_parser("sweep")

    repo = groups.add_parser("repo", help="per-repo configuration kept on the board side").add_subparsers(
        dest="repo_group", required=True
    )
    copy_rules_cmd = repo.add_parser("copy-rules", help="show or validate copy-rules.json").add_subparsers(
        dest="action", required=True
    )
    show_rules = copy_rules_cmd.add_parser("show", help="print copy-rules.json (all repos or one repo)")
    show_rules.add_argument("--repo", help="repo id or path inside a repo")
    check_rules = copy_rules_cmd.add_parser("check", help="validate copy-rules.json and cache ignore rules")
    check_rules.add_argument("--repo", help="repo id or path inside a repo")

    serve = groups.add_parser("serve")
    serve.add_argument("--port", type=int, default=8765, help="0 picks a free port")
    serve.add_argument("--no-dispatch", action="store_true", help="only record intents; never send")
    serve.add_argument("--no-workspace", action="store_true", help="do not open a card's repo as an Orca workspace")
    serve.add_argument("--print-url", action="store_true",
                       help="print the board URL for --port with the stored token, then exit without starting")

    groups.add_parser("doctor", help="run read-only environment and board diagnostics")
    demo = groups.add_parser("demo", help="start a throwaway seeded board in a temporary folder")
    demo.add_argument("--port", type=int, default=8765, help="0 picks a free port")

    dispatch = groups.add_parser("dispatch").add_subparsers(dest="action", required=True)
    for name in ("pause", "resume", "status"):
        dispatch.add_parser(name)
    for name in ("run", "recover", "observe", "collect"):
        command = dispatch.add_parser(name)
        command.add_argument("--adapter", default="orca-terminal", choices=("orca-terminal", "orca-orchestration", "subprocess"))
        if name == "recover":
            command.add_argument("--lease-seconds", type=float, default=60.0)
    remote = groups.add_parser("remote", help="report back to a running board service over HTTP (what dispatched agents use)")
    remote_groups = remote.add_subparsers(dest="remote_group", required=True)
    for group_name, actions in (("artifact", ("add", "get")), ("attempt", ("complete",)), ("peer", ("send",))):
        actions_parser = remote_groups.add_parser(group_name).add_subparsers(dest="action", required=True)
        for action in actions:
            command = actions_parser.add_parser(action)
            command.add_argument("--url", help="the service address (or set AGENT_HANDOFF_URL)")
            command.add_argument("--token", help="the token for this attempt (or set AGENT_HANDOFF_TOKEN)")
            if (group_name, action) == ("artifact", "add"):
                command.add_argument("--attempt", required=True)
                command.add_argument("--file", required=True)
                command.add_argument("--kind", required=True, choices=ARTIFACT_KINDS)
                command.add_argument("--name")
            if (group_name, action) == ("artifact", "get"):
                command.add_argument("--artifact", required=True)
                command.add_argument("--version", type=int, required=True)
                command.add_argument("--name")
                command.add_argument("--to", required=True)
            if (group_name, action) == ("peer", "send"):
                command.add_argument("--attempt", required=True)
                command.add_argument("--body", required=True, help="the message for the agent on the paired step")
            if (group_name, action) == ("attempt", "complete"):
                command.add_argument("--attempt", required=True)
                command.add_argument("--outcome", required=True, choices=("succeeded", "failed"))
                command.add_argument("--note", default="")
    _add_board_parser(groups)
    session = groups.add_parser("session", help="agent terminals driven by hand in Orca, and their cards").add_subparsers(dest="action", required=True)
    session.add_parser("list", help="agent terminals, each with its card or none")
    make_card = session.add_parser("card", help="make a card for a terminal that has none")
    make_card.add_argument("--handle", required=True)
    make_card.add_argument("--title")
    report = groups.add_parser("report").add_subparsers(dest="action", required=True)
    report.add_parser("models", help="per model: attempts, outcomes, time and the quota the work used")
    usage_cmd = report.add_parser("usage", help="hand actions per card, attempt outcomes by role, turnaround and errors")
    usage_cmd.add_argument("--url", help="verify stale sessions through the running service at this URL")
    usage_cmd.add_argument("--repo", help="only this repo id")
    usage_cmd.add_argument("--since", help="only events from this UTC date or time on, for example 2026-12-01")
    agent = groups.add_parser("agent").add_subparsers(dest="action", required=True)
    agent.add_parser("list")
    add_agent = agent.add_parser("add")
    add_agent.add_argument("--name", required=True)
    add_agent.add_argument("--agent-cli", help="agent CLI id, for example codex, claude or antigravity")
    add_agent.add_argument("--orca-agent", dest="orca_agent", help=argparse.SUPPRESS)
    add_agent.add_argument("--host", default="orca", choices=("orca", "subprocess"), help="where the agent runs (default: orca)")
    add_agent.add_argument("--launch", default="new", choices=("new", "terminal"))
    add_agent.add_argument("--model")
    add_agent.add_argument("--effort")
    add_agent.add_argument("--terminal-title")
    add_agent.add_argument("--launch-command", help="start the agent with this command when no terminal exists")
    add_agent.add_argument("--launch-arg", action="append", default=[], help="extra CLI word for a subprocess profile (repeatable, at most 12; use --launch-arg=--flag for leading '-')")
    add_agent.add_argument("--account", help="label of the login behind this profile; never a secret")
    add_agent.add_argument("--expires-on", help="YYYY-MM-DD, the first day the agent is not usable")
    add_agent.add_argument("--fallback-model", action="append", default=[], help="model to use when the previous one hits its quota (repeatable, in order)")
    add_agent.add_argument("--preset", choices=("antigravity",), help="list models by tier for this kind of agent")
    add_agent.add_argument("--pool", help="name of a pool of interchangeable accounts; send to pool:<name> to let the board pick the account")
    add_agent.add_argument("--quota-command", help="single word that reads this account's quota (and launches headless antigravity; default: agy, or the first word of --launch-command)")
    add_agent.add_argument("--hold-for-quota", action="store_true", help="hold queued Codex work until quota is available")
    add_agent.add_argument("--max-active", type=int, default=1, help="active attempt limit (1 to 10) when holding for quota")
    add_agent.add_argument("--reserve-five-hour", type=_reserve_percentage, help="5-hour quota reserve (0 to 99 percent)")
    add_agent.add_argument("--reserve-weekly", type=_reserve_percentage, help="weekly quota reserve (0 to 99 percent)")
    add_agent.add_argument("--note", default="")
    add_agent.add_argument("--replace", action="store_true")
    for name in ("remove", "enable", "disable", "unblock", "check", "route"):
        command = agent.add_parser(name)
        command.add_argument("--name", required=True)
        if name == "check":
            command.add_argument("--today", help="YYYY-MM-DD, for testing expiry")
        if name == "route":
            command.add_argument("--role", choices=("planner", "researcher", "implementer", "verifier", "recorder"))
            command.add_argument("--tier", choices=("auto", "strong", "balanced", "fast"))
            command.add_argument("--model", help="only this model id or family, as in board send --model")
        if name == "unblock":
            command.add_argument("--model", help="lift the pause on this model only (default: every pause on the profile)")
    suggest = agent.add_parser("suggest", help="list this profile first on the board page for steps with these roles")
    suggest.add_argument("--name", required=True)
    suggest_roles = suggest.add_mutually_exclusive_group(required=True)
    suggest_roles.add_argument("--role", action="append", help="repeatable; replaces the roles set before",
                               choices=("planner", "researcher", "implementer", "verifier", "recorder"))
    suggest_roles.add_argument("--clear", action="store_true", help="stop suggesting this profile")
    return parser


def _add_board_common_args(command: argparse.ArgumentParser, *, write: bool = False) -> None:
    command.add_argument("--url", default=argparse.SUPPRESS,
                         help="the service address (or set AGENT_HANDOFF_URL; default http://127.0.0.1:8765)")
    command.add_argument("--home", default=argparse.SUPPRESS,
                         help="data directory holding service.json (or set AGENT_HANDOFF_HOME)")
    if write:
        command.add_argument("--event-id", help="override the deterministic idempotency event_id")


def _add_board_parser(groups: argparse._SubParsersAction) -> None:
    from . import board_client

    board = groups.add_parser("board", help="drive the running board service over HTTP (for coordinators)")
    board.add_argument("--url", default=None,
                       help="the service address (or set AGENT_HANDOFF_URL; default http://127.0.0.1:8765)")
    board_groups = board.add_subparsers(dest="board_group", required=True)

    card = board_groups.add_parser("card").add_subparsers(dest="action", required=True)
    card_create = card.add_parser("create", help="create a card through the service")
    card_create.add_argument("--repo", required=True, help="path inside the repo or folder (resolved to absolute)")
    card_create.add_argument("--title", required=True)
    card_create.add_argument("--no-workspace", action="store_true", help="do not open the repo as an Orca workspace")
    _add_board_common_args(card_create, write=True)
    card_rename = card.add_parser("rename", help="change a card's title")
    card_rename.add_argument("--task", required=True)
    card_rename.add_argument("--title", required=True)
    _add_board_common_args(card_rename, write=True)
    card_show = card.add_parser("show", help="show a card detail view")
    card_show.add_argument("--task", required=True)
    _add_board_common_args(card_show)
    card_close = card.add_parser("close", help="close a card with a reason")
    card_close.add_argument("--task", required=True)
    card_close.add_argument("--note", required=True)
    _add_board_common_args(card_close, write=True)
    card_reopen = card.add_parser("reopen", help="undo an explicit card closure")
    card_reopen.add_argument("--task", required=True)
    _add_board_common_args(card_reopen, write=True)

    lesson = board_groups.add_parser("lesson", help="what a card taught, for later cards of the same repo").add_subparsers(
        dest="action", required=True)
    lesson_signals = lesson.add_parser("signals", help="the problems a card recorded (no model call)")
    lesson_signals.add_argument("--task", required=True)
    _add_board_common_args(lesson_signals)
    lesson_draft = lesson.add_parser("draft", help="save the card's one lesson; it is not used until approved")
    lesson_draft.add_argument("--task", required=True)
    lesson_draft.add_argument("--signal", required=True, help="a code from `lesson signals` that this lesson prevents")
    lesson_draft.add_argument("--summary", required=True, help="one instruction, at most 300 characters")
    lesson_draft.add_argument("--role", choices=[r for r in ROLES if r != "user"], help="only steps of this role get it")
    lesson_draft.add_argument("--days", type=int, help="days it stays in prompts after approval (default 60)")
    _add_board_common_args(lesson_draft, write=True)
    lesson_list = lesson.add_parser("list", help="every lesson, and later cards where its signal came back")
    lesson_list.add_argument("--repo", help="only this repo id")
    _add_board_common_args(lesson_list)
    for name, text in (("approve", "use the lesson in later prompts"), ("reject", "drop a draft"),
                       ("retire", "stop using an approved lesson")):
        decision = lesson.add_parser(name, help=text)
        decision.add_argument("--lesson", required=True)
        decision.add_argument("--user-said", default=None, metavar="TEXT",
                              help="the user's own words (required to approve)")
        _add_board_common_args(decision, write=True)

    step = board_groups.add_parser("step").add_subparsers(dest="action", required=True)
    step_add = step.add_parser(
        "add",
        help="add a step to a card (custom commands stay CLI-only: use `step add --accept-run`, or pick an approved one with --accept-check)",
    )
    step_add.add_argument("--task", required=True)
    step_add.add_argument("--title", required=True)
    step_add.add_argument("--role", required=True, choices=ROLES)
    step_add.add_argument(
        "--accept",
        action="append",
        default=[],
        help="TEXT:human (custom commands stay CLI-only: use `step add --accept-run`)",
    )
    step_add.add_argument(
        "--accept-check",
        action="append",
        default=[],
        help="'TEXT|check:NAME': a machine criterion using an approved repo check command",
    )
    _add_board_common_args(step_add, write=True)
    step_edit = step.add_parser("edit", help="change a step's title; role and acceptance too while it was never sent")
    step_edit.add_argument("--task", required=True)
    step_edit.add_argument("--step", required=True)
    step_edit.add_argument("--title")
    step_edit.add_argument("--role", choices=ROLES)
    step_edit.add_argument("--accept", action="append", default=None, help="TEXT:human (replaces the list)")
    step_edit.add_argument("--accept-check", action="append", default=None, help="'TEXT|check:NAME' (replaces the list)")
    _add_board_common_args(step_edit, write=True)
    step_remove = step.add_parser("remove", help="erase a never-sent step, or void one that was sent")
    step_remove.add_argument("--task", required=True)
    step_remove.add_argument("--step", required=True)
    step_remove.add_argument("--reason", default="")
    _add_board_common_args(step_remove, write=True)
    step_move = step.add_parser("move", help="swap a never-sent step with its neighbour")
    step_move.add_argument("--task", required=True)
    step_move.add_argument("--step", required=True)
    step_move.add_argument("--direction", required=True, choices=("up", "down"))
    _add_board_common_args(step_move, write=True)
    step_done = step.add_parser("done", help="mark a user step done, or (with --note) a step nobody was sent")
    step_done.add_argument("--task", required=True)
    step_done.add_argument("--step", required=True)
    step_done.add_argument("--note", default="")
    _add_board_common_args(step_done, write=True)

    step_peer = step.add_parser("peer", help="let two never-sent steps message each other while they run")
    step_peer.add_argument("--task", required=True)
    step_peer.add_argument("--step", required=True)
    peer_choice = step_peer.add_mutually_exclusive_group(required=True)
    peer_choice.add_argument("--with", dest="other", metavar="STEP", help="the other step")
    peer_choice.add_argument("--clear", action="store_true", help="undo the pair")
    peer_choice.add_argument("--allow-more", type=int, metavar="N", help="let the step send N more messages")
    peer_choice.add_argument("--messages", action="store_true", help="list the messages of the card")
    _add_board_common_args(step_peer, write=True)

    send = board_groups.add_parser("send", help="record a decision and dispatch a step over HTTP")
    send.add_argument("--task", required=True)
    send.add_argument("--step", required=True)
    send.add_argument("--target", required=True, help="agent profile name or pool:<name>")
    send.add_argument("--isolation", required=True, choices=("head", "working_tree", "head_with_diffs", "none"))
    send.add_argument("--tier", choices=("auto", "strong", "balanced", "fast"))
    send.add_argument("--model", help="use only this model id or family (for example gemini); never fall back to another")
    send_text = send.add_mutually_exclusive_group(required=True)
    send_text.add_argument("--text", help="decision and instruction text")
    send_text.add_argument("--text-file", help="path to a UTF-8 file with the decision text")
    send.add_argument("--input", action="append", default=[], help="ARTIFACT_ID:VERSION (repeatable)")
    send.add_argument("--no-inputs", action="store_true", help="send with no input artifacts instead of server defaults")
    send.add_argument("--exclude", action="append", default=[], metavar="PATH",
                      help="leave a repository-relative path out of working-tree changes (repeatable)")
    _add_board_common_args(send, write=True)

    resend = board_groups.add_parser("resend", help="start a new attempt for a failed or cancelled send")
    resend.add_argument("--attempt", required=True)
    _add_board_common_args(resend, write=True)

    withdraw = board_groups.add_parser("withdraw", help="cancel a queued attempt over HTTP")
    withdraw.add_argument("--attempt", required=True)
    _add_board_common_args(withdraw)

    wait = board_groups.add_parser("wait", help="poll an attempt until finished, open message, or timeout")
    wait.add_argument("--attempt", required=True)
    wait.add_argument("--timeout", type=float, default=1800.0, help="seconds to wait before timing out (default: 1800)")
    wait.add_argument("--interval", type=float, default=10.0, help="seconds between polls (default: 10)")
    wait.add_argument("--seen", action="append", default=[], metavar="MESSAGE_ID",
                      help="a message you already acted on: keep waiting past it (repeatable)")
    _add_board_common_args(wait)

    quota = board_groups.add_parser("quota", help="show account quota or wait for an account to have room")
    quota.add_argument("--account", help="account name (case-insensitive)")
    quota.add_argument("--wait", action="store_true", help="wait for the selected account to have room")
    quota.add_argument("--timeout", type=float, default=board_client.DEFAULT_QUOTA_TIMEOUT,
                       help="seconds to wait before timing out (default: %(default)g)")
    quota.add_argument("--interval", type=float, default=board_client.DEFAULT_QUOTA_INTERVAL,
                       help="seconds between polls (default: %(default)g)")
    quota.add_argument("--min-five-hour", type=float, default=board_client.DEFAULT_MIN_FIVE_HOUR,
                       help="minimum 5-hour quota percent (default: %(default)g)")
    quota.add_argument("--min-weekly", type=float, default=board_client.DEFAULT_MIN_WEEKLY,
                       help="minimum weekly quota percent (default: %(default)g)")
    _add_board_common_args(quota)

    reply = board_groups.add_parser("reply", help="reply to an open agent question or escalation")
    reply.add_argument("--attempt", required=True)
    reply.add_argument("--message", required=True)
    reply_text = reply.add_mutually_exclusive_group(required=True)
    reply_text.add_argument("--text", help="reply text")
    reply_text.add_argument("--text-file", help="path to a UTF-8 file with the reply text")
    _add_board_common_args(reply, write=True)

    sessions = board_groups.add_parser("sessions").add_subparsers(dest="action", required=True)
    cleanup = sessions.add_parser("cleanup", help="preview leftover worker sessions, or reconcile them with --apply")
    cleanup.add_argument("--apply", action="store_true", help="clear confirmed stale marks and release eligible workers")
    _add_board_common_args(cleanup)

    wt = board_groups.add_parser("worktree").add_subparsers(dest="action", required=True)
    wt_remove = wt.add_parser("remove", help="remove a finished attempt's working copy")
    wt_remove.add_argument("--attempt", required=True)
    wt_remove.add_argument("--discard-ignored", action="store_true",
                           help="remove the working copy even if unsaved Git-ignored files remain")
    _add_board_common_args(wt_remove, write=True)

    art = board_groups.add_parser("artifact").add_subparsers(dest="action", required=True)
    art_apply = art.add_parser("apply", help="apply a diff artifact to the card's repository checkout")
    art_apply.add_argument("--artifact", required=True)
    art_apply.add_argument("--version", type=int, required=True)
    art_apply.add_argument("--check", action="store_true", help="check whether the diff would apply without writing")
    _add_board_common_args(art_apply, write=True)
    art_accept = art.add_parser("accept", help="accept a verdict artifact version")
    art_accept.add_argument("--artifact", required=True)
    art_accept.add_argument("--version", type=int, required=True)
    art_accept.add_argument("--note", default="")
    art_accept.add_argument("--superseded-by", default=None, metavar="A-n:v",
                            help="a later verdict on the same card that passed in full or was accepted")
    art_accept.add_argument("--user-said", default=None, metavar="TEXT",
                            help="the user's own words approving this verdict, quoted on the card")
    _add_board_common_args(art_accept, write=True)
    art_get = art.add_parser("get", help="download an artifact from the service")
    art_get.add_argument("--artifact", required=True)
    art_get.add_argument("--version", type=int, help="artifact version (default: latest)")
    art_get.add_argument("--attempt", help="latest version submitted by this attempt")
    art_get.add_argument("--output", help="write to a new file (default: raw content on stdout)")
    _add_board_common_args(art_get)

    accept_result = board_groups.add_parser("accept", help="accept the result of a failed attempt")
    accept_result.add_argument("--attempt", required=True)
    accept_result.add_argument("--note", default="")
    accept_result.add_argument("--keep-worktree", action="store_true", help="keep the attempt's working copy open")
    _add_board_common_args(accept_result, write=True)

    check = board_groups.add_parser("check").add_subparsers(dest="action", required=True)
    rerun = check.add_parser("rerun", help="queue a machine check to run again")
    accept = check.add_parser("accept", help="accept a failed machine check")
    accept.add_argument("--note", default="")
    approve = check.add_parser("approve", help="record that a person approved a human criterion")
    approve.add_argument("--note", default="")
    for command in (rerun, accept, approve):
        command.add_argument("--attempt", required=True)
        command.add_argument("--index", type=int, required=True, help="zero-based criterion index")
        _add_board_common_args(command)
        command.add_argument("--event-id", help="reuse this id when retrying the same action")


def _open_workspace(board: Board, repo_id: str) -> dict:
    """Open the card's repo in Orca. Orca missing or failing is a status in the answer, never an error."""
    from .orca_cli import OrcaCli
    from .workspace import WorkspaceOpener

    try:
        return WorkspaceOpener(board, OrcaCli()).ensure(repo_id)
    except Exception as error:  # noqa: BLE001
        return {"status": "unavailable", "repo_id": repo_id, "code": getattr(error, "code", "error")}


def _read_text_arg(text: str | None, text_file: str | None) -> str:
    if text is not None and text_file is not None:
        raise InvalidInput("give either --text or --text-file, not both")
    if text is not None:
        return text
    if text_file is None:
        raise InvalidInput("give --text or --text-file")
    path = Path(text_file).expanduser()
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise InvalidInput(f"cannot read --text-file {text_file!r}: {error.strerror or error}") from None


def _run_board(args: argparse.Namespace) -> dict | bytes:
    from . import board_client

    if args.board_group == "sessions":
        return {"sessions": list(board_client.cleanup_sessions(args.url, args.home, apply=args.apply))}
    if args.board_group == "card":
        if args.action == "create":
            return board_client.create_card(args.url, args.home, args.repo, args.title, event_id=args.event_id,
                                            open_workspace=not args.no_workspace)
        if args.action == "rename":
            return board_client.rename_card(args.url, args.home, args.task, args.title, event_id=args.event_id)
        if args.action in ("close", "reopen"):
            return board_client.set_card_closure(
                args.url, args.home, args.task, args.action, note=getattr(args, "note", None), event_id=args.event_id,
            )
        return board_client.show_card(args.url, args.home, args.task)
    if args.board_group == "lesson":
        if args.action == "signals":
            return board_client.card_signals(args.url, args.home, args.task)
        if args.action == "draft":
            return board_client.draft_lesson(args.url, args.home, args.task, args.summary, args.signal,
                                             role=args.role, days=args.days, event_id=args.event_id)
        if args.action == "list":
            return board_client.list_lessons(args.url, args.home, args.repo)
        return board_client.decide_lesson(args.url, args.home, args.lesson, args.action,
                                          user_said=args.user_said, event_id=args.event_id)
    if args.board_group == "step":
        if args.action == "add":
            return board_client.add_step(
                args.url, args.home, args.task, args.title, args.role,
                _parse_acceptance(args.accept) + _parse_acceptance_check(args.accept_check),
                event_id=args.event_id,
            )
        if args.action == "edit":
            acceptance = None
            if args.accept is not None or args.accept_check is not None:
                acceptance = _parse_acceptance(args.accept or []) + _parse_acceptance_check(args.accept_check or [])
            return board_client.update_step(args.url, args.home, args.task, args.step, title=args.title,
                                            role=args.role, acceptance=acceptance, event_id=args.event_id)
        if args.action == "remove":
            return board_client.remove_step(args.url, args.home, args.task, args.step, args.reason, event_id=args.event_id)
        if args.action == "move":
            return board_client.move_step(args.url, args.home, args.task, args.step, args.direction, event_id=args.event_id)
        if args.action == "peer":
            if args.messages:
                return board_client.peer_messages(args.url, args.home, args.task)
            if args.allow_more is not None:
                return board_client.allow_peer_messages(
                    args.url, args.home, args.task, args.step, args.allow_more, event_id=args.event_id)
            return board_client.peer_step(args.url, args.home, args.task, args.step, args.other, event_id=args.event_id)
        return board_client.done_step(args.url, args.home, args.task, args.step, note=args.note, event_id=args.event_id)
    if args.board_group == "send":
        if args.no_inputs and args.input:
            raise InvalidInput("cannot combine --input with --no-inputs")
        inputs = [] if args.no_inputs else (_parse_inputs(args.input) if args.input else None)
        text = _read_text_arg(args.text, args.text_file)
        return board_client.send_step(
            args.url, args.home, args.task, args.step, args.target, args.isolation, text,
            tier=args.tier, model=args.model, inputs=inputs, exclude=args.exclude, event_id=args.event_id,
        )
    if args.board_group == "resend":
        return board_client.resend_attempt(args.url, args.home, args.attempt, event_id=args.event_id)
    if args.board_group == "withdraw":
        return board_client.withdraw_attempt(args.url, args.home, args.attempt)
    if args.board_group == "wait":
        return board_client.wait_attempt(args.url, args.home, args.attempt, timeout=args.timeout, interval=args.interval,
                                         seen=args.seen)
    if args.board_group == "quota":
        return board_client.quota(
            args.url, args.home, account=args.account, wait=args.wait, timeout=args.timeout,
            interval=args.interval, min_five_hour=args.min_five_hour, min_weekly=args.min_weekly,
        )
    if args.board_group == "reply":
        text = _read_text_arg(args.text, args.text_file)
        return board_client.reply_attempt(
            args.url, args.home, args.attempt, args.message, text, event_id=args.event_id
        )
    if args.board_group == "worktree" and args.action == "remove":
        return board_client.remove_worktree(
            args.url, args.home, args.attempt,
            discard_ignored=args.discard_ignored, event_id=args.event_id,
        )
    if args.board_group == "artifact" and args.action == "get":
        return board_client.get_artifact(
            args.url, args.home, args.artifact, args.version, args.output, attempt=args.attempt,
        )
    if args.board_group == "artifact" and args.action == "apply":
        return board_client.apply_artifact(
            args.url, args.home, args.artifact, args.version, event_id=args.event_id, check=args.check,
        )
    if args.board_group == "artifact" and args.action == "accept":
        return board_client.accept_artifact(
            args.url, args.home, args.artifact, args.version, note=args.note, event_id=args.event_id,
            superseded_by=args.superseded_by, user_said=args.user_said,
        )
    if args.board_group == "accept":
        return board_client.accept_result(
            args.url, args.home, args.attempt, note=args.note, keep_worktree=args.keep_worktree, event_id=args.event_id,
        )
    if args.board_group == "check":
        return board_client.update_check(
            args.url, args.home, args.attempt, args.index, args.action,
            note=getattr(args, "note", ""), event_id=args.event_id,
        )
    raise BoardError(f"unknown command: board {args.board_group}")


def _run_repo(args: argparse.Namespace) -> dict:
    from . import copy_rules

    if args.repo_group == "copy-rules":
        if args.action == "show":
            rules = copy_rules.load_copy_rules(args.home)
            path = str(copy_rules.rules_path(args.home))
            if args.repo:
                repo_id, _ = copy_rules.resolve_repo_arg(args.home, args.repo)
                entry = rules.for_repo(repo_id)
                return {
                    "path": path,
                    "exists": rules.exists,
                    "version": rules.version,
                    "repo_id": repo_id,
                    "rules": entry.to_json() if entry is not None else None,
                }
            return {"path": path, "exists": rules.exists, **rules.to_json()}
        if args.action == "check":
            if args.repo:
                repo_id, checkout = copy_rules.resolve_repo_arg(args.home, args.repo)
                extra = {repo_id: checkout} if checkout is not None else None
                return copy_rules.validate_copy_rules(args.home, checkouts=extra, repo_id=repo_id)
            return copy_rules.validate_copy_rules(args.home)
    raise BoardError(f"unknown command: repo {args.repo_group}")


def _run_agent(args: argparse.Namespace) -> dict:
    from datetime import date

    from .agents import ANTIGRAVITY_PRESET, AgentProfile, AgentRegistry

    registry = AgentRegistry(Path(args.home).expanduser() / "agents.json")
    if args.action == "list":
        return {"agents": [p.to_json() for p in registry.list()]}
    if args.action == "add":
        agent_cli = args.agent_cli
        if args.orca_agent is not None:
            if agent_cli is not None and agent_cli != args.orca_agent:
                raise InvalidInput("--agent-cli and --orca-agent disagree")
            agent_cli = args.orca_agent
        if not agent_cli:
            raise InvalidInput("--agent-cli is required")
        reserves = {"reserve_five_hour": args.reserve_five_hour, "reserve_weekly": args.reserve_weekly}
        profile = AgentProfile.from_json({
            "name": args.name, "agent_cli": agent_cli, "host": args.host, "launch": args.launch, "model": args.model,
            "effort": args.effort, "terminal_title": args.terminal_title, "launch_command": args.launch_command,
            "launch_args": args.launch_arg, "account": args.account, "fallback_models": args.fallback_model,
            "quota_command": args.quota_command, "pool": args.pool,
            **(ANTIGRAVITY_PRESET if args.preset == "antigravity" else {}),
            "expires_on": args.expires_on, "note": args.note,
            "hold_for_quota": args.hold_for_quota, "max_active": args.max_active,
            **{name: value for name, value in reserves.items() if value is not None},
        })
        preserve = (*(name for name, value in reserves.items() if value is None), "suggest_for")
        return registry.add(profile, replace=args.replace, preserve_reserves=preserve).to_json()
    if args.action == "remove":
        registry.remove(args.name)
        return {"removed": args.name}
    if args.action in ("enable", "disable"):
        registry.set_enabled(args.name, args.action == "enable")
        return registry.get(args.name).to_json()
    if args.action == "route":
        from .orca_cli import OrcaCli
        from .orca_worker_transport import OrcaWorkerTransport

        return OrcaWorkerTransport(OrcaCli(), registry).preview(args.name, args.role, args.tier, args.model)
    if args.action == "suggest":
        registry.set_suggested(args.name, args.role or [])
        return registry.get(args.name).to_json()
    if args.action == "unblock":
        registry.clear_blocked(args.name, model=args.model)
        return registry.get(args.name).to_json()
    try:
        today = date.fromisoformat(args.today) if args.today else None
    except ValueError as error:
        raise BoardError(f"--today must be YYYY-MM-DD: {error}") from error
    return registry.require_usable(args.name, today=today).to_json()


def _parse_pairs(values: list[str]) -> dict:
    pairs = {}
    for value in values:
        key, sep, rest = value.partition("=")
        if not sep or not key:
            raise BoardError(f"expected KEY=VALUE, got {value!r}")
        pairs[key] = rest
    return pairs


def _parse_inputs(values: list[str]) -> list[dict]:
    refs = []
    for value in values:
        if value.startswith("name:"):
            refs.append({"artifact_name": value[len("name:"):]})
            continue
        artifact_id, sep, version = value.rpartition(":")
        if not sep or not version.isdigit():
            raise BoardError(f"--input expects ARTIFACT_ID:VERSION or name:ARTIFACT_NAME, got {value!r}")
        refs.append({"artifact_id": artifact_id, "version": int(version)})
    return refs


def _parse_acceptance_run(values: list[str]) -> list[dict]:
    """--accept-run "TEXT|COMMAND ARG...": a machine criterion the board runs itself (no shell)."""
    import shlex

    items = []
    for value in values:
        text, sep, command = value.partition("|")
        if not sep or not text.strip() or not command.strip():
            raise BoardError(f"--accept-run expects 'TEXT|COMMAND ARGS', got {value!r}")
        try:
            run = shlex.split(command)
        except ValueError as error:
            raise BoardError(f"--accept-run command is not valid: {error}") from error
        items.append({"text": text.strip(), "check": "machine", "run": run})
    return items


def _parse_acceptance_check(values: list[str]) -> list[dict]:
    """--accept-check "TEXT|check:NAME": a machine criterion referencing an approved repo check."""
    items = []
    for value in values:
        text, sep, command = value.partition("|")
        if not sep or not text.strip() or not command.strip():
            raise BoardError(f"--accept-check expects 'TEXT|check:NAME', got {value!r}")
        items.append({"text": text.strip(), "check": "machine", "command": command.strip()})
    return items


def _parse_acceptance(values: list[str]) -> list[dict]:
    items = []
    for value in values:
        text, _, check = value.rpartition(":")
        if not text or check not in ACCEPTANCE_CHECKS:
            raise BoardError(f"--accept expects TEXT:machine or TEXT:human, got {value!r}")
        items.append({"text": text, "check": check})
    return items


_HELD_LOCKS: list = []  # kept for the life of this command


def _known_checkout(db_path: Path) -> str | None:
    """A folder of a repository this board knows that still exists: where the board's own Orca terminal opens.
    Read through a separate read-only connection, so it is safe from any thread of the service."""
    import sqlite3

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT path FROM checkouts ORDER BY checkout_id").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return next((row[0] for row in rows if row[0] and Path(row[0]).is_dir()), None)


def _make_dispatcher(board: Board, home: str, lock: bool = True, remote_url: str | None = None, sender=None, quota=None):
    # Imported here so the plain task and artifact commands never need an Orca installation.
    from .agents import AgentRegistry
    from .dispatch import Dispatcher
    from .orca_cli import OrcaCli
    from .orca_terminal import OrcaTerminalTransport
    from .orca_worker_transport import OrcaWorkerTransport
    from .prompts import ContextPrompt
    from .subprocess_transport import SubprocessTransport

    if lock:
        # A command that runs dispatch passes is the only process doing so; a dispatching service holds this too.
        from .process_lock import DispatcherLock

        held = DispatcherLock(home)
        held.acquire()
        _HELD_LOCKS.append(held)
    home_path = Path(home).expanduser()
    registry = AgentRegistry(home_path / "agents.json")
    cli = OrcaCli(sender=sender)
    transports = {
        "orca-terminal": OrcaTerminalTransport(cli),
        "orca-orchestration": OrcaWorkerTransport(
            cli, registry, namespace=board.instance_id(), quota=quota
        ),
        "subprocess": SubprocessTransport(
            registry, namespace=board.instance_id(), quota=quota
        ),
    }
    from .worktree_manager import GitWorktreeHost, OrcaWorktreeHost, WorktreeManager

    git_host = GitWorktreeHost(Path(home).expanduser() / "worktrees")
    orca_host = OrcaWorktreeHost(cli)
    return Dispatcher(
        board, transports, prompt_builder=ContextPrompt(board, remote_url=remote_url),
        worktrees=WorktreeManager(
            board, namespace=board.instance_id(), git_host=git_host, orca_host=orca_host,
        ),
        # Seconds of host-reported idleness before an unfinished attempt is shown as "agent stopped".
        stall_after_seconds=float(os.environ.get("AGENT_HANDOFF_STALL_AFTER_SECONDS", "300")),
    )


def _run_dispatch(board: Board, args: argparse.Namespace) -> dict:
    dispatcher = _make_dispatcher(board, args.home)
    if args.action == "run":
        handled = []
        while (view := dispatcher.run_once()) is not None:
            handled.append({"attempt_id": view["attempt_id"], "state": view["state"]})
        return {"handled": handled}
    if args.action == "recover":
        resolved = dispatcher.recover(lease_seconds=args.lease_seconds)
        return {"resolved": [{"attempt_id": v["attempt_id"], "state": v["state"]} for v in resolved]}
    if args.action == "collect":
        moved = [{"attempt_id": v["attempt_id"], "state": v["state"]} for v in dispatcher.collect_completions()]
        dispatcher.record_quota()
        dispatcher.record_models()
        dispatcher.manage_lanes()
        dispatcher.run_checks()
        released = [{"attempt_id": v["attempt_id"]} for v in dispatcher.manage_sessions()]
        cleaned = [{"attempt_id": r["attempt_id"]} for r in dispatcher.manage_worktrees()]
        stalled = [{"attempt_id": v["attempt_id"]} for v in dispatcher.watch_stalls()]
        messages = [{"attempt_id": v["attempt_id"]} for v in dispatcher.watch_inbox()]
        return {"moved": moved, "released": released, "worktrees_removed": cleaned,
                "newly_stalled": stalled, "inbox_messages": messages}
    upgraded = dispatcher.observe_progress()
    return {"upgraded": [{"attempt_id": v["attempt_id"], "state": v["state"]} for v in upgraded]}


def _run_serve(args: argparse.Namespace) -> dict:
    import signal
    import threading

    from .agent_quota import CodexQuotaReader, QuotaReader
    from .agents import AgentRegistry
    from .service import AgentHandoffService, orca_sessions_provider, orca_targets_provider

    if args.print_url:
        from . import board_signin

        token = board_signin.load_or_create(args.home)
        return {
            "url": f"http://127.0.0.1:{args.port}/#token={token}",
            "quota_url": f"http://127.0.0.1:{args.port}/quota#token={token}",
            "port": args.port,
        }

    from .orca_cli import OrcaCli
    from .sender_terminal import SenderTerminal, discard_typed_input

    sender = None
    sender_lock = threading.Lock()

    def sender_handle() -> str | None:
        # Only Orca commands that need `--from` resolve the board's sender.
        nonlocal sender
        with sender_lock:
            if sender is None:
                sender = SenderTerminal(
                    OrcaCli(require_sender=False), Path(args.home).expanduser() / "sender-terminal.json",
                    default_worktree=lambda: _known_checkout(service.board.store.db_path),
                )
        return sender.handle()

    quota = QuotaReader()

    def make_dispatcher(board: Board):
        # the service itself holds the lock, and agents it dispatches report back to it over HTTP
        return _make_dispatcher(
            board, args.home, lock=False, remote_url=service.origin, sender=sender_handle, quota=quota
        )

    def open_workspace(repo_id: str) -> dict:
        with service._operation_board() as board:
            return _open_workspace(board, repo_id)

    registry = AgentRegistry(Path(args.home).expanduser() / "agents.json")
    service = AgentHandoffService(
        Path(args.home).expanduser(), port=args.port,
        targets_provider=orca_targets_provider(
            registry, quota=quota, repo_for_path=lambda path: service.repo_id_for_path(path)
        ),
        agent_registry=registry,
        quota_reader=quota,
        codex_quota_reader=CodexQuotaReader(),
        sessions_provider=orca_sessions_provider(),
        dispatcher_factory=make_dispatcher, auto_dispatch=not args.no_dispatch,
        collect_interval=0.0 if args.no_dispatch else 15.0, persistent_token=True,
        workspace_opener=None if args.no_workspace or os.environ.get("AGENT_HANDOFF_NO_WORKSPACE")
        else open_workspace,
    )
    service.board.instance_id()
    service.start()
    print(json.dumps({"ok": True, "result": {
        "url": service.launch_url,
        "quota_url": service.quota_launch_url,
        "port": service.port,
        "sending": not args.no_dispatch,
    }}), flush=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with discard_typed_input():
        stop.wait()
        service.stop()
    return {"stopped": True}


def run(argv: list[str]) -> dict | bytes:
    return _run_args(build_parser().parse_args(argv))


def _run_args(args: argparse.Namespace) -> dict | bytes:
    if args.group == "serve":
        return _run_serve(args)
    if args.group == "doctor":
        from .doctor import run_doctor

        return run_doctor(args.home)
    if args.group == "demo":
        from .demo import run_demo

        return run_demo(port=args.port)
    if args.group == "agent":
        return _run_agent(args)
    if args.group == "repo":
        return _run_repo(args)
    if args.group == "remote":
        from . import remote_client

        if (args.remote_group, args.action) == ("artifact", "add"):
            return remote_client.add_artifact(args.url, args.token, args.attempt, args.file, args.kind, args.name)
        if (args.remote_group, args.action) == ("artifact", "get"):
            return remote_client.get_artifact(args.url, args.token, args.artifact, args.version, args.name, args.to)
        if (args.remote_group, args.action) == ("peer", "send"):
            return remote_client.send_peer_message(args.url, args.token, args.attempt, args.body)
        return remote_client.complete_attempt(args.url, args.token, args.attempt, args.outcome, args.note)
    if args.group == "board":
        return _run_board(args)
    if args.group == "restore":
        from .backup import restore_backup

        return restore_backup(args.src, args.home, _parse_pairs(args.map))
    if args.group == "backup" and args.action == "verify":
        from .backup import verify_backup

        report = verify_backup(args.src)
        return {"ok": report["ok"], "problems": report["problems"]}
    board = Board(Path(args.home))
    board.usage.default = ("coordinator", "cli")
    try:
        if args.group == "session":
            from .orca_cli import OrcaCli
            from .sessions import create_card_from_session, list_sessions

            rows = OrcaCli().call("terminal", "list").get("terminals") or []
            if args.action == "list":
                return {"sessions": list_sessions(board, rows)}
            row = next((r for r in rows if r.get("handle") == args.handle), None)
            if row is None:
                raise BoardError(f"no such session: {args.handle!r}")
            return create_card_from_session(board, row, args.title)
        if (args.group, args.action) == ("report", "usage"):
            from .usage_report import usage_report

            observations = None
            if args.url:
                from .board_client import cleanup_sessions

                observations = {row["attempt_id"]: row for row in cleanup_sessions(args.url, args.home)}
            return usage_report(board, repo_id=args.repo, since=args.since, session_observations=observations)
        if (args.group, args.action) == ("report", "models"):
            from .model_report import model_report

            return model_report(board)
        if (args.group, args.action) == ("task", "create"):
            created = board.create_task(args.repo, args.title, event_id=args.event_id)
            if not args.no_workspace and not os.environ.get("AGENT_HANDOFF_NO_WORKSPACE"):
                created["workspace"] = _open_workspace(board, created["repo_id"])
            return created
        if (args.group, args.action) == ("task", "bind"):
            return board.bind_session(args.task, args.adapter, args.session)
        if (args.group, args.action) == ("task", "show"):
            return board.get_task(args.task)
        if (args.group, args.action) == ("step", "add"):
            return board.add_step(
                args.task, args.title, args.role, _parse_acceptance(args.accept) + _parse_acceptance_run(args.accept_run),
                max_loops=args.max_loops
            )
        if (args.group, args.action) == ("task", "rename"):
            return board.rename_task(args.task, args.title, event_id=args.event_id)
        if (args.group, args.action) == ("step", "edit"):
            acceptance = None
            if args.accept is not None or args.accept_run is not None:
                acceptance = _parse_acceptance(args.accept or []) + _parse_acceptance_run(args.accept_run or [])
            return board.update_step(args.task, args.step, title=args.title, role=args.role,
                                     acceptance=acceptance, event_id=args.event_id)
        if (args.group, args.action) == ("step", "remove"):
            return board.remove_step(args.task, args.step, reason=args.reason, event_id=args.event_id)
        if (args.group, args.action) == ("step", "move"):
            return board.move_step(args.task, args.step, args.direction, event_id=args.event_id)
        if (args.group, args.action) == ("step", "done"):
            return board.complete_user_step(
                args.task, args.step, created_by=args.by, note=args.note, event_id=args.event_id
            )
        if (args.group, args.action) == ("artifact", "add"):
            return board.add_artifact(
                args.task, args.file, args.kind, name=args.name, created_by=args.by,
                event_id=args.event_id, attempt_id=args.attempt,
            )
        if (args.group, args.action) == ("artifact", "export"):
            return board.export_artifact(args.artifact, args.version, args.to)
        if (args.group, args.action) == ("artifact", "open"):
            return board.open_artifact(args.artifact, version=args.version, attempt_id=args.attempt)
        if (args.group, args.action) == ("decision", "add"):
            return board.record_decision(
                args.task, args.text, created_by=args.by, event_id=args.event_id, step_id=args.step
            )
        if (args.group, args.action) == ("intent", "submit"):
            target = {"adapter": args.adapter, "session_ref": args.session}
            if args.expect:
                target["expect"] = _parse_pairs(args.expect)
            if args.tier:
                target["tier"] = args.tier
            return board.submit_intent(
                args.task, args.step, target, inputs=_parse_inputs(args.input),
                decision_revision=args.decision_revision, producer_intent=args.producer,
                inherit_producer_inputs=args.inherit_producer_inputs,
                created_by=args.by, event_id=args.event_id,
            )
        if (args.group, args.action) == ("intent", "show"):
            return board.get_intent(args.key)
        if (args.group, args.action) == ("attempt", "show"):
            return board.get_attempt(args.attempt)
        if (args.group, args.action) == ("attempt", "abandon"):
            done = _make_dispatcher(board, args.home).abandon_stalled(args.attempt)
            return {"attempt_id": done["attempt_id"], "state": done["state"]}
        if (args.group, args.action) == ("attempt", "complete"):
            evidence = {"via": "cli", "by": args.by}
            if args.note:
                evidence["note"] = args.note[:500]
            return board.complete_attempt(args.attempt, args.outcome, evidence)
        if (args.group, args.action) == ("attempt", "resend"):
            return board.resend(
                args.intent, created_by=args.by, confirm_unknown=args.confirm_unknown, event_id=args.event_id
            )
        if args.group == "note" and args.action == "add":
            run_argv = None
            if args.run is not None:
                import shlex

                try:
                    run_argv = shlex.split(args.run)
                except ValueError as error:
                    raise InvalidInput(f"--run command is not valid: {error}") from error
            return board.add_repo_note(
                args.repo, args.kind, args.key, args.summary, doc_relpath=args.doc,
                evidence_artifact_id=args.evidence_artifact, created_by=args.by, run=run_argv,
            )
        if args.group == "note" and args.action == "list":
            return {"notes": board.repo_knowledge(args.task)}
        if args.group == "backup" and args.action == "create":
            from .backup import create_backup

            manifest = create_backup(board, args.dest, git_bundles=args.git_bundles)
            return {"problems": manifest["problems"], "blobs": len(manifest["blobs"]), "repos": len(manifest["repos"])}
        if args.group == "dispatch" and args.action in ("pause", "resume"):
            return board.set_dispatch_enabled(args.action == "resume")
        if args.group == "dispatch" and args.action == "status":
            return {"dispatch_enabled": board.dispatch_enabled()}
        if args.group == "dispatch":
            return _run_dispatch(board, args)
        if args.group == "worktree":
            manager = _make_dispatcher(board, args.home).worktrees
            if args.action == "remove":
                row = manager.remove(args.attempt, discard_ignored=args.discard_ignored)
                return {"attempt_id": args.attempt, "state": row["state"]}
            return {"removed": [{"attempt_id": r["attempt_id"]} for r in manager.sweep()]}
        raise BoardError(f"unknown command: {args.group} {args.action}")
    finally:
        board.close()


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    try:
        args = build_parser().parse_args(raw_argv)
        if args.group == "board" and args.board_group == "sessions":
            from .board_client import cleanup_sessions

            for row in cleanup_sessions(args.url, args.home, apply=args.apply):
                line = f"{row['task_id']} {row['attempt_id']} | {row['mark']} | {row['host']} | {row['action']}"
                # An older service does not send worktree_hold.
                held = row.get("worktree_hold") or ""
                if held and held != "working copy is missing":
                    held = f"working copy held: {held}"
                notes = "; ".join(note for note in (row["reason"], held) if note)
                print(f"{line} ({notes})" if notes else line, flush=True)
            return 0
        result = _run_args(args)
    except BoardError as error:
        print(json.dumps({"ok": False, "error": {"code": error.code, "message": error.message}}), file=sys.stderr)
        return 2
    if isinstance(result, bytes):
        sys.stdout.buffer.write(result)
        return 0
    if args.group == "doctor":
        ok = not any(c.get("status") == "fail" for c in result["checks"])
        print(json.dumps({"ok": ok, "result": result}, sort_keys=True))
        return 0 if ok else 1
    if args.group == "repo" and args.repo_group == "copy-rules" and args.action == "check":
        ok = bool(result.get("ok"))
        print(json.dumps({"ok": ok, "result": result}, sort_keys=True))
        return 0 if ok else 1
    if args.group == "board" and args.board_group in ("wait", "quota"):
        ok = result.get("reason") != "timeout"
        print(json.dumps({"ok": ok, "result": result}, sort_keys=True))
        return 0 if ok else 3
    if (args.group == "board" and args.board_group == "artifact" and args.action == "apply" and args.check):
        print(json.dumps({"ok": result["would_apply"], "result": result}, sort_keys=True))
        return 0 if result["would_apply"] else 2
    print(json.dumps({"ok": True, "result": result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
