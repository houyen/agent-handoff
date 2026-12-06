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


if __name__ == "__main__":
    unittest.main()
