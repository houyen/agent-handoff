import json
import os
import subprocess
import sys
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from test_model_routing import RoutingBase

from agent_handoff.errors import TransportError
from agent_handoff.model_report import model_report

SRC = Path(__file__).resolve().parents[1] / "src"
CHOICE = {"profile": "agy", "model": "gemini-4-neon-high", "tier": "strong", "group": "Gemini Models",
          "reason": "x", "downgraded": False, "quota_before": {"weekly": 0.97, "five_hour": 0.99}}


class QuotaBeforeTest(RoutingBase):
    def test_the_choice_records_what_the_chosen_group_had_left_at_the_time(self):
        _, hints = self.send(role="verifier", tier="auto")
        before = hints["choice"]["quota_before"]
        self.assertAlmostEqual(before["weekly"], 0.971, places=3)
        self.assertAlmostEqual(before["five_hour"], 0.9899, places=3)

    def test_when_a_fresh_reading_fails_no_cached_quota_is_recorded_for_a_send(self):
        self.transport.preview("agy", "verifier", "auto")
        self.agy.fail = True
        hints = {"role": "verifier", "tier": "auto"}
        self.transport.send("agy", "do it", "r1", hints=hints)
        self.assertIn("choice", hints)
        self.assertNotIn("quota_before", hints["choice"])
        self.assertIn("earlier reading", hints["choice"]["reason"])

    def test_when_a_fresh_reading_fails_and_last_reading_is_older_than_ten_minutes_send_fails(self):
        from datetime import datetime, timedelta, timezone
        from test_orca_worker_transport import FakeClock
        from agent_handoff.agent_quota import QuotaReader
        from agent_handoff.orca_cli import OrcaCli
        from agent_handoff.orca_worker_transport import OrcaWorkerTransport

        now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        clock = FakeClock()
        transport = OrcaWorkerTransport(
            OrcaCli(binary="/fake/orca", runner=self.orca),
            self.registry,
            namespace="ns",
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            quota=QuotaReader(self.agy, clock=lambda: now),
            clock=lambda: now,
        )
        transport.preview("agy", "verifier", "auto")
        now += timedelta(minutes=10, seconds=1)
        self.agy.fail = True
        hints = {"role": "verifier", "tier": "auto"}
        with self.assertRaises(TransportError) as raised:
            transport.send("agy", "do it", "r1", hints=hints)
        self.assertEqual(raised.exception.code, "quota_unreadable")
        self.assertNotIn("choice", hints)

    def test_a_fresh_reading_after_the_work_reports_the_same_group(self):
        _, hints = self.send(role="verifier", tier="auto")
        got = self.transport.quota_reading(hints["choice"])
        self.assertEqual(got["group"], "Gemini Models")
        self.assertIn("weekly", got)

    def test_the_reading_after_asks_the_account_again_instead_of_using_the_remembered_one(self):
        _, hints = self.send(role="verifier", tier="auto")
        reads = len([c for c in self.agy.calls if "/usage" in c])
        self.transport.quota_reading(hints["choice"])
        self.assertEqual(len([c for c in self.agy.calls if "/usage" in c]), reads + 1)


class FakeMeter:
    """A transport that can say how much quota an account has left, like the Orca one."""

    def __init__(self, inner, reading=None, error=False):
        self.inner, self.reading, self.error, self.reads = inner, reading, error, 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def quota_reading(self, choice):
        self.reads += 1
        if self.error:
            raise TransportError("agy is not available", code="quota_unreadable")
        return self.reading


