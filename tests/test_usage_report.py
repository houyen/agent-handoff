import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from support import SRC  # noqa: F401

from agent_handoff.board import Board
from agent_handoff.usage_report import stale_sessions, usage_report


class UsageReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = Board(Path(self._tmp.name))
        self.addCleanup(self.board.close)
        self.conn = self.board.store.conn

    def add(self, ts, event, actor="user", surface="ui", task="T-1", repo="r1", role=None, attempt=None, outcome=None, detail="{}"):
        self.conn.execute(
            "INSERT INTO usage_events (ts, event, actor, surface, repo_id, task_id, step_role, attempt_id, outcome, detail_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (ts, event, actor, surface, repo, task, role, attempt, outcome, detail))

    def test_an_empty_log_gives_an_empty_report_not_an_error(self):
        report = usage_report(self.board)
        self.assertEqual(report["events"], 0)
        self.assertEqual(report["cards"], [])
        self.assertEqual(report["attempts_by_role"], [])
        self.assertEqual(report["stale_sessions"], [])
        self.assertEqual(report["stale_sessions_total"], 0)

    def test_hand_actions_are_counted_per_card_and_by_name(self):
        self.add("2026-12-01T10:00:00+00:00", "task_created", task="T-1")
        self.add("2026-12-01T10:01:00+00:00", "action", outcome="step_done", task="T-1")
        self.add("2026-12-01T10:02:00+00:00", "action", outcome="send", task="T-1", actor="coordinator", surface="cli")
        self.add("2026-12-01T10:03:00+00:00", "action", outcome="step_done", task="T-2")
        self.add("2026-12-01T10:04:00+00:00", "action", outcome="report", task="T-1", actor="agent", surface="api")
        report = usage_report(self.board)
        cards = {c["task_id"]: c for c in report["cards"]}
        self.assertEqual(cards["T-1"]["hand_actions"], 2)  # the agent's own report is not a hand action
        self.assertEqual(cards["T-1"]["minutes_open"], 4.0)  # first to last event of any kind
        self.assertEqual(cards["T-2"]["hand_actions"], 1)
        names = {a["name"]: a["count"] for a in report["actions"]}
        self.assertEqual(names, {"step_done": 2, "send": 1})

    def test_attempt_outcomes_are_grouped_by_role(self):
        for n, (role, outcome) in enumerate([("implementer", "succeeded"), ("implementer", "failed"), ("verifier", "succeeded")]):
            self.add(f"2026-12-01T10:0{n}:00+00:00", "attempt_state", actor="system", surface="system", role=role,
                     attempt=f"AT-{n}", outcome=outcome)
        self.add("2026-12-01T10:09:00+00:00", "attempt_state", actor="system", surface="system", role="implementer",
                 attempt="AT-9", outcome="running")
        rows = {r["role"]: r for r in usage_report(self.board)["attempts_by_role"]}
        self.assertEqual((rows["implementer"]["succeeded"], rows["implementer"]["failed"]), (1, 1))
        self.assertEqual(rows["verifier"]["succeeded"], 1)

    def test_turnaround_is_the_gap_from_an_attempt_ending_to_the_next_user_action(self):
        self.add("2026-12-01T10:00:00+00:00", "attempt_state", actor="system", surface="system", role="implementer",
                 attempt="AT-1", outcome="succeeded")
        self.add("2026-12-01T10:10:00+00:00", "action", outcome="send", task="T-1")
        self.add("2026-12-01T11:00:00+00:00", "attempt_state", actor="system", surface="system", role="verifier",
                 attempt="AT-2", outcome="failed")
        self.add("2026-12-01T11:30:00+00:00", "action", outcome="step_done", task="T-1")
        report = usage_report(self.board)
        self.assertEqual(report["turnaround_minutes"], {"count": 2, "median": 20.0, "max": 30.0})

    def test_errors_are_counted_by_code_and_the_filters_apply(self):
        self.add("2026-12-01T10:00:00+00:00", "api_error", outcome="invalid_input", detail='{"status": 400}')
        self.add("2026-12-01T10:01:00+00:00", "api_error", outcome="invalid_input")
        self.add("2026-12-01T10:02:00+00:00", "api_error", outcome="not_found", repo="r2")
        self.add("2020-01-01T10:00:00+00:00", "api_error", outcome="old")
        everything = usage_report(self.board, since="2026-01-01")
        self.assertEqual({e["code"]: e["count"] for e in everything["errors"]}, {"invalid_input": 2, "not_found": 1})
        only_r1 = usage_report(self.board, repo_id="r1", since="2026-01-01")
        self.assertEqual({e["code"]: e["count"] for e in only_r1["errors"]}, {"invalid_input": 2})


    def test_errors_are_grouped_by_the_place_that_refused_them(self):
        place = '{"status": 400, "module": "board", "function": "add_artifact", "line": 12}'
        for minute in (0, 1):
            self.add(f"2026-12-01T10:0{minute}:00+00:00", "api_error", actor="agent", outcome="invalid_input", detail=place)
        self.add("2026-12-01T10:05:00+00:00", "api_error", outcome="invalid_input", detail='{"status": 400}')
        self.assertEqual(usage_report(self.board)["error_places"], [
            {"code": "invalid_input", "actor": "agent", "place": "board.add_artifact:12", "count": 2}])

    def test_same_second_order_and_unlinked_posts_are_reported(self):
        ts = "2026-12-01T10:00:00+00:00"
        self.add(ts, "action", outcome="before")
        self.add(ts, "attempt_state", outcome="succeeded", attempt="AT-1")
        self.add(ts, "action", outcome="after")
        self.add(ts, "attempt_state", outcome="failed", attempt="AT-2")
        self.add(ts, "action", task=None, repo=None, outcome="task")
        report = usage_report(self.board, since="2026-12-01T17:00:00+07:00")
        self.assertEqual(report["turnaround_minutes"], {"count": 1, "median": 0, "max": 0})
        self.assertEqual(report["attempts_without_later_human_post"], 1)
        self.assertEqual(report["human_post_requests"], 3)
        self.assertEqual(report["post_requests_missing_task"], 1)
        self.assertEqual(report["post_requests_missing_repo"], 1)


class UserEffortReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self.board = Board(Path(self._tmp.name) / "board")
        self.addCleanup(self.board.close)
        self.conn = self.board.store.conn

    def card(self, done: str | None) -> str:
        task_id = self.board.create_task(self.repo, "Card")["task_id"]
        step_id = self.board.add_step(task_id, "decide", "user")["step_id"]
        if done == "step":
            self.board.complete_user_step(task_id, step_id)
        elif done == "closed":
            self.board.close_task(task_id, "closed by hand")
        return task_id

    def add(self, ts, task, actor, surface, event="action", outcome="send"):
        self.conn.execute(
            "INSERT INTO usage_events (ts, event, actor, surface, repo_id, task_id, outcome, detail_json)"
            " VALUES (?, ?, ?, ?, 'r1', ?, ?, '{}')", (ts, event, actor, surface, task, outcome))

    def posts(self, task, actor, surface, count, ts="2026-12-01T10:00:00+00:00"):
        for _ in range(count):
            self.add(ts, task, actor, surface)

    def test_cards_split_hand_actions_into_user_ui_and_coordinator(self):
        task = self.card(done=None)
        self.posts(task, "user", "ui", 3)
        self.posts(task, "user", "cli", 1)
        self.posts(task, "coordinator", "cli", 2)
        self.posts(task, "agent", "api", 1)
        self.add("2026-12-01T10:00:00+00:00", task, "user", "ui", event="step_done", outcome=None)
        card = {c["task_id"]: c for c in usage_report(self.board)["cards"]}[task]
        self.assertEqual(card["user_ui_actions"], 3)  # a user POST from the CLI and a logged business event do not count
        self.assertEqual(card["coordinator_actions"], 2)
        self.assertEqual(card["hand_actions"], 6)  # unchanged: every user or coordinator POST
        self.assertEqual(card["human_post_requests"], 6)
        self.assertIn("minutes_open", card)
        self.assertIn("observed_span_minutes", card)

    def test_user_effort_summarises_only_cards_done_at_report_time(self):
        by_step = self.card(done="step")
        closed = self.card(done="closed")
        third = self.card(done="step")
        open_card = self.card(done=None)
        self.posts(by_step, "user", "ui", 3)
        self.posts(by_step, "coordinator", "cli", 2)
        self.posts(closed, "coordinator", "api", 1)
        self.posts(third, "user", "ui", 1)
        self.posts(third, "coordinator", "cli", 4)
        self.posts(open_card, "user", "ui", 5)
        effort = usage_report(self.board)["user_effort"]
        self.assertEqual(effort, {
            "done_cards": 3,
            "user_ui_actions": {"median": 1, "p90": 3},
            "coordinator_actions": {"median": 2, "p90": 4},
            "share_without_user_ui_actions": 0.333,
        })

    def test_user_effort_counts_only_cards_seen_in_the_window(self):
        old = self.card(done="closed")
        recent = self.card(done="closed")
        # Board-made events for both cards carry the current time; move the old card's out of the window.
        self.conn.execute("UPDATE usage_events SET ts = '2020-01-01T00:00:00+00:00' WHERE task_id = ?", (old,))
        self.posts(old, "user", "ui", 7, ts="2020-01-01T00:00:00+00:00")
        self.posts(recent, "user", "ui", 2)
        effort = usage_report(self.board, since="2026-01-01")["user_effort"]
        self.assertEqual(effort["done_cards"], 1)
        self.assertEqual(effort["user_ui_actions"], {"median": 2, "p90": 2})
        self.assertEqual(effort["share_without_user_ui_actions"], 0.0)

    def test_user_effort_with_no_done_card_has_no_numbers(self):
        self.posts(self.card(done=None), "user", "ui", 2)
        self.assertEqual(usage_report(self.board)["user_effort"], {
            "done_cards": 0,
            "user_ui_actions": {"median": None, "p90": None},
            "coordinator_actions": {"median": None, "p90": None},
            "share_without_user_ui_actions": None,
        })


class StaleSessionsReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self.board = Board(Path(self._tmp.name) / "board")
        self.addCleanup(self.board.close)

    def _make_card_attempt(
        self,
        *,
        role: str = "implementer",
        state: str = "succeeded",
        mark: str | None = "writer_open",
        keep_open: bool = False,
        card_done: bool = True,
        hours_ago: float = 4.0,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        moment = now or datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        task_id = self.board.create_task(self.repo, "T")["task_id"]
        step_id = self.board.add_step(task_id, "do work", role)["step_id"]
        if not card_done:
            self.board.add_step(task_id, "next step", "verifier")
        intent = self.board.submit_intent(
            task_id=task_id,
            step_id=step_id,
            target={"adapter": "orca-orchestration", "session_ref": "agy-main"},
        )
        attempt_id = intent["attempt_ids"][-1]
        self.board.claim_next("worker-1")
        self.board.transition_attempt(attempt_id, "accepted", {"ref": {"worker_handle": "term-1"}})
        if state in ("running", "succeeded", "failed", "cancelled"):
            self.board.transition_attempt(attempt_id, "running", {})
        if state in ("succeeded", "failed", "cancelled"):
            self.board.transition_attempt(attempt_id, state, {"summary": "done"})
        if mark is not None:
            self.board.set_session_mark(attempt_id, mark)
        if keep_open:
            self.board.request_keep_open(attempt_id)
        updated_at = (moment - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
        with self.board.store.transaction() as conn:
            conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (updated_at, task_id))
        return task_id, attempt_id

    def test_lists_done_cards_with_stale_open_sessions_and_excludes_others(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        old_task, old_attempt = self._make_card_attempt(role="implementer", mark="writer_open", hours_ago=5.0, now=now)
        kept_task, kept_attempt = self._make_card_attempt(role="recorder", mark="kept_open", hours_ago=3.0, now=now)
        # Excluded cases:
        self._make_card_attempt(role="implementer", mark="writer_open", keep_open=True, hours_ago=6.0, now=now)
        self._make_card_attempt(role="implementer", mark="writer_open", card_done=False, hours_ago=6.0, now=now)
        self._make_card_attempt(role="implementer", mark="writer_open", hours_ago=1.5, now=now)
        self._make_card_attempt(role="implementer", mark="released", hours_ago=6.0, now=now)
        self._make_card_attempt(role="implementer", state="failed", mark="writer_open", hours_ago=6.0, now=now)

        rows = stale_sessions(self.board, older_than_hours=2.0, now=now)
        self.assertEqual(
            rows,
            [
                {
                    "attempt_id": old_attempt,
                    "task_id": old_task,
                    "role": "implementer",
                    "mark": "writer_open",
                    "hours_since_card_done": 5.0,
                },
                {
                    "attempt_id": kept_attempt,
                    "task_id": kept_task,
                    "role": "recorder",
                    "mark": "kept_open",
                    "hours_since_card_done": 3.0,
                },
            ],
        )

        report = usage_report(self.board)
        self.assertEqual([r["attempt_id"] for r in report["stale_sessions"]], [old_attempt, kept_attempt])
        self.assertEqual(report["stale_sessions_total"], 2)

        # Exact cutoff (age == older_than_hours) is not older than older_than_hours.
        self._make_card_attempt(role="implementer", mark="writer_open", hours_ago=2.0, now=now)
        self.assertEqual([r["attempt_id"] for r in stale_sessions(self.board, older_than_hours=2.0, now=now)],
                         [old_attempt, kept_attempt])

    def test_caps_stale_sessions_at_50_and_reports_total_count(self):
        now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        created = []
        for i in range(55):
            hours = 3.0 + i * 0.1
            _, attempt_id = self._make_card_attempt(mark="writer_open", hours_ago=hours, now=now)
            created.append((hours, attempt_id))

        limited = stale_sessions(self.board, older_than_hours=2.0, now=now)
        self.assertEqual(len(limited), 50)
        expected_top = [attempt_id for _, attempt_id in sorted(created, reverse=True)[:50]]
        self.assertEqual([row["attempt_id"] for row in limited], expected_top)

        report = usage_report(self.board)
        self.assertEqual(len(report["stale_sessions"]), 50)
        self.assertEqual(report["stale_sessions_total"], 55)


class AttemptLagReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = Board(Path(self._tmp.name) / "board")
        self.addCleanup(self.board.close)
        self.conn = self.board.store.conn
        self._seq = 0

    def _ensure_repo_task_step(self, repo_id: str, task_id: str, step_id: str) -> None:
        ts = "2026-12-01T00:00:00+00:00"
        self.conn.execute(
            "INSERT OR IGNORE INTO repos (repo_id, display_name, kind, created_at) VALUES (?, ?, 'git', ?)",
            (repo_id, repo_id, ts),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO tasks (task_id, repo_id, title, status, revision, created_at, updated_at)"
            " VALUES (?, ?, 'Task', 'ready', 1, ?, ?)",
            (task_id, repo_id, ts, ts),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO steps (step_id, task_id, position, title, role, acceptance_json, max_loops, created_at)"
            " VALUES (?, ?, ?, 'Work', 'implementer', '[]', 2, ?)",
            (step_id, task_id, self._seq + 1, ts),
        )

    def _insert_attempt(
        self,
        events: list[tuple[str, str]],
        *,
        adapter: str | None = "orca-orchestration",
        input_json: str | None = None,
        repo_id: str = "r1",
    ) -> str:
        self._seq += 1
        idx = self._seq
        task_id = f"T-{repo_id}"
        step_id = f"S-{idx}"
        intent_key = f"intent-{idx}"
        attempt_id = f"AT-{idx}"
        self._ensure_repo_task_step(repo_id, task_id, step_id)

        if input_json is None:
            input_json = (
                f'{{"target": {{"adapter": "{adapter}"}}}}' if adapter is not None else "{}"
            )

        final_state = events[-1][0] if events else "queued"
        ts = events[0][1] if events else "2026-12-01T10:00:00+00:00"
        self.conn.execute(
            "INSERT INTO dispatch_intents (intent_key, task_id, step_id, decision_revision, input_json, input_hash,"
            " resolved_json, status, status_reason, created_by, created_at, updated_at)"
            " VALUES (?, ?, ?, 1, ?, ?, NULL, 'ready', NULL, 'user', ?, ?)",
            (intent_key, task_id, step_id, input_json, f"hash-{idx}", ts, ts),
        )
        self.conn.execute(
            "INSERT INTO attempts (attempt_id, intent_key, number, state, request_id, claimed_by, claimed_at,"
            " created_by, created_at, updated_at)"
            " VALUES (?, ?, 1, ?, ?, NULL, NULL, 'user', ?, ?)",
            (attempt_id, intent_key, final_state, f"req-{idx}", ts, ts),
        )
        prev_state = None
        for seq, (to_state, created_at) in enumerate(events, start=1):
            self.conn.execute(
                "INSERT INTO attempt_events (attempt_id, seq, from_state, to_state, evidence_json, created_at)"
                " VALUES (?, ?, ?, ?, '{}', ?)",
                (attempt_id, seq, prev_state, to_state, created_at),
            )
            prev_state = to_state
        return attempt_id

    def test_empty_board_returns_empty_by_adapter(self):
        report = usage_report(self.board)
        lag = report["attempt_lag_ms"]
        self.assertEqual(lag["by_adapter"], [])
        self.assertIsInstance(lag["note"], str)
        self.assertIn("queue_wait", lag["note"])
        self.assertIn("to_running", lag["note"])

    def test_orca_like_attempt_reports_exact_ms_without_to_running(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00.000+00:00"),
            ("claimed", "2026-12-01T10:00:00.290+00:00"),
            ("accepted", "2026-12-01T10:00:01.040+00:00"),
            ("succeeded", "2026-12-01T10:00:05.540+00:00"),
        ], adapter="orca-orchestration")

        lag = usage_report(self.board)["attempt_lag_ms"]
        self.assertEqual(len(lag["by_adapter"]), 1)
        row = lag["by_adapter"][0]
        self.assertEqual(row["adapter"], "orca-orchestration")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["reached_running"], 0)
        self.assertEqual(
            row["stages"],
            [
                {"stage": "queue_wait", "count": 1, "median": 290, "p90": 290, "max": 290},
                {"stage": "handoff", "count": 1, "median": 750, "p90": 750, "max": 750},
                {"stage": "work", "count": 1, "median": 4500, "p90": 4500, "max": 4500},
                {"stage": "total", "count": 1, "median": 5540, "p90": 5540, "max": 5540},
            ],
        )

    def test_subprocess_like_attempt_uses_running_for_handoff_to_running_and_work(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00.000+00:00"),
            ("claimed", "2026-12-01T10:00:00.100+00:00"),
            ("running", "2026-12-01T10:00:00.600+00:00"),
            ("succeeded", "2026-12-01T10:00:02.600+00:00"),
        ], adapter="subprocess")

        row = usage_report(self.board)["attempt_lag_ms"]["by_adapter"][0]
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["reached_running"], 1)
        self.assertEqual(
            row["stages"],
            [
                {"stage": "queue_wait", "count": 1, "median": 100, "p90": 100, "max": 100},
                {"stage": "handoff", "count": 1, "median": 500, "p90": 500, "max": 500},
                {"stage": "to_running", "count": 1, "median": 600, "p90": 600, "max": 600},
                {"stage": "work", "count": 1, "median": 2000, "p90": 2000, "max": 2000},
                {"stage": "total", "count": 1, "median": 2600, "p90": 2600, "max": 2600},
            ],
        )

    def test_two_adapters_sorted_by_adapter_name(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:01+00:00"),
        ], adapter="zebra")
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:02+00:00"),
        ], adapter="alpha")

        rows = usage_report(self.board)["attempt_lag_ms"]["by_adapter"]
        self.assertEqual([r["adapter"] for r in rows], ["alpha", "zebra"])

    def test_cancelled_attempt_contributes_queue_wait_but_no_work_or_total(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:01+00:00"),
            ("accepted", "2026-12-01T10:00:02+00:00"),
            ("cancelled", "2026-12-01T10:00:05+00:00"),
        ])

        row = usage_report(self.board)["attempt_lag_ms"]["by_adapter"][0]
        self.assertEqual([s["stage"] for s in row["stages"]], ["queue_wait", "handoff"])
        self.assertEqual(row["stages"][0]["median"], 1000)

    def test_in_progress_accepted_attempt_contributes_queue_wait_and_handoff_only(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:01+00:00"),
            ("accepted", "2026-12-01T10:00:03+00:00"),
        ])

        row = usage_report(self.board)["attempt_lag_ms"]["by_adapter"][0]
        self.assertEqual(
            row["stages"],
            [
                {"stage": "queue_wait", "count": 1, "median": 1000, "p90": 1000, "max": 1000},
                {"stage": "handoff", "count": 1, "median": 2000, "p90": 2000, "max": 2000},
            ],
        )

    def test_median_and_p90_over_ten_values(self):
        # Insert out of order so sorting inside the aggregator is exercised.
        wait_ms_values = [700, 100, 900, 400, 1000, 200, 600, 300, 800, 500]
        base = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
        for wait_ms in wait_ms_values:
            claimed = (base + timedelta(milliseconds=wait_ms)).isoformat()
            self._insert_attempt([
                ("queued", base.isoformat()),
                ("claimed", claimed),
            ])

        row = usage_report(self.board)["attempt_lag_ms"]["by_adapter"][0]
        self.assertEqual(row["attempts"], 10)
        self.assertEqual(
            row["stages"],
            [{"stage": "queue_wait", "count": 10, "median": 550.0, "p90": 900, "max": 1000}],
        )

    def test_repo_id_and_since_filters_apply_to_queued_instant(self):
        # Excluded by since (queued before cutoff, even though claimed/succeeded after cutoff).
        self._insert_attempt([
            ("queued", "2026-12-01T09:59:59+00:00"),
            ("claimed", "2026-12-01T10:00:05+00:00"),
            ("accepted", "2026-12-01T10:00:06+00:00"),
            ("succeeded", "2026-12-01T10:00:07+00:00"),
        ], repo_id="r1", adapter="a1")
        # Included by both repo_id='r1' and since='2026-12-01T17:00:00+07:00' (== 10:00:00Z).
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:02+00:00"),
        ], repo_id="r1", adapter="a1")
        # Excluded by repo_id='r1', included when repo_id is None.
        self._insert_attempt([
            ("queued", "2026-12-01T10:05:00+00:00"),
            ("claimed", "2026-12-01T10:05:03+00:00"),
        ], repo_id="r2", adapter="a2")

        all_recent = usage_report(self.board, since="2026-12-01T17:00:00+07:00")["attempt_lag_ms"]
        self.assertEqual([r["adapter"] for r in all_recent["by_adapter"]], ["a1", "a2"])
        self.assertEqual(all_recent["by_adapter"][0]["attempts"], 1)

        r1_only = usage_report(self.board, repo_id="r1", since="2026-12-01T17:00:00+07:00")["attempt_lag_ms"]
        self.assertEqual(len(r1_only["by_adapter"]), 1)
        self.assertEqual(r1_only["by_adapter"][0]["adapter"], "a1")
        self.assertEqual(r1_only["by_adapter"][0]["stages"][0]["median"], 2000)

    def test_missing_target_or_unparsable_input_json_counts_under_unknown(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:01+00:00"),
        ], input_json="{}")
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00+00:00"),
            ("claimed", "2026-12-01T10:00:03+00:00"),
        ], input_json="not valid json")

        rows = usage_report(self.board)["attempt_lag_ms"]["by_adapter"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["adapter"], "unknown")
        self.assertEqual(rows[0]["attempts"], 2)
        self.assertEqual(rows[0]["stages"][0]["median"], 2000.0)

    def test_skips_attempts_without_queued_and_clamps_negative_deltas(self):
        self._insert_attempt([
            ("claimed", "2026-12-01T10:00:01+00:00"),
            ("succeeded", "2026-12-01T10:00:02+00:00"),
        ], adapter="no-queue")
        # Event before queued is ignored; negative delta is clamped to 0.
        self._insert_attempt([
            ("claimed", "2026-12-01T09:59:50+00:00"),
            ("queued", "2026-12-01T10:00:05+00:00"),
            ("claimed", "2026-12-01T10:00:04+00:00"),
            ("accepted", "2026-12-01T10:00:06+00:00"),
            ("running", "2026-12-01T10:00:07+00:00"),
            ("failed", "2026-12-01T10:00:10+00:00"),
        ], adapter="clamped")

        rows = usage_report(self.board)["attempt_lag_ms"]["by_adapter"]
        self.assertEqual([r["adapter"] for r in rows], ["clamped"])
        row = rows[0]
        self.assertEqual(row["reached_running"], 1)
        self.assertEqual(
            row["stages"],
            [
                {"stage": "queue_wait", "count": 1, "median": 0, "p90": 0, "max": 0},
                {"stage": "handoff", "count": 1, "median": 2000, "p90": 2000, "max": 2000},
                {"stage": "to_running", "count": 1, "median": 2000, "p90": 2000, "max": 2000},
                {"stage": "work", "count": 1, "median": 4000, "p90": 4000, "max": 4000},
                {"stage": "total", "count": 1, "median": 5000, "p90": 5000, "max": 5000},
            ],
        )


    def test_accepted_and_running_prefers_accepted_for_handoff_and_work(self):
        self._insert_attempt([
            ("queued", "2026-12-01T10:00:00.000+00:00"),
            ("claimed", "2026-12-01T10:00:00.100+00:00"),
            ("accepted", "2026-12-01T10:00:00.400+00:00"),
            ("running", "2026-12-01T10:00:00.900+00:00"),
            ("succeeded", "2026-12-01T10:00:03.400+00:00"),
        ], adapter="hybrid")

        row = usage_report(self.board)["attempt_lag_ms"]["by_adapter"][0]
        self.assertEqual(row["reached_running"], 1)
        self.assertEqual(
            row["stages"],
            [
                {"stage": "queue_wait", "count": 1, "median": 100, "p90": 100, "max": 100},
                {"stage": "handoff", "count": 1, "median": 300, "p90": 300, "max": 300},
                {"stage": "to_running", "count": 1, "median": 900, "p90": 900, "max": 900},
                {"stage": "work", "count": 1, "median": 3000, "p90": 3000, "max": 3000},
                {"stage": "total", "count": 1, "median": 3400, "p90": 3400, "max": 3400},
            ],
        )


if __name__ == "__main__":
    unittest.main()
