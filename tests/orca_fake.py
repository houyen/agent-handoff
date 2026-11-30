"""A stand-in for the `orca` executable that reproduces the behaviour observed on Orca 1.4.261.

It plugs into OrcaCli as the runner, so adapter code runs unchanged. Shapes mirror real output:
terminal list rows, worktree ps agents, terminal send receipts (shell: input_accepted + provider
unsupported; agent: input_accepted + turn_started), terminal_not_writable for a closed handle.
"""

from __future__ import annotations

import json
import time

from support import SRC  # noqa: F401

from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import RunResult


class FakeOrca:
    def __init__(self):
        self.terminals: dict[str, dict] = {}
        self.deliveries: dict[str, list[str]] = {}
        self.calls: list[list[str]] = []
        self.lose_reply_for: set[str] = set()  # deliver, then fail with a timeout (reply lost)
        self.never_started: set[str] = set()  # accept input; the agent neither starts a turn nor reports one

    def add(self, handle: str, identity: str | None, *, writable=True, connected=True, state="done", worktree="wt-1"):
        self.terminals[handle] = {
            "handle": handle, "identity": identity, "writable": writable, "connected": connected,
            "state": state, "worktree": worktree, "incarnation": f"inc-{handle}", "tail": [],
            "state_started_ms": int(time.time() * 1000),
        }
        self.deliveries.setdefault(handle, [])

    def close(self, handle: str) -> None:
        self.terminals.pop(handle, None)

    def become_shell(self, handle: str) -> None:
        self.terminals[handle]["identity"] = None

    def delivery_count(self, handle: str) -> int:
        return len(self.deliveries.get(handle, []))

    # ---- the runner interface used by OrcaCli ---------------------------------------------

    def __call__(self, argv: list[str], timeout_s: float) -> RunResult:
        self.calls.append(argv)
        args = argv[1:-1]  # drop the binary and the trailing --json
        command = " ".join(args[:2])
        handler = {
            "terminal list": self._list,
            "worktree ps": self._ps,
            "terminal send": self._send,
            "terminal read": self._read,
        }.get(command)
        if handler is None:
            return self._error("unknown_command", f"fake orca does not implement {command!r}")
        return handler(args[2:])

    def _ok(self, result: dict) -> RunResult:
        return RunResult(0, json.dumps({"ok": True, "result": result}), "")

    def _error(self, code: str, message: str) -> RunResult:
        return RunResult(1, json.dumps({"ok": False, "error": {"code": code, "message": message}}), "")

    def _list(self, _args) -> RunResult:
        rows = []
        for handle, t in self.terminals.items():
            rows.append({
                "handle": handle, "incarnationId": t["incarnation"], "orphaned": False, "worktreeId": t["worktree"],
                "tabId": f"tab-{handle}", "leafId": f"leaf-{handle}", "title": handle, "connected": t["connected"],
                "writable": t["writable"], "executionHostId": "local", "branch": "refs/heads/main",
                **({"agentIdentity": t["identity"]} if t["identity"] else {}),
            })
        return self._ok({"terminals": rows, "totalCount": len(rows), "truncated": False})

    def _ps(self, _args) -> RunResult:
        agents = [
            {"agentType": t["identity"], "paneKey": f"tab-{h}:leaf-{h}", "state": t["state"],
             "stateStartedAt": t["state_started_ms"]}
            for h, t in self.terminals.items() if t["identity"]
        ]
        return self._ok({"worktrees": [{"worktreeId": "wt-1", "agents": agents}]})

    def _read(self, args) -> RunResult:
        handle = args[args.index("--terminal") + 1]
        terminal = self.terminals.get(handle)
        if terminal is None:
            return self._error("terminal_not_found", "no such terminal")
        return self._ok({"terminal": {"handle": handle, "tail": list(terminal["tail"]), "truncated": False}})

    def _send(self, args) -> RunResult:
        handle = args[args.index("--terminal") + 1]
        text = args[args.index("--text") + 1]
        terminal = self.terminals.get(handle)
        if terminal is None or not terminal["writable"]:
            return self._error("terminal_not_writable", "terminal_not_writable Re-issue the exact command with --retry-request x")
        self.deliveries[handle].append(text)
        terminal["tail"].append(text)
        if terminal["identity"] and handle not in self.never_started:
            terminal["state"] = "working"
            terminal["state_started_ms"] = int(time.time() * 1000)
        if handle in self.lose_reply_for:
            self.lose_reply_for.discard(handle)
            raise TransportError("orca call timed out", code="timeout")
        agent = terminal["identity"] is not None
        stages = ["input_accepted"] + (["turn_started"] if agent and handle not in self.never_started else [])
        prompt = {"requestId": "host-req", "stages": stages,
                  "provider": terminal["identity"] if agent else "unsupported",
                  "observation": "supported" if agent else "unsupported"}
        return self._ok({"send": {"handle": handle, "accepted": True, "bytesWritten": len(text), "prompt": prompt},
                         "mutation": {"requestId": "host-req", "replayed": False}})