class RecordQuotaTest(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.meter = FakeMeter(self.fake, {"group": "Gemini Models", "weekly": 0.95, "five_hour": 0.90})
        self.dispatcher.transports["fake"] = self.meter

    def finished(self, choice=CHOICE):
        key = self.submit()["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.complete_attempt(attempt, "succeeded", {"via": "test", **({"model_choice": choice} if choice else {})})
        return attempt

    def test_a_finished_attempt_gets_one_reading_after_it(self):
        attempt = self.finished()
        done = self.dispatcher.record_quota()
        self.assertEqual([v["attempt_id"] for v in done], [attempt])
        self.assertEqual(self.board.quota_mark(attempt)["weekly"], 0.95)
        self.assertEqual(self.dispatcher.record_quota(), [])
        self.assertEqual(self.meter.reads, 1)

    def test_attempts_without_a_model_choice_are_left_alone(self):
        self.finished(choice=None)
        self.assertEqual(self.dispatcher.record_quota(), [])
        self.assertEqual(self.meter.reads, 0)

    def test_an_unreadable_account_is_noted_once_not_asked_for_again_every_pass(self):
        attempt = self.finished()
        self.meter.error = True
        self.dispatcher.record_quota()
        self.dispatcher.record_quota()
        self.assertEqual(self.meter.reads, 1)
        self.assertTrue(self.board.quota_mark(attempt)["unreadable"])

    def test_a_transport_that_cannot_read_quota_is_ignored(self):
        self.dispatcher.transports["fake"] = self.fake
        self.finished()
        self.assertEqual(self.dispatcher.record_quota(), [])


class ReportTest(base.DispatchBase):
    def finish(self, model, outcome, seconds, before, after, tier="strong", downgraded=False):
        step = self.board.add_step(self.task, f"step for {model} {seconds}", "implementer")["step_id"]
        key = self.submit(step_id=step)["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        choice = {**CHOICE, "model": model, "tier": tier, "downgraded": downgraded,
                  "quota_before": {"weekly": before[0], "five_hour": before[1]}}
        self.board.complete_attempt(attempt, outcome, {"via": "test", "model_choice": choice})
        conn = self.board.store.conn
        conn.execute("UPDATE attempt_events SET created_at = '2026-11-30T09:00:00+00:00' WHERE attempt_id = ? AND to_state = 'claimed'", (attempt,))
        stop = f"2026-11-30T09:{seconds // 60:02d}:{seconds % 60:02d}+00:00"
        conn.execute("UPDATE attempt_events SET created_at = ? WHERE attempt_id = ? AND to_state = ?", (stop, attempt, outcome))
        conn.commit()
        self.board.set_quota_mark(attempt, {"group": "Gemini Models", "weekly": after[0], "five_hour": after[1]})
        return attempt

    def test_the_report_groups_attempts_by_model_with_outcomes_time_and_quota_spent(self):
        self.finish("gemini-4-neon-high", "succeeded", 120, (0.97, 0.99), (0.95, 0.93))
        self.finish("gemini-4-neon-high", "failed", 60, (0.95, 0.93), (0.94, 0.91))
        self.finish("gemini-4-hydrogen-low", "succeeded", 30, (0.94, 0.91), (0.94, 0.90), tier="fast")
        report = model_report(self.board)
        rows = {r["model"]: r for r in report["models"]}
        neon = rows["gemini-4-neon-high"]
        self.assertEqual((neon["attempts"], neon["succeeded"], neon["failed"]), (2, 1, 1))
        self.assertEqual(neon["avg_seconds"], 90)
        self.assertAlmostEqual(neon["avg_weekly_spent_points"], 1.5)  # (2 + 1) / 2 percentage points
        self.assertAlmostEqual(neon["avg_five_hour_spent_points"], 4.0)  # (6 + 2) / 2
        self.assertEqual(rows["gemini-4-hydrogen-low"]["tier"], "fast")
        self.assertIn("other work", report["note"])  # the figures include whatever else used the account

    def test_attempts_without_a_reading_after_still_count_but_have_no_quota_figures(self):
        key = self.submit()["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.complete_attempt(attempt, "succeeded", {"via": "test", "model_choice": CHOICE})
        row = model_report(self.board)["models"][0]
        self.assertEqual(row["attempts"], 1)
        self.assertIsNone(row["avg_weekly_spent_points"])

    def test_an_empty_board_gives_an_empty_report(self):
        self.assertEqual(model_report(self.board)["models"], [])

    def test_the_command_prints_the_report(self):
        done = subprocess.run([sys.executable, "-m", "agent_handoff", "--home", str(self.home), "report", "models"],
                              capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["result"]["models"], [])
