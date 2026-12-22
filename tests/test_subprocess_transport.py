from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from support import SRC, TempDirTestCase, make_git_repo
from test_agent_quota import MODELS, USAGE
from test_model_routing import FakeAgy, MODELS_ALL, ROLE_TIERS, TIERS, USAGE_ALL
from transport_contract import Harness, SessionTransportContract

from agent_handoff import cli as handoff_cli
from agent_handoff.agent_quota import QuotaReader
from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import TransportError
from agent_handoff.subprocess_runner import pid_start_time
from agent_handoff.subprocess_transport import SubprocessTransport
from agent_handoff.transport import AmbiguousSend, Presence, TargetKind, Tri
from agent_handoff.worktree_manager import WorktreeManager


FAKE_AGENT_SCRIPT = """#!{python}
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

mode = os.environ.get("FAKE_AGENT_MODE", "record")
out_dir = Path(os.environ["FAKE_AGENT_OUT"])
out_dir.mkdir(parents=True, exist_ok=True)

tag = "default"
for arg in sys.argv[1:]:
    if arg.startswith("--tag="):
        tag = arg.split("=", 1)[1]

if mode == "ignore_sigterm":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

stdin_text = ""
if mode not in ("sleep_no_stdin", "ignore_sigterm", "sleep_with_child"):
    stdin_text = sys.stdin.read()

entry = {{
    "pid": os.getpid(),
    "pgid": os.getpgid(0),
    "argv": sys.argv,
    "cwd": os.getcwd(),
    "stdin": stdin_text,
}}
log_file = out_dir / f"{{tag}}.jsonl"
with log_file.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(entry) + "\\n")

if mode == "record":
    print("fake agent finished")
    sys.exit(int(os.environ.get("FAKE_AGENT_EXIT", "0")))

if mode == "quota":
    print("starting work")
    print("\\x1b[31mError: quota reached. Resets in 10m.\\x1b[0m", file=sys.stderr)
    sys.exit(1)

if mode == "auth":
    print("Error: not logged in", file=sys.stderr)
    sys.exit(1)

if mode == "noisy_exit":
    for i in range(1, 26):
        print(f"\\x1b[32mline {{i}}\\x1b[0m")
    sys.exit(int(os.environ.get("FAKE_AGENT_EXIT", "2")))

if mode == "sleep":
    marker = os.environ.get("FAKE_AGENT_MARKER")
    delay = float(os.environ.get("FAKE_AGENT_SLEEP", "0.5"))
    time.sleep(delay)
    if marker:
        Path(marker).write_text("survived\\n", encoding="utf-8")
    print("slept and exited")
    sys.exit(0)

if mode in ("sleep_no_stdin", "ignore_sigterm"):
    child_pid_file = os.environ.get("FAKE_AGENT_CHILD_PID")
    child = None
    if child_pid_file:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        Path(child_pid_file).write_text(str(child.pid), encoding="utf-8")
    try:
        time.sleep(30)
    finally:
        if child is not None:
            child.terminate()
    sys.exit(0)

if mode == "sleep_with_child":
    child_pid_file = os.environ["FAKE_AGENT_CHILD_PID"]
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    Path(child_pid_file).write_text(str(child.pid), encoding="utf-8")
    time.sleep(30)
    sys.exit(0)
"""


