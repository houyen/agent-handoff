"""Throwaway seeded demo board and recording-only server for `agent-handoff demo`."""

from __future__ import annotations

import json
import shutil
import signal
import tempfile
import threading
from pathlib import Path
from typing import Callable

from . import views
from .board import Board
from .dispatch import Dispatcher
from .service import AgentHandoffService
from .transport import TargetKind
from .transport_fake import FakeTransport

_DEMO_PLAN = """# Rollout Plan: Quarterly Metrics Summary

1. Export summary totals from the sample datastore.
2. Review variance thresholds across environments.
3. Confirm chart labels before publishing the report.
"""

_DEMO_DIFF = """--- a/src/styles/badge.css
+++ b/src/styles/badge.css
@@ -12,6 +12,6 @@
 .status-badge {
-  color: #7d8590;
-  background: #f0f3f6;
+  color: #1f2328;
+  background: #ddf4ff;
 }
"""

_DEMO_CSV = """metric,baseline,current,status
api_latency_ms,142,118,improved
error_rate_pct,0.8,0.4,improved
build_minutes,6.5,5.1,improved
"""

_DEMO_VERDICT = "Contrast ratio >= 4.5:1: pass - verified in light and dark themes\n"


def seed_demo(home: Path | str) -> dict:
    """Populate `home` with neutral sample cards across every column using FakeTransport only."""
    home_path = Path(home).expanduser().resolve()
    repos_dir = home_path / "demo-repos"
    seed_files = home_path / "seed-files"
    app_repo = repos_dir / "sample-app"
    docs_repo = repos_dir / "docs-site"
    app_repo.mkdir(parents=True, exist_ok=True)
    docs_repo.mkdir(parents=True, exist_ok=True)
    seed_files.mkdir(parents=True, exist_ok=True)

    transport = FakeTransport()
    transport.add_target("demo-planner", TargetKind.CLAUDE_AGENT, live=True)
    transport.add_target("demo-implementer", TargetKind.CODEX_AGENT, live=True)
    transport.add_target("demo-verifier", TargetKind.CLAUDE_AGENT, live=True)

    board = Board(home_path)
    task_ids: list[str] = []
    artifact_ids: list[str] = []
    try:
        dispatcher = Dispatcher(board, {"fake": transport}, worker_id="demo-seed")

        # 1. Ready cards
        t_ready_1 = board.create_task(app_repo, "Add keyboard shortcut hints")["task_id"]
        board.add_step(t_ready_1, "List shortcut actions", "planner", [{"text": "Shortcuts cover board actions", "check": "human"}])
        board.add_step(t_ready_1, "Render shortcut hints", "implementer", [{"text": "Hints stay unobtrusive", "check": "human"}])
        task_ids.append(t_ready_1)

        t_ready_2 = board.create_task(docs_repo, "Refresh getting started guide")["task_id"]
        board.add_step(t_ready_2, "Draft updated walkthrough", "researcher", [{"text": "Commands match current CLI", "check": "human"}])
        task_ids.append(t_ready_2)

        # 2. In-progress card (sent via in-memory FakeTransport)
        t_prog = board.create_task(app_repo, "Normalize CSV export headers")["task_id"]
        s_prog = board.add_step(t_prog, "Standardize column casing", "implementer", [{"text": "Existing exports stay readable", "check": "human"}])["step_id"]
        board.submit_intent(t_prog, s_prog, {"adapter": "fake", "session_ref": "demo-implementer"}, created_by="demo")
        dispatcher.run_once()
        task_ids.append(t_prog)

        # 3. Needs-you card: stalled agent
        t_stalled = board.create_task(app_repo, "Audit retry backoff")["task_id"]
        s_stalled = board.add_step(t_stalled, "Inspect backoff intervals", "implementer", [{"text": "Retries stay bounded", "check": "human"}])["step_id"]
        stalled_intent = board.submit_intent(
            t_stalled, s_stalled, {"adapter": "fake", "session_ref": "demo-implementer"}, created_by="demo"
        )
        dispatcher.run_once()
        board.set_stall_state(
            stalled_intent["attempt_ids"][0],
            {
                "first_idle": "2026-01-15T10:00:00+00:00",
                "last_seen": "2026-01-15T10:12:00+00:00",
                "flagged": True,
                "host_state": "ready",
                "stage": "idle",
                "cause": "quota",
                "excerpt": "Usage limit reached; switch model or wait for reset.",
            },
        )
        task_ids.append(t_stalled)

        # 4. Needs-you card: failed attempt
        t_failed = board.create_task(app_repo, "Migrate config parser")["task_id"]
        s_failed = board.add_step(t_failed, "Update parser tests", "implementer", [{"text": "All fixture cases pass", "check": "human"}])["step_id"]
        failed_intent = board.submit_intent(
            t_failed, s_failed, {"adapter": "fake", "session_ref": "demo-implementer"}, created_by="demo"
        )
        dispatcher.run_once()
        board.complete_attempt(
            failed_intent["attempt_ids"][0],
            "failed",
            {"via": "demo", "note": "Two edge-case parser checks failed"},
        )
        task_ids.append(t_failed)

        # 5. Needs-you card: waiting on user decision, carrying plan and CSV artifacts
        t_review = board.create_task(docs_repo, "Quarterly metrics summary")["task_id"]
        s_rev_1 = board.add_step(t_review, "Gather baseline metrics", "researcher", [{"text": "Numbers match source CSV", "check": "human"}])["step_id"]
        board.add_step(t_review, "Approve rollout plan", "user", [{"text": "Metrics look accurate", "check": "human"}])
        rev_intent = board.submit_intent(
            t_review, s_rev_1, {"adapter": "fake", "session_ref": "demo-planner"}, created_by="demo"
        )
        dispatcher.run_once()
        board.complete_attempt(rev_intent["attempt_ids"][0], "succeeded", {"via": "demo", "note": "Metrics compiled"})

        plan_file = seed_files / "rollout-plan.md"
        plan_file.write_text(_DEMO_PLAN, encoding="utf-8")
        artifact_ids.append(
            board.add_artifact(t_review, plan_file, "plan", name="rollout-plan.md", created_by="demo-planner",
                               attempt_id=rev_intent["attempt_ids"][0])["artifact_id"]
        )

        csv_file = seed_files / "metrics.csv"
        csv_file.write_text(_DEMO_CSV, encoding="utf-8")
        artifact_ids.append(
            board.add_artifact(t_review, csv_file, "data_file", name="metrics.csv", created_by="demo-planner",
                               attempt_id=rev_intent["attempt_ids"][0])["artifact_id"]
        )
        task_ids.append(t_review)

        # 6. Done card: completed implementer + independent verifier, carrying diff and verdict artifacts
        t_done = board.create_task(app_repo, "Fix status badge contrast")["task_id"]
        s_done_1 = board.add_step(t_done, "Adjust badge palette tokens", "implementer", [{"text": "Badges stay legible", "check": "human"}])["step_id"]
        s_done_2 = board.add_step(t_done, "Verify contrast ratios", "verifier", [{"text": "Contrast ratio >= 4.5:1", "check": "human"}])["step_id"]
        d1 = board.submit_intent(t_done, s_done_1, {"adapter": "fake", "session_ref": "demo-implementer"}, created_by="demo")
        dispatcher.run_once()
        board.complete_attempt(d1["attempt_ids"][0], "succeeded", {"via": "demo", "note": "Updated badge CSS"})

        diff_file = seed_files / "badge-contrast.diff"
        diff_file.write_text(_DEMO_DIFF, encoding="utf-8")
        artifact_ids.append(
            board.add_artifact(t_done, diff_file, "diff", name="badge-contrast.diff", created_by="demo-implementer",
                               attempt_id=d1["attempt_ids"][0])["artifact_id"]
        )

        d2 = board.submit_intent(
            t_done,
            s_done_2,
            {"adapter": "fake", "session_ref": "demo-verifier"},
            producer_intent=d1["intent_key"],
            created_by="demo",
        )
        dispatcher.run_once()
        board.complete_attempt(d2["attempt_ids"][0], "succeeded", {"via": "demo", "note": "Verified contrast"})

        verdict_file = seed_files / "verdict.md"
        verdict_file.write_text(_DEMO_VERDICT, encoding="utf-8")
        artifact_ids.append(
            board.add_artifact(t_done, verdict_file, "verdict", name="verdict.md", created_by="demo-verifier",
                               attempt_id=d2["attempt_ids"][0])["artifact_id"]
        )
        task_ids.append(t_done)

        overview = views.board_overview(board)
        return {
            "home": str(home_path),
            "counts": overview["counts"],
            "tasks": task_ids,
            "artifacts": artifact_ids,
        }
    finally:
        board.close()
        shutil.rmtree(seed_files, ignore_errors=True)


