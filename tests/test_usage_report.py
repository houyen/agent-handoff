import tempfile
import unittest
from pathlib import Path

from support import SRC  # noqa: F401

from agent_handoff.board import Board
from agent_handoff.usage_report import usage_report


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


if __name__ == "__main__":
    unittest.main()