def _write_fake_cli(bin_dir: Path, name: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(FAKE_AGENT_SCRIPT.format(python=sys.executable), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _wait_until(predicate, timeout_s: float = 5.0, interval_s: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return bool(predicate())


def _read_deliveries(out_dir: Path, tag: str) -> list[dict]:
    path = out_dir / f"{tag}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_for_records_exited(state_dir: Path, timeout_s: float = 5.0) -> None:
    def done() -> bool:
        if not state_dir.is_dir():
            return True
        for path in state_dir.glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("state") != "exited":
                return False
        return True

    _wait_until(done, timeout_s=timeout_s)


class SubprocessTransportContractTest(TempDirTestCase, SessionTransportContract):
    def make_harness(self) -> Harness:
        self.home.mkdir(parents=True, exist_ok=True)
        bin_dir = self.tmp / "bin"
        out_dir = self.tmp / "deliveries"
        _write_fake_cli(bin_dir, "claude")
        # Deliberately omit `codex` from bin_dir so `codex-closed` is not live.

        registry = AgentRegistry(self.home / "agents.json")
        registry.add(AgentProfile(
            name="claude-a", agent_cli="claude", host="subprocess", model="claude-sonnet-4-6",
            launch_args=["--tag=claude-a"],
        ))
        registry.add(AgentProfile(
            name="claude-b", agent_cli="claude", host="subprocess", model="claude-opus-4-6",
            launch_args=["--tag=claude-b"],
        ))
        registry.add(AgentProfile(
            name="zsh-main", agent_cli="zsh", host="orca", model="m1",
        ))
        registry.add(AgentProfile(
            name="codex-closed", agent_cli="codex", host="subprocess", model="gpt-5.4",
            launch_args=["--tag=codex-closed"],
        ))

        env_patch = patch.dict(os.environ, {
            "FAKE_AGENT_OUT": str(out_dir),
            "FAKE_AGENT_MODE": "record",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)

        def fake_which(cmd: str) -> str | None:
            candidate = bin_dir / cmd
            return str(candidate) if candidate.is_file() else None

        state_dir = self.home / "subprocess"
        transport = SubprocessTransport(
            registry,
            state_dir=state_dir,
            which=fake_which,
            default_cwd=self.tmp,
        )

        def delivery_count(ref: str) -> int:
            _wait_for_records_exited(state_dir)
            return len(_read_deliveries(out_dir, ref))

        return Harness(
            transport=transport,
            agent_ref="claude-a",
            other_agent_ref="claude-b",
            shell_ref="zsh-main",
            closed_ref="codex-closed",
            delivery_count=delivery_count,
            absence_provable=True,
        )


class SubprocessTransportTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home.mkdir(parents=True, exist_ok=True)
        self.bin_dir = self.tmp / "bin"
        self.out_dir = self.tmp / "deliveries"
        self.workdir = self.tmp / "workcopy"
        self.workdir.mkdir()
        self.claude_bin = _write_fake_cli(self.bin_dir, "claude")
        self.codex_bin = _write_fake_cli(self.bin_dir, "codex")

        self.registry = AgentRegistry(self.home / "agents.json")
        self.registry.add(AgentProfile(
            name="claude-headless",
            agent_cli="claude",
            host="subprocess",
            model="claude-sonnet-4-6",
            launch_args=["--tag=claude-headless", "--verbose"],
        ))
        self.registry.add(AgentProfile(
            name="codex-headless",
            agent_cli="codex",
            host="subprocess",
            model="gpt-5.4",
            effort="high",
            launch_args=["--tag=codex-headless"],
        ))
        self.registry.add(AgentProfile(
            name="codex-no-effort",
            agent_cli="codex",
            host="subprocess",
            model="gpt-5.4",
            launch_args=["--tag=codex-no-effort"],
        ))

        self._env_patch = patch.dict(os.environ, {
            "FAKE_AGENT_OUT": str(self.out_dir),
            "FAKE_AGENT_MODE": "record",
        })
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._stop_refs: list[tuple[SubprocessTransport, dict]] = []
        self.addCleanup(self._cleanup_processes)

    def _cleanup_processes(self) -> None:
        for transport, ref in self._stop_refs:
            try:
                transport.stop(ref)
            except Exception:
                pass

    def _which(self, cmd: str) -> str | None:
        candidate = self.bin_dir / cmd
        return str(candidate) if candidate.is_file() else None

    def _make_transport(self, **kwargs) -> SubprocessTransport:
        defaults = {
            "which": self._which,
            "default_cwd": self.workdir,
        }
        defaults.update(kwargs)
        return SubprocessTransport(self.registry, **defaults)

    def test_claude_and_codex_argv_stdin_cwd_and_no_token_in_record_or_log(self):
        transport = self._make_transport(namespace="ns1")
        prompt = "Do task T-174.\nAGENT_HANDOFF_TOKEN=tok-do-not-log-12345\n"

        claude_receipt = transport.send(f"claude-headless@path:{self.workdir}", prompt, "req-1")
        self.assertEqual(claude_receipt.accepted, Tri.YES)
        self.assertEqual(claude_receipt.submitted, Tri.YES)
        self.assertEqual(claude_receipt.started, Tri.YES)
        self.assertEqual(claude_receipt.ref["profile"], "claude-headless")
        self.assertEqual(claude_receipt.ref["model"], "claude-sonnet-4-6")

        codex_receipt = transport.send(f"codex-headless@path:{self.workdir}", prompt, "req-2")
        codex_no_effort = transport.send(f"codex-no-effort@path:{self.workdir}", prompt, "req-3")
        self.assertEqual(codex_receipt.started, Tri.YES)
        self.assertEqual(codex_no_effort.started, Tri.YES)

        state_dir = self.home / "subprocess"
        _wait_for_records_exited(state_dir)

        claude_runs = _read_deliveries(self.out_dir, "claude-headless")
        self.assertEqual(len(claude_runs), 1)
        self.assertEqual(
            claude_runs[0]["argv"],
            [str(self.claude_bin), "-p", "--model", "claude-sonnet-4-6", "--tag=claude-headless", "--verbose"],
        )
        self.assertEqual(Path(claude_runs[0]["cwd"]).resolve(), self.workdir.resolve())
        self.assertEqual(claude_runs[0]["stdin"], prompt)

        codex_runs = _read_deliveries(self.out_dir, "codex-headless")
        self.assertEqual(len(codex_runs), 1)
        self.assertEqual(
            codex_runs[0]["argv"],
            [
                str(self.codex_bin), "exec", "-m", "gpt-5.4",
                "-c", "model_reasoning_effort=high", "--tag=codex-headless",
            ],
        )
        self.assertEqual(Path(codex_runs[0]["cwd"]).resolve(), self.workdir.resolve())
        self.assertEqual(codex_runs[0]["stdin"], prompt)

        codex_plain = _read_deliveries(self.out_dir, "codex-no-effort")
        self.assertEqual(
            codex_plain[0]["argv"],
            [str(self.codex_bin), "exec", "-m", "gpt-5.4", "--tag=codex-no-effort"],
        )

        # Verify durable record schema and that no prompt/token was logged or stored in record.
        rec_path = state_dir / "ns1.req-1.json"
        self.assertTrue(rec_path.is_file())
        raw_rec = rec_path.read_text(encoding="utf-8")
        self.assertNotIn("tok-do-not-log-12345", raw_rec)
        self.assertNotIn("Do task T-174", raw_rec)
        record = json.loads(raw_rec)
        for key in (
            "request_key", "text_sha256", "argv", "cwd", "state",
            "pid", "pid_started_at", "exit_code", "log_path", "started_at", "ended_at",
        ):
            self.assertIn(key, record)
        self.assertEqual(record["request_key"], "ns1.req-1")
        self.assertEqual(record["text_sha256"], hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        self.assertEqual(record["state"], "exited")
        self.assertEqual(record["exit_code"], 0)
        self.assertIsNotNone(record["started_at"])
        self.assertIsNotNone(record["ended_at"])

        log_text = Path(record["log_path"]).read_text(encoding="utf-8")
        self.assertIn("fake agent finished", log_text)
        self.assertNotIn("tok-do-not-log-12345", log_text)

    def test_describe_checks_cli_on_path_and_profile_gate(self):
        transport = self._make_transport()
        claude_info = transport.describe("claude-headless")
        self.assertTrue(claude_info.live)
        self.assertEqual(claude_info.kind, TargetKind.CLAUDE_AGENT)
        self.assertEqual(claude_info.attributes["agent"], "claude-headless")

        codex_info = transport.describe("codex-headless")
        self.assertTrue(codex_info.live)
        self.assertEqual(codex_info.kind, TargetKind.CODEX_AGENT)

        # Missing CLI on PATH makes target not live.
        missing_transport = self._make_transport(which=lambda _cmd: None)
        missing_info = missing_transport.describe("claude-headless")
        self.assertFalse(missing_info.live)
        self.assertEqual(missing_info.kind, TargetKind.CLAUDE_AGENT)

        # Disabled, expired, and unknown profiles report unavailable_code.
        self.registry.add(AgentProfile(
            name="old", agent_cli="claude", host="subprocess", model="m1", expires_on=date(2020, 1, 1),
        ))
        self.registry.add(AgentProfile(
            name="off", agent_cli="claude", host="subprocess", model="m1", enabled=False,
        ))
        for name, code in (("old", "agent_expired"), ("off", "agent_disabled"), ("ghost", "unknown_agent")):
            info = transport.describe(name)
            self.assertFalse(info.live)
            self.assertEqual(info.attributes["unavailable_code"], code)

    def test_record_staying_starting_raises_ambiguous_send_and_reconciles_unknown(self):
        # Use a python executable that sleeps without updating the record.
        stall_script = self.tmp / "stall_python.py"
        stall_script.write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(0.35)\n",
            encoding="utf-8",
        )
        stall_script.chmod(0o755)

        transport = self._make_transport(python_executable=str(stall_script), start_timeout_s=0.10)

        def cleanup_pending() -> None:
            for proc in list(transport._pending_runners):
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            transport._reap_runners()

        self.addCleanup(cleanup_pending)
        with self.assertRaises(AmbiguousSend) as raised:
            transport.send("claude-headless", "hello", "req-stuck")
        self.assertEqual(raised.exception.request_id, "req-stuck")

        reconciled = transport.reconcile("claude-headless", "req-stuck")
        self.assertEqual(reconciled.presence, Presence.UNKNOWN)
        self.assertIsNone(reconciled.receipt)

        # A request with no record at all is ABSENT with proof.
        absent = transport.reconcile("claude-headless", "req-never-written")
        self.assertEqual(absent.presence, Presence.ABSENT)
        self.assertTrue(absent.absence_is_proof)

    def test_large_prompt_streams_over_stdin_without_deadlock_and_completion_works_with_empty_ref(self):
        transport = self._make_transport()
        big_prompt = ("line of context for headless agent\n" * 6000) + "END-MARKER\n"
        self.assertGreater(len(big_prompt), 150_000)
        receipt = transport.send("claude-headless", big_prompt, "req-big")
        self.assertEqual(receipt.started, Tri.YES)
        _wait_for_records_exited(self.home / "subprocess")

        runs = _read_deliveries(self.out_dir, "claude-headless")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["stdin"], big_prompt)

        # completion() finds the record by request_id even when ref is empty.
        found = transport.completion("claude-headless", "req-big", {})
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "failed")
        self.assertEqual(found[1]["reason"], "agent exited without reporting")
        self.assertIsNone(transport.completion("claude-headless", "req-never-sent", {}))

    def test_runner_survives_parent_process_exiting(self):
        marker = self.tmp / "survived.txt"
        parent_code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(SRC)!r})