def _seed_demo_quota(home_path: Path):
    """Create sample Antigravity profiles and an in-memory QuotaReader for `agent-handoff demo`."""
    from datetime import datetime, timedelta, timezone

    from .agent_quota import QuotaReader
    from .agents import ANTIGRAVITY_PRESET, AgentProfile, AgentRegistry

    registry = AgentRegistry(home_path / "agents.json")
    registry.add(AgentProfile.from_json({
        "name": "agy",
        "agent_cli": "antigravity",
        "launch": "terminal",
        "terminal_title": "agy",
        "launch_command": "agy",
        "account": "primary",
        "pool": "antigravity",
        **ANTIGRAVITY_PRESET,
    }))
    registry.add(AgentProfile.from_json({
        "name": "agy2",
        "agent_cli": "antigravity",
        "launch": "terminal",
        "terminal_title": "agy2",
        "launch_command": "agy2",
        "account": "secondary",
        "pool": "antigravity",
        **ANTIGRAVITY_PRESET,
    }))
    now = datetime.now(timezone.utc)
    registry.block(
        "agy2",
        "quota",
        model="claude-opus-5-5-high",
        until=now + timedelta(hours=1, minutes=45),
        when=now - timedelta(minutes=15),
    )

    def fake_run(argv: list, _timeout_s: float) -> tuple[int, str]:
        moment = datetime.now(timezone.utc)
        cmd = str(argv[0]) if argv else "agy"
        if "/usage" not in argv:
            return 0, "gemini-4-neon-high\tGemini 4 Neon (High)\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
        if cmd == "agy":
            gemini_5h, gemini_wk = 0.86, 0.74
            claude_5h, claude_wk = 0.62, 0.51
            claude_5h_reset = (moment + timedelta(hours=2, minutes=18)).isoformat()
        else:
            gemini_5h, gemini_wk = 0.94, 0.89
            claude_5h, claude_wk = 0.08, 0.34
            claude_5h_reset = (moment + timedelta(hours=1, minutes=45)).isoformat()
        payload = {
            "status": "SUCCESS",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen, Orchestrator (Carbon), Gemini 3.8 Flash",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": gemini_wk, "reset_time": (moment + timedelta(days=4, hours=6)).isoformat()},
                                {"window": "5h", "remaining_fraction": gemini_5h, "reset_time": (moment + timedelta(hours=3, minutes=40)).isoformat()},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": claude_wk, "reset_time": (moment + timedelta(days=5, hours=2)).isoformat()},
                                {"window": "5h", "remaining_fraction": claude_5h, "reset_time": claude_5h_reset},
                            ],
                        },
                    ],
                },
            },
        }
        return 0, json.dumps(payload)

    return registry, QuotaReader(run=fake_run, ttl_seconds=600.0)


