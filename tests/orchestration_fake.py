"""A stand-in `orca` for the orchestration commands, shaped like the output observed on Orca 1.4.261.

Plugs into OrcaCli as the runner. It keeps runs, tasks and dispatches in memory so a transport can be
driven through send, reconcile and completion without a real Orca.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from support import SRC  # noqa: F401

from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import RunResult


class FakeOrchestration:
    rewrite_titles_to = None

    def __init__(self):
        self.runs: list[dict] = []  # newest first, like the host
        self.tasks: dict[str, list[dict]] = {}
        self.dispatches: dict[str, dict] = {}
        self.terminals: list[dict] = []
        self.deliveries: dict[str, int] = {}
        self.releases: list[str] = []
        self.closed: list[str] = []
        self.stops: list[str] = []
        self.fail_stop_code: str | None = None
        self.calls: list[list[str]] = []
        self.start_state = "ready"  # what worker-start reports
        self.lose_start_reply = False  # record the worker, then time out
        self.created_terminal_noise = 0  # noisy reads a freshly created terminal produces before it settles
        self.created_terminal_tail: list = []  # tail lines a freshly created terminal reports on `terminal read`
        self.created_terminal_identity_delay = 0  # `terminal list` polls before a new terminal reports its agentIdentity
        self.dismiss_banner_noise = 0  # noisy reads produced after Escape dismisses a startup banner
        self.keep_banner_after_escape = False  # keep "esc to dismiss" in tail even after Escape is sent
        self.terminal_sends: list[dict] = []  # recorded `terminal send` calls
        self.initial_dispatch_tail: list = []  # optional initial tail on newly created dispatches
        self.workspaces: Path | None = None  # set to enable the `worktree` commands (real git worktrees)
        self.worktrees: list[dict] = []
        self.lose_worktree_create_reply = False  # create it, then time out
        self.fail_start_code: str | None = None  # refuse the start with a host error
        self.fail_inbox_code: str | None = None
        self.inbox_messages: dict[str, list[dict]] = {}
        self.replies: list[dict] = []
        self.sent_messages: list[dict] = []
        self._msg_seq = 0
        self._counter = 0

    def _next(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._counter:04d}"

    def add_terminal(self, handle: str, title: str, identity: str, connected=True, writable=True,
                     worktree_path: str = "/work/repo", noisy_reads: int = 0,
                     tail: list | None = None, identity_delay: int = 0) -> None:
        # noisy_reads: how many `terminal read` calls still see new output (a start-up spinner, a busy agent)
        self.terminals.append({"handle": handle, "title": title,
                               "agentIdentity": None if identity_delay > 0 else identity,
                               "pending_identity": identity, "identity_delay": identity_delay,
                               "connected": connected, "writable": writable, "worktreePath": worktree_path,
                               "noisy_reads": noisy_reads, "cursor": 10, "tail": list(tail or [])})

    def set_terminal_tail(self, handle: str, lines: list) -> None:
        terminal = next(t for t in self.terminals if t["handle"] == handle)
        terminal["tail"] = list(lines)

    def created_terminals(self) -> list[list[str]]:
        return [c for c in self.calls if c[1:3] == ["terminal", "create"]]

    def set_activity(self, dispatch_id: str, activity: str, liveness: str = "live") -> None:
        self.dispatches[dispatch_id]["activity"] = activity
        self.dispatches[dispatch_id]["liveness"] = liveness

    def set_tail(self, dispatch_id: str, lines: list) -> None:
        """What `worker-read --source terminal` returns as the last output rows of the worker's terminal."""
        self.dispatches[dispatch_id]["tail"] = list(lines)

    def read_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[1:3] == ["orchestration", "worker-read"]]

    def set_state(self, dispatch_id: str, state: str, stage: str | None = None) -> None:
        self.dispatches[dispatch_id]["state"] = state
        if state in ("succeeded", "failed"):
            self.dispatches[dispatch_id]["activity"] = "idle"
        if stage is not None:
            self.dispatches[dispatch_id]["stage"] = stage
        else:
            self.dispatches[dispatch_id].pop("stage", None)

    def start_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[1:3] == ["orchestration", "worker-start"]]

    def add_inbox_message(
        self,
        run_id: str,
        msg_type: str,
        body: str,
        *,
        dispatch_id: str | None = None,
        task_id: str | None = None,
        subject: str = "",
        message_id: str | None = None,
        thread_id: str | None = None,
        to_handle: str | None = None,
        from_handle: str = "term_worker",
        read: int = 0,
        created_at: str = "2026-12-01T10:00:00Z",
    ) -> dict:
        self._msg_seq += 1
        mid = message_id or self._next("msg")
        tid = f"thr_{mid}" if thread_id is None else thread_id
        payload = {}
        if task_id:
            payload["taskId"] = task_id
        if dispatch_id:
            payload["dispatchId"] = dispatch_id
        record = {
            "id": mid,
            "type": msg_type,
            "from_handle": from_handle,
            "to_handle": f"run:{run_id}" if to_handle is None else to_handle,
            "run_id": run_id,
            "thread_id": tid,
            "sequence": self._msg_seq,
            "subject": subject,
            "body": body,
            "payload": json.dumps(payload),
            "created_at": created_at,
            "read": read,
        }
        self.inbox_messages.setdefault(run_id, []).append(record)
        return record

    def __call__(self, argv: list[str], timeout_s: float) -> RunResult:
        self.calls.append(argv)
        args = argv[1:-1]
        command = " ".join(args[:2])
        handler = {
            "terminal list": self._terminal_list,
            "terminal create": self._terminal_create,
            "terminal read": self._terminal_read,
            "terminal send": self._terminal_send,
            "terminal close": self._terminal_close,
            "orchestration run-create": self._run_create,
            "orchestration run-list": self._run_list,
            "orchestration run-show": self._run_show,
            "orchestration worker-start": self._worker_start,
            "orchestration task-list": self._task_list,
            "orchestration dispatch-show": self._dispatch_show,
            "orchestration worker-show": self._worker_show,
            "orchestration worker-read": self._worker_read,
            "orchestration worker-release": self._worker_release,
            "orchestration worker-stop": self._worker_stop,
            "orchestration inbox": self._inbox,
            "orchestration reply": self._reply,
            "orchestration send": self._send,
            "worktree list": self._worktree_list,
            "worktree create": self._worktree_create,
            "worktree rm": self._worktree_rm,
        }.get(command)
        if handler is None:
            return self._error("unknown_command", f"fake does not implement {command!r}")
        return handler(self._options(args[2:]))

    @staticmethod
    def _options(args: list[str]) -> dict:
        options = {}
        for index, token in enumerate(args):
            if token in ("--keep-open", "--force", "--delete-branch", "--full", "--enter"):
                options[token[2:]] = "1"
            elif token.startswith("--") and index + 1 < len(args):
                options[token[2:]] = args[index + 1]
        return options

    def _ok(self, result: dict) -> RunResult:
        return RunResult(0, json.dumps({"ok": True, "result": result}), "")

    def _error(self, code: str, message: str) -> RunResult:
        return RunResult(1, json.dumps({"ok": False, "error": {"code": code, "message": message}}), "")

    def _terminal_list(self, _o: dict) -> RunResult:
        rows = []
        for t in self.terminals:
            row = {
                k: v for k, v in t.items()
                if k not in ("noisy_reads", "cursor", "tail", "identity_delay", "pending_identity")
            }
            if t.get("identity_delay", 0) > 0:
                row["agentIdentity"] = None
                t["identity_delay"] -= 1
                if t["identity_delay"] == 0:
                    t["agentIdentity"] = t["pending_identity"]
            rows.append(row)
        return self._ok({"terminals": rows})

    def _terminal_create(self, o: dict) -> RunResult:
        handle = f"term_new_{len(self.terminals) + 1}"
        # Observed: a terminal running the agy TUI takes the title "agy2" whatever title it was created with.
        o = {**o, "title": self.rewrite_titles_to or o["title"]}
        selector = o.get("worktree", "current")
        path = selector[len("path:"):] if selector.startswith("path:") else "/work/repo"
        self.add_terminal(handle, o["title"], o.get("identity", "antigravity"), worktree_path=path,
                          noisy_reads=self.created_terminal_noise, tail=self.created_terminal_tail,
                          identity_delay=self.created_terminal_identity_delay)
        return self._ok({"terminal": {"handle": handle}})

    def _terminal_close(self, o: dict) -> RunResult:
        before = len(self.terminals)
        self.terminals[:] = [t for t in self.terminals if t["handle"] != o["terminal"]]
        if len(self.terminals) == before:
            return self._error("terminal_not_found", "no such terminal")
        self.closed.append(o["terminal"])
        return self._ok({"close": {"handle": o["terminal"]}})

    def _terminal_read(self, o: dict) -> RunResult:
        terminal = next((t for t in self.terminals if t["handle"] == o["terminal"]), None)
        if terminal is None:
            return self._error("terminal_not_found", "no such terminal")
        if terminal["noisy_reads"] > 0:
            terminal["noisy_reads"] -= 1
            terminal["cursor"] += 1
        result = {"handle": terminal["handle"], "status": "running",
                  "latestCursor": str(terminal["cursor"])}
        if "limit" in o or terminal.get("tail"):
            limit = int(o.get("limit", 50))
            result["tail"] = list(terminal.get("tail") or [])[-limit:]
        return self._ok({"terminal": result})

    def _terminal_send(self, o: dict) -> RunResult:
        terminal = next((t for t in self.terminals if t["handle"] == o.get("terminal")), None)
        if terminal is None:
            return self._error("terminal_not_found", "no such terminal")
        record = {"terminal": terminal["handle"], "text": o.get("text", ""), "enter": "enter" in o}
        self.terminal_sends.append(record)
        if record["text"] == "\x1b" and not record["enter"]:
            if not self.keep_banner_after_escape:
                terminal["tail"] = [
                    line for line in terminal.get("tail") or []
                    if "esc to dismiss" not in str(line).lower()
                ]
            if self.dismiss_banner_noise:
                terminal["noisy_reads"] = max(terminal["noisy_reads"], self.dismiss_banner_noise)
        return self._ok({"send": {"accepted": True}})

    def _run_create(self, o: dict) -> RunResult:
        run_id = self._next("run")
        self.runs.insert(0, {"id": run_id, "objective": o["objective"]})
        self.tasks[run_id] = []
        return self._ok({"runId": run_id})

    def _run_list(self, _o: dict) -> RunResult:
        return self._ok({"runs": self.runs})

    def _run_show(self, o: dict) -> RunResult:
        run = next((r for r in self.runs if r["id"] == o["id"]), None)
        if run is None:
            return self._error("not_found", "no such run")
        return self._ok({"runId": run["id"], "objective": run["objective"]})

    def _worker_start(self, o: dict) -> RunResult:
        if self.fail_start_code:
            return self._error(self.fail_start_code, "start refused")
        key = o.get("terminal") or o["agent"]
        self.deliveries[key] = self.deliveries.get(key, 0) + 1
        task_id, dispatch_id = self._next("task"), self._next("ctx")
        self.tasks[o["run"]].append({"id": task_id, "status": "pending", "title": o["task-title"]})
        self.dispatches[dispatch_id] = {"id": dispatch_id, "task_id": task_id, "run_id": o["run"],
                                        "assignee_handle": o.get("terminal", f"term_{dispatch_id}"),
                                        "state": self.start_state, "keep_open": "keep-open" in o, "activity": "working", "liveness": "live",
                                        "terminal_state": "retained" if "keep-open" in o else "active",
                                        "tail": list(self.initial_dispatch_tail)}
        if self.lose_start_reply:
            raise TransportError("orca call timed out", code="timeout")
        return self._ok({"dispatchId": dispatch_id, "taskId": task_id, "runId": o["run"],
                         "state": self.start_state, "agent": o.get("agent"), "model": o.get("model"),
                         "terminal": self.dispatches[dispatch_id]["assignee_handle"]})

    def _task_list(self, o: dict) -> RunResult:
        if o["run"] not in self.tasks:
            return self._error("not_found", "no such run")
        return self._ok({"tasks": self.tasks.get(o["run"], []), "runId": o["run"]})

    def _dispatch_show(self, o: dict) -> RunResult:
        for dispatch in self.dispatches.values():
            if dispatch["task_id"] == o["task"]:
                return self._ok({"dispatch": {k: dispatch[k] for k in ("id", "task_id", "run_id", "assignee_handle")}})
        return self._error("not_found", "no dispatch")

    def _worker_read(self, o: dict) -> RunResult:
        dispatch = self.dispatches.get(o["dispatch"])
        if dispatch is None or getattr(self, "fail_read", False):
            return self._error("not_found", "no such dispatch")
        rows = dispatch.get("tail", [])[-int(o.get("limit", 50)):]
        return self._ok({"dispatchId": dispatch["id"], "source": o.get("source", "terminal"),
                         "terminal": {"status": "running", "tail": rows, "truncated": False}})

    def _worker_show(self, o: dict) -> RunResult:
        dispatch = self.dispatches[o["dispatch"]]
        if "full" in o:
            return self._ok({
                "dispatch": {"id": dispatch["id"], "taskId": dispatch["task_id"], "runId": dispatch["run_id"],
                             # Like the real host: a failed worker leaves a failed dispatch, not a completed one.
                             "status": dispatch.get("status") or {
                                 "succeeded": "completed", "failed": "failed"}.get(dispatch["state"], "dispatched")},
                "worker": {"state": dispatch["state"], "agentTerminalHandle": dispatch["assignee_handle"]},
                "projection": {
                    "resource": {"state": dispatch.get("ownership", "owned"),
                                 "terminalState": dispatch["terminal_state"]},
                    "stage": {"activity": dispatch["activity"]},
                    "liveness": {"verdict": dispatch["liveness"]},
                    "host": {"kind": "local"},
                },
                "observation": {"agentWait": dispatch.get("agent_wait")},
                "terminalResource": {"retainedReason": dispatch.get("retained_reason")},
            })
        default_stage = "settled" if dispatch["state"] in ("succeeded", "failed") else None
        return self._ok({"dispatchId": dispatch["id"], "taskId": dispatch["task_id"], "runId": dispatch["run_id"],
                         "state": dispatch["state"], "terminalState": dispatch["terminal_state"],
                         "activity": dispatch["activity"], "liveness": dispatch["liveness"],
                         "stage": dispatch.get("stage", default_stage)})

    def _worktree_list(self, _o: dict) -> RunResult:
        return self._ok({"worktrees": [dict(w) for w in self.worktrees]})

    def _worktree_create(self, o: dict) -> RunResult:
        # Like the real host: the same name twice makes a SECOND worktree called <name>-2 with the same display name.
        taken = sum(1 for w in self.worktrees if w["displayName"] == o["name"])
        folder = o["name"] if taken == 0 else f"{o['name']}-{taken + 1}"
        path = self.workspaces / folder
        repo = o["repo"][len("path:"):]
        branch = f"fake/{folder}"
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", branch, str(path), o["base-branch"]],
                       check=True, capture_output=True)
        record = {"displayName": o["name"], "path": str(path), "branch": f"refs/heads/{branch}",
                  "head": o["base-branch"], "repo": repo}
        self.worktrees.append(record)
        if self.lose_worktree_create_reply:
            raise TransportError("orca call timed out", code="timeout")
        return self._ok({"worktree": {k: v for k, v in record.items() if k != "repo"}})

    def _worktree_rm(self, o: dict) -> RunResult:
        path = o["worktree"][len("path:"):]
        record = next((w for w in self.worktrees if w["path"] == path), None)
        if record is None:
            return self._error("selector_not_found", "selector_not_found")
        subprocess.run(["git", "-C", record["repo"], "worktree", "remove", "--force", path], check=True, capture_output=True)
        if "delete-branch" in o:
            # Like the real host: a SAFE delete, so a branch that is not merged into anything is silently kept.
            subprocess.run(["git", "-C", record["repo"], "branch", "-d", record["branch"][len("refs/heads/"):]],
                           capture_output=True)
        self.worktrees.remove(record)
        return self._ok({"removed": True})

    def _worker_stop(self, o: dict) -> RunResult:
        if self.fail_stop_code:
            return self._error(self.fail_stop_code, "stop refused")
        dispatch = self.dispatches[o["dispatch"]]
        self.stops.append(dispatch["id"])
        dispatch["state"], dispatch["terminal_state"], dispatch["liveness"] = "failed", "released", "exited"
        return self._ok({"dispatchId": dispatch["id"], "processAction": "closed_agent_terminal"})

    def _worker_release(self, o: dict) -> RunResult:
        dispatch = self.dispatches[o["dispatch"]]
        if dispatch["state"] not in ("succeeded", "failed"):  # like the real host
            return self._error("dispatch_inactive", f"Dispatch is {dispatch['state']}; only a settled worker can release")
        self.releases.append(dispatch["id"])
        dispatch["terminal_state"] = "released"
        return self._ok({"dispatchId": dispatch["id"], "state": "released", "terminalState": "released"})

    def _inbox(self, o: dict) -> RunResult:
        if self.fail_inbox_code:
            return self._error(self.fail_inbox_code, "inbox failed")
        run_id = o.get("run", "")
        limit = int(o.get("limit", 50))
        return self._ok({"messages": list(self.inbox_messages.get(run_id, []))[-limit:]})

    def _reply(self, o: dict) -> RunResult:
        self.replies.append({"id": o.get("id"), "body": o.get("body"), "run": o.get("run"), "from": o.get("from")})
        for run_id, rows in self.inbox_messages.items():
            if o.get("run") and run_id != o["run"]:
                continue
            for row in rows:
                if row.get("id") == o.get("id"):
                    row["read"] = 1
                    self._msg_seq += 1
                    rows.append({
                        "id": self._next("msg"),
                        "type": "status",
                        "from_handle": o.get("from") or "term_board",
                        "to_handle": row.get("from_handle", ""),
                        "run_id": run_id,
                        "thread_id": row.get("thread_id"),
                        "sequence": self._msg_seq,
                        "subject": "Re: " + str(row.get("subject") or ""),
                        "body": o.get("body", ""),
                        "payload": row.get("payload", "{}"),
                        "created_at": "2026-12-01T10:01:00Z",
                        "read": 0,
                    })
                    break
        return self._ok({"replied": True, "id": o.get("id")})

    def _send(self, o: dict) -> RunResult:
        self.sent_messages.append({
            "to": o.get("to"),
            "subject": o.get("subject"),
            "body": o.get("body"),
            "run": o.get("run"),
            "thread_id": o.get("thread-id"),
            "from": o.get("from"),
        })
        run_id = o.get("run")
        if run_id and o.get("thread-id"):
            self._msg_seq += 1
            self.inbox_messages.setdefault(run_id, []).append({
                "id": self._next("msg"),
                "type": "status",
                "from_handle": o.get("from") or "term_board",
                "to_handle": o.get("to", ""),
                "run_id": run_id,
                "thread_id": o.get("thread-id"),
                "sequence": self._msg_seq,
                "subject": o.get("subject", ""),
                "body": o.get("body", ""),
                "payload": "{}",
                "created_at": "2026-12-01T10:01:00Z",
                "read": 0,
            })
        return self._ok({"sent": True, "to": o.get("to")})