from agent_handoff.agents import AgentRegistry
from agent_handoff.subprocess_transport import SubprocessTransport

os.environ["FAKE_AGENT_OUT"] = {str(self.out_dir)!r}
os.environ["FAKE_AGENT_MODE"] = "sleep"
os.environ["FAKE_AGENT_SLEEP"] = "0.5"
os.environ["FAKE_AGENT_MARKER"] = {str(marker)!r}

bin_dir = Path({str(self.bin_dir)!r})
registry = AgentRegistry(Path({str(self.home / 'agents.json')!r}))
transport = SubprocessTransport(
    registry,
    which=lambda cmd: str(bin_dir / cmd) if (bin_dir / cmd).is_file() else None,
    default_cwd=Path({str(self.workdir)!r}),
)
receipt = transport.send("claude-headless", "survive parent exit", "req-survive")
print(receipt.ref["pid"])
"""
        proc = subprocess.run(
            [sys.executable, "-c", parent_code],
            capture_output=True,
            text=True,
            check=True,
        )
        agent_pid = int(proc.stdout.strip())
        self.assertGreater(agent_pid, 0)

        # Parent has already exited; the detached runner and agent must finish and record exit.
        self.assertTrue(_wait_until(marker.is_file, timeout_s=5.0), "agent did not survive parent exit")
        rec_path = self.home / "subprocess" / "req-survive.json"
        self.assertTrue(
            _wait_until(lambda: json.loads(rec_path.read_text(encoding="utf-8")).get("state") == "exited", timeout_s=5.0),
            "runner did not record exit after parent process exited",
        )
        record = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(record["pid"], agent_pid)
        self.assertEqual(record["exit_code"], 0)
        self.assertIsNotNone(record["ended_at"])

    def test_exit_without_report_becomes_failed_with_log_tail_and_http_report_wins(self):
        board = Board(self.home)
        self.addCleanup(board.close)
        repo = make_git_repo(self.tmp, "book")
        task = board.create_task(repo, "headless failure")["task_id"]
        step1 = board.add_step(task, "unreported", "implementer")["step_id"]
        step2 = board.add_step(task, "reported", "implementer")["step_id"]
        board.record_decision(task, "go", created_by="user")

        transport = self._make_transport(namespace=board.instance_id())
        dispatcher = Dispatcher(
            board, {"subprocess": transport}, worker_id="w1", worktrees=WorktreeManager(board, namespace="ns"),
        )

        # Attempt 1: agent exits with noisy output and no HTTP report -> failed with tail.
        with patch.dict(os.environ, {"FAKE_AGENT_MODE": "noisy_exit", "FAKE_AGENT_EXIT": "2"}):
            intent1 = board.submit_intent(
                task, step1, {"adapter": "subprocess", "session_ref": f"claude-headless@path:{repo}"},
            )
            delivered1 = dispatcher.run_once()
            self.assertEqual(delivered1["state"], "running")
            _wait_for_records_exited(self.home / "subprocess")
            moved = dispatcher.collect_completions()

        attempt1_id = intent1["attempt_ids"][0]
        self.assertEqual([v["attempt_id"] for v in moved], [attempt1_id])
        view1 = board.get_attempt(attempt1_id)
        self.assertEqual(view1["state"], "failed")
        evidence = view1["events"][-1]["evidence"]
        self.assertEqual(evidence["reason"], "agent exited without reporting")
        self.assertEqual(evidence["exit_code"], 2)
        tail_lines = evidence["terminal_tail"].splitlines()
        self.assertEqual(len(tail_lines), 20)
        self.assertEqual(tail_lines[0], "line 6")
        self.assertEqual(tail_lines[-1], "line 25")
        self.assertNotIn("\x1b", evidence["terminal_tail"])

        # Attempt 2: agent completes over HTTP before collect_completions runs -> stays succeeded.
        intent2 = board.submit_intent(
            task, step2, {"adapter": "subprocess", "session_ref": f"claude-headless@path:{repo}"},
        )
        delivered2 = dispatcher.run_once()
        self.assertEqual(delivered2["state"], "running")
        attempt2_id = intent2["attempt_ids"][0]
        board.complete_attempt(attempt2_id, "succeeded", {"via": "remote_http", "note": "done"})
        _wait_for_records_exited(self.home / "subprocess")
        self.assertEqual(dispatcher.collect_completions(), [])
        self.assertEqual(board.get_attempt(attempt2_id)["state"], "succeeded")

    def test_quota_and_auth_messages_in_log_classify_stop_and_block_profile(self):
        transport = self._make_transport()

        with patch.dict(os.environ, {"FAKE_AGENT_MODE": "quota"}):
            receipt = transport.send("claude-headless", "do work", "req-quota")
            _wait_for_records_exited(self.home / "subprocess")
            state, evidence = transport.completion("claude-headless", "req-quota", receipt.ref)

        self.assertEqual(state, "failed")
        self.assertEqual(evidence["cause"], "quota")
        self.assertEqual(evidence["reason"], "Error: quota reached. Resets in 10m.")
        self.assertIn("quota reached", evidence["terminal_tail"])
        blocks = self.registry.get("claude-headless").blocks
        self.assertIn("claude-sonnet-4-6", blocks)
        self.assertEqual(blocks["claude-sonnet-4-6"]["cause"], "quota")
        self.assertIsNotNone(blocks["claude-sonnet-4-6"]["until"])

        with patch.dict(os.environ, {"FAKE_AGENT_MODE": "auth"}):
            receipt2 = transport.send("codex-headless", "do work", "req-auth")
            _wait_for_records_exited(self.home / "subprocess")
            state2, evidence2 = transport.completion("codex-headless", "req-auth", receipt2.ref)

        self.assertEqual(state2, "failed")
        self.assertEqual(evidence2["cause"], "auth")
        self.assertEqual(evidence2["reason"], "Error: not logged in")
        self.assertIn("*", self.registry.get("codex-headless").blocks)

    def test_replay_after_simulated_service_restart_sends_nothing(self):
        t1 = self._make_transport(namespace="srv")
        first = t1.send("claude-headless", "persistent step", "req-restart")
        _wait_for_records_exited(self.home / "subprocess")
        self.assertEqual(len(_read_deliveries(self.out_dir, "claude-headless")), 1)

        # Brand new transport instance reading only disk state (simulated service restart).
        t2 = self._make_transport(namespace="srv")
        replayed = t2.send("claude-headless", "persistent step", "req-restart")
        self.assertEqual(replayed, first)
        self.assertEqual(len(_read_deliveries(self.out_dir, "claude-headless")), 1)

        reconciled = t2.reconcile("claude-headless", "req-restart")
        self.assertEqual(reconciled.presence, Presence.DELIVERED)
        self.assertEqual(reconciled.receipt, first)

        with self.assertRaises(TransportError) as raised:
            t2.send("claude-headless", "changed prompt", "req-restart")
        self.assertEqual(raised.exception.code, "request_mismatch")
        self.assertEqual(len(_read_deliveries(self.out_dir, "claude-headless")), 1)

    def test_running_completion_observe_and_pid_reuse_protection(self):
        transport = self._make_transport(stop_grace_s=0.3)
        with patch.dict(os.environ, {"FAKE_AGENT_MODE": "sleep_no_stdin"}):
            receipt = transport.send("claude-headless", "long work", "req-live")
            self._stop_refs.append((transport, receipt.ref))

            comp = transport.completion("claude-headless", "req-live", receipt.ref)
            self.assertIsNotNone(comp)
            self.assertEqual(comp[0], "running")
            obs = transport.observe(receipt.ref)
            self.assertFalse(obs["idle"])
            self.assertEqual(obs["state"], "running")

            # Simulate PID reuse: probe reports a different process start time for the same PID.
            reused = self._make_transport(
                pid_probe=lambda _pid: "Fri Dec 18 00:00:00 2026",
            )
            reused_obs = reused.observe(receipt.ref)
            self.assertTrue(reused_obs["idle"])
            self.assertTrue(reused_obs["gone"])
            reused_comp = reused.completion("claude-headless", "req-live", receipt.ref)
            self.assertIsNotNone(reused_comp)
            self.assertEqual(reused_comp[0], "failed")

            # stop() with mismatched pid_started_at must NOT kill the real process.
            reused.stop(receipt.ref)
            self.assertIsNotNone(pid_start_time(receipt.ref["pid"]))

            # Real stop() terminates it cleanly.
            transport.stop(receipt.ref)
            self.assertIsNone(pid_start_time(receipt.ref["pid"]))

    def test_stop_sends_sigterm_then_sigkill_to_process_group(self):
        transport = self._make_transport(stop_grace_s=0.25)

        # 1. Cooperative agent with child process exits on SIGTERM.
        child1_file = self.tmp / "child1.pid"
        with patch.dict(os.environ, {"FAKE_AGENT_MODE": "sleep_with_child", "FAKE_AGENT_CHILD_PID": str(child1_file)}):
            r1 = transport.send("claude-headless", "stop me", "req-term")
            self._stop_refs.append((transport, r1.ref))
            self.assertTrue(_wait_until(child1_file.is_file, timeout_s=3.0))
            child1_pid = int(child1_file.read_text(encoding="utf-8").strip())
            transport.stop(r1.ref)
            self.assertTrue(_wait_until(lambda: pid_start_time(r1.ref["pid"]) is None, timeout_s=3.0))
            self.assertTrue(_wait_until(lambda: pid_start_time(child1_pid) is None, timeout_s=3.0))

        # 2. Stubborn agent ignoring SIGTERM is killed by SIGKILL after grace period, and runner records exit.
        child2_file = self.tmp / "child2.pid"
        with patch.dict(os.environ, {"FAKE_AGENT_MODE": "ignore_sigterm", "FAKE_AGENT_CHILD_PID": str(child2_file)}):
            r2 = transport.send("claude-headless", "kill me", "req-kill")
            self._stop_refs.append((transport, r2.ref))
            self.assertTrue(_wait_until(child2_file.is_file, timeout_s=3.0))
            child2_pid = int(child2_file.read_text(encoding="utf-8").strip())
            transport.stop(r2.ref)
            self.assertTrue(_wait_until(lambda: pid_start_time(r2.ref["pid"]) is None, timeout_s=3.0))
            self.assertTrue(_wait_until(lambda: pid_start_time(child2_pid) is None, timeout_s=3.0))
            rec_path = self.home / "subprocess" / "req-kill.json"
            self.assertTrue(
                _wait_until(lambda: json.loads(rec_path.read_text(encoding="utf-8")).get("state") == "exited", timeout_s=3.0)
            )
            record = json.loads(rec_path.read_text(encoding="utf-8"))
            self.assertEqual(record["exit_code"], -9)

    def test_reuses_model_routing_tiers_pools_and_fallback_models(self):
        # Fallback model when primary is quota-blocked.
        self.registry.add(AgentProfile(
            name="claude-fb",
            agent_cli="claude",
            host="subprocess",
            model="claude-opus-4-6",
            fallback_models=["claude-sonnet-4-6"],
            launch_args=["--tag=claude-fb"],
        ))
        self.registry.block("claude-fb", "quota", model="claude-opus-4-6")
        transport = self._make_transport()
        fb_receipt = transport.send("claude-fb", "fallback test", "req-fb")
        self.assertEqual(fb_receipt.ref["model"], "claude-sonnet-4-6")

        # Tiered pool routing reusing OrcaWorkerTransport's model router and QuotaReader.
        fixed_now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        agy = FakeAgy(usage=USAGE_ALL, models=MODELS_ALL)
        self.registry.add(AgentProfile(
            name="pool-a",
            agent_cli="claude",
            host="subprocess",
            model="gemini-3.8-flash-medium",
            model_tiers=TIERS,
            role_tiers=ROLE_TIERS,
            quota_command="agy",
            pool="subpool",
            launch_args=["--tag=pool-a"],
        ))
        routed_transport = self._make_transport(
            quota=QuotaReader(agy, clock=lambda: fixed_now),
            clock=lambda: fixed_now,
        )
        self.assertTrue(routed_transport.describe("pool:subpool").live)
        hints = {"role": "verifier", "tier": "auto", "routing_events": [], "timings_ms": {}}
        pooled_receipt = routed_transport.send("pool:subpool", "routed task", "req-pool", hints=hints)
        self.assertEqual(pooled_receipt.ref["profile"], "pool-a")
        self.assertEqual(pooled_receipt.ref["model"], "gemini-4-neon-high")
        self.assertEqual(hints["choice"]["model"], "gemini-4-neon-high")
        self.assertIn("model_routing", hints["timings_ms"])
        self.assertTrue(any(ev[0] == "model_route" and ev[1] == "selected" for ev in hints["routing_events"]))

    def test_make_dispatcher_registers_subprocess_transport_and_runs_without_orca(self):
        board = Board(self.home)
        self.addCleanup(board.close)
        repo = make_git_repo(self.tmp, "book")
        task = board.create_task(repo, "cli dispatch")["task_id"]
        step = board.add_step(task, "implement", "implementer")["step_id"]
        board.record_decision(task, "go", created_by="user")

        dispatcher = handoff_cli._make_dispatcher(board, str(self.home), lock=False)
        self.assertIn("subprocess", dispatcher.transports)
        self.assertIsInstance(dispatcher.transports["subprocess"], SubprocessTransport)

        # Put fake claude on PATH and dispatch an isolated subprocess attempt with zero Orca calls.
        path_env = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            patch.dict(os.environ, {"PATH": path_env}),
            patch("agent_handoff.orca_cli.OrcaCli.call", side_effect=AssertionError("Orca must not be called")),
        ):
            intent = board.submit_intent(
                task, step, {"adapter": "subprocess", "session_ref": f"claude-headless@isolated:{repo}"},
            )
            delivered = dispatcher.run_once()
            self.assertEqual(delivered["state"], "running")
            _wait_for_records_exited(self.home / "subprocess")

        runs = _read_deliveries(self.out_dir, "claude-headless")
        self.assertEqual(len(runs), 1)
        self.assertTrue(Path(runs[0]["cwd"]).resolve().is_relative_to((self.home / "worktrees").resolve()))
        attempt_id = intent["attempt_ids"][0]
        self.assertIn(attempt_id, runs[0]["stdin"])

    def test_antigravity_headless_builds_stream_json_argv_and_pipes_ndjson_prompt(self):
        _write_fake_cli(self.bin_dir, "agy")
        self.registry.add(AgentProfile(
            name="agy-headless",
            agent_cli="antigravity",
            host="subprocess",
            model="gemini-4-hydrogen-high",
            effort="medium",
            launch_args=["--mode=auto", "--sandbox", "--tag=agy-headless"],
        ))
        transport = self._make_transport(namespace="ns")
        info = transport.describe("agy-headless")
        self.assertTrue(info.live)
        self.assertEqual(info.kind, TargetKind.ANTIGRAVITY_AGENT)

        prompt_text = "Run checks\nand report via HTTP."
        receipt = transport.send(f"agy-headless@path:{self.workdir}", prompt_text, "req-agy-1")
        self.assertEqual(receipt.started, Tri.YES)
        self.assertEqual(receipt.ref["profile"], "agy-headless")
        self.assertEqual(receipt.ref["model"], "gemini-4-hydrogen-high")
        _wait_for_records_exited(self.home / "subprocess")

        runs = _read_deliveries(self.out_dir, "agy-headless")
        self.assertEqual(len(runs), 1)
        argv = runs[0]["argv"]
        self.assertEqual(argv[0], str(self.bin_dir / "agy"))
        self.assertEqual(argv[1:5], ["--input-format", "stream-json", "--output-format", "stream-json"])
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-hydrogen-high")
        self.assertIn("--effort", argv)
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertIn("--settings", argv)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings, {"trustedWorkspaces": [str(self.workdir)]})
        self.assertIn("--mode=auto", argv)
        self.assertIn("--sandbox", argv)
        # Prompt is sent only as NDJSON on stdin, never in argv or durable record.
        self.assertNotIn(prompt_text, " ".join(argv))
        payload = json.loads(runs[0]["stdin"])
        self.assertEqual(payload, {"event": "user", "message": {"content": prompt_text}})

        record_text = (self.home / "subprocess" / "ns.req-agy-1.json").read_text(encoding="utf-8")
        self.assertNotIn(prompt_text, record_text)
        # Replay returns same receipt; mismatched prompt is refused.
        self.assertEqual(transport.send(f"agy-headless@path:{self.workdir}", prompt_text, "req-agy-1"), receipt)
        with self.assertRaises(TransportError) as mismatch:
            transport.send(f"agy-headless@path:{self.workdir}", "different prompt", "req-agy-1")
        self.assertEqual(mismatch.exception.code, "request_mismatch")

    def test_antigravity_headless_respects_user_settings_flag(self):
        _write_fake_cli(self.bin_dir, "agy")
        self.registry.add(AgentProfile(
            name="agy-custom-settings",
            agent_cli="antigravity",
            host="subprocess",
            model="gemini-4-hydrogen-low",
            launch_args=["--settings=/tmp/custom.json", "--tag=agy-custom"],
        ))
        transport = self._make_transport()
        transport.send(f"agy-custom-settings@path:{self.workdir}", "hi", "req-agy-settings")
        _wait_for_records_exited(self.home / "subprocess")
        runs = _read_deliveries(self.out_dir, "agy-custom")
        self.assertEqual(len(runs), 1)
        settings_flags = [a for a in runs[0]["argv"] if a == "--settings" or a.startswith("--settings=")]
        self.assertEqual(settings_flags, ["--settings=/tmp/custom.json"])

    def test_antigravity_headless_multi_account_pool_routes_to_launcher_command(self):
        from agent_handoff.agents import ANTIGRAVITY_PRESET

        for cmd in ("agy", "agy2", "agy3"):
            _write_fake_cli(self.bin_dir, cmd)
            self.registry.add(AgentProfile(
                name=f"{cmd}-headless",
                agent_cli="antigravity",
                host="subprocess",
                quota_command=None if cmd == "agy" else cmd,
                pool="antigravity-headless",
                launch_args=["--mode=auto", "--sandbox", f"--tag={cmd}-headless"],
                **ANTIGRAVITY_PRESET,
            ))

        models_v16 = "\n".join([
            "gemini-4-neon-high\tGemini Neon (High)",
            "gemini-4-carbon-high\tGemini Carbon (High)",
            "gemini-helium-high\tGemini Helium (High)",
            "gemini-helium-low\tGemini Helium (Low)",
            "gemini-4-hydrogen-high\tGemini Hydrogen (High)",
            "gemini-4-hydrogen-low\tGemini Hydrogen (Low)",
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)",
            "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)",
            "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)",
        ])

        def usage_json(gemini_wk: float, claude_wk: float) -> str:
            return json.dumps({"command": {"data": {"groups": [
                {
                    "name": "Gemini Models",
                    "description": "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen",
                    "buckets": [
                        {"window": "weekly", "remaining_fraction": gemini_wk, "reset_time": "2026-12-07T00:00:00Z"},
                        {"window": "5h", "remaining_fraction": 0.9, "reset_time": "2026-11-30T14:00:00Z"},
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                    "buckets": [
                        {"window": "weekly", "remaining_fraction": claude_wk, "reset_time": "2026-12-07T00:00:00Z"},
                        {"window": "5h", "remaining_fraction": 0.9, "reset_time": "2026-11-30T14:00:00Z"},
                    ],
                },
            ]}}})

        fixed_now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        usage_by_cmd = {
            "agy": usage_json(0.20, 0.25),
            "agy2": usage_json(0.40, 0.35),
            "agy3": usage_json(0.85, 0.50),
        }

        def fake_quota_run(argv, _timeout_s):
            if "/usage" in argv:
                return 0, usage_by_cmd[argv[0]]
            return 0, models_v16

        transport = self._make_transport(
            quota=QuotaReader(fake_quota_run, clock=lambda: fixed_now),
            clock=lambda: fixed_now,
        )
        info = transport.describe("pool:antigravity-headless")
        self.assertTrue(info.live)
        self.assertEqual(info.kind, TargetKind.ANTIGRAVITY_AGENT)

        hints = {"role": "implementer", "tier": "auto", "routing_events": [], "timings_ms": {}}
        receipt = transport.send(f"pool:antigravity-headless@path:{self.workdir}", "implement feature", "req-agy-pool", hints=hints)
        self.assertEqual(receipt.ref["profile"], "agy3-headless")
        self.assertEqual(receipt.ref["model"], "gemini-4-hydrogen-high")
        self.assertEqual(hints["choice"]["profile"], "agy3-headless")
        _wait_for_records_exited(self.home / "subprocess")

        runs = _read_deliveries(self.out_dir, "agy3-headless")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["argv"][0], str(self.bin_dir / "agy3"))
        self.assertEqual(json.loads(runs[0]["stdin"]), {"event": "user", "message": {"content": "implement feature"}})

    def test_cut_prompt_on_stalled_reader_raises_ambiguous_send_and_tracks_process(self):
        never_reads = self.tmp / "never_reads.py"
        never_reads.write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(5)\n",
            encoding="utf-8",
        )
        never_reads.chmod(0o755)

        transport = self._make_transport(python_executable=str(never_reads), start_timeout_s=0.10)

        def cleanup_pending() -> None:
            for proc in list(transport._pending_runners):
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            transport._reap_runners()

        self.addCleanup(cleanup_pending)

        big_prompt = "x" * 262_144
        with self.assertRaises(AmbiguousSend) as raised:
            transport.send("claude-headless", big_prompt, "req-cut-stall")

        self.assertEqual(raised.exception.request_id, "req-cut-stall")
        self.assertIn("prompt cut short", raised.exception.detail)
        self.assertIsNotNone(raised.exception.ref)
        self.assertEqual(raised.exception.ref["request_key"], "req-cut-stall")
        self.assertEqual(len(transport._pending_runners), 1)
        self.assertIsNone(transport._pending_runners[0].poll())
        self.assertEqual(transport.reconcile("claude-headless", "req-cut-stall").presence, Presence.UNKNOWN)

    def test_cut_prompt_on_broken_pipe_raises_ambiguous_send(self):
        early_close = self.tmp / "early_close.py"
        early_close.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdin.close()\n",
            encoding="utf-8",
        )
        early_close.chmod(0o755)

        transport = self._make_transport(python_executable=str(early_close), start_timeout_s=1.0)
        big_prompt = "y" * 262_144
        with self.assertRaises(AmbiguousSend) as raised:
            transport.send("claude-headless", big_prompt, "req-cut-pipe")

        self.assertEqual(raised.exception.request_id, "req-cut-pipe")
        self.assertIn("prompt cut short", raised.exception.detail)
        self.assertEqual(raised.exception.ref["request_key"], "req-cut-pipe")
        self.assertEqual(transport._pending_runners, [])

    def test_stop_does_not_signal_when_pid_started_at_is_empty(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=2.0)) if proc.poll() is None else None)

        state_dir = self.home / "subprocess"
        state_dir.mkdir(parents=True, exist_ok=True)
        for req_key, empty_val in (("req-empty-none", None), ("req-empty-str", "")):
            rec_path = state_dir / f"{req_key}.json"
            rec_path.write_text(json.dumps({
                "request_key": req_key,
                "state": "running",
                "pid": proc.pid,
                "pid_started_at": empty_val,
                "pgid": proc.pid,
            }), encoding="utf-8")
            transport = self._make_transport(state_dir=state_dir)
            ref = {"request_key": req_key, "pid": proc.pid, "pgid": proc.pid, "pid_started_at": empty_val}
            # Unsure identity is not a stop: the caller must not record the session as released.
            with patch("os.killpg") as killpg, patch("os.kill") as kill, self.assertRaises(TransportError) as raised:
                transport.stop(ref)
            killpg.assert_not_called()
            kill.assert_not_called()
            self.assertEqual(raised.exception.code, "stop_unsure")
            self.assertIn("unsure_identity", str(raised.exception))
            self.assertIsNotNone(pid_start_time(proc.pid))

    def test_stop_does_not_signal_when_pgid_differs_from_pid(self):
        # Child without start_new_session shares our process group so os.getpgid(child.pid) != child.pid.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (child.kill(), child.wait(timeout=2.0)) if child.poll() is None else None)
        self.assertNotEqual(os.getpgid(child.pid), child.pid)

        transport = self._make_transport(pid_probe=lambda _pid: "tok-alive")
        with patch("os.killpg") as killpg, patch("os.kill") as kill, self.assertRaises(TransportError) as raised:
            transport.stop({"pid": child.pid, "pgid": child.pid, "pid_started_at": "tok-alive"})
        killpg.assert_not_called()
        kill.assert_not_called()
        self.assertEqual(raised.exception.code, "stop_unsure")
        self.assertIn("pgid_mismatch", str(raised.exception))
        self.assertIsNotNone(pid_start_time(child.pid))

        # Also check when ref/record carries a mismatched pgid even if getpgid returns pid.
        with patch("os.getpgid", return_value=child.pid), patch("os.killpg") as killpg, patch("os.kill") as kill, \
                self.assertRaises(TransportError) as raised2:
            transport.stop({"pid": child.pid, "pgid": child.pid + 1, "pid_started_at": "tok-alive"})
        killpg.assert_not_called()
        kill.assert_not_called()
        self.assertEqual(raised2.exception.code, "stop_unsure")


if __name__ == "__main__":
    unittest.main()