def run_demo(
    port: int = 8765,
    stop_event: threading.Event | None = None,
    on_ready: Callable[[str], None] | None = None,
) -> dict:
    """Start a throwaway recording-only web service in a temp directory; Ctrl+C stops and deletes it."""
    with tempfile.TemporaryDirectory(prefix="agent-handoff-demo-") as tmp_dir:
        seed_demo(tmp_dir)
        registry, quota = _seed_demo_quota(Path(tmp_dir))
        service = AgentHandoffService(
            tmp_dir,
            port=port,
            agent_registry=registry,
            quota_reader=quota,
            dispatcher_factory=None,
            auto_dispatch=False,
            collect_interval=0.0,
        )
        service.start()
        stop = stop_event or threading.Event()
        previous_handlers: dict[int, object] = {}
        is_main = threading.current_thread() is threading.main_thread()
        if is_main:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, lambda *_: stop.set())
        try:
            ready_line = json.dumps(
                {
                    "ok": True,
                    "result": {
                        "url": service.launch_url,
                        "quota_url": service.quota_launch_url,
                        "port": service.port,
                        "sending": False,
                    },
                },
                sort_keys=True,
            )
            print(ready_line, flush=True)
            if on_ready is not None:
                on_ready(ready_line)
            while not stop.wait(0.2):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            if is_main:
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)
            service.stop()
    return {"stopped": True}
