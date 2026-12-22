"""F25 + F26: tag attempts that probably stopped on quota, and keep a history of stall flags."""

import json
from datetime import datetime, timedelta, timezone

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from test_model_report import CHOICE, FakeMeter
from test_orchestration_dispatch import OrchestrationBase

from agent_handoff.agents import AgentProfile
from agent_handoff.dispatch import Dispatcher
from agent_handoff.usage_report import usage_report

NO_OUTPUT = {"via": "orca_worker_status", "host_state": "failed", "stage": "input_accepted",
             "reason": "worker failed on host with no terminal output"}


def usage_rows(board, *names):
    marks = ",".join("?" for _ in names)
    rows = board.store.conn.execute(
        f"SELECT event, attempt_id, outcome, detail_json FROM usage_events WHERE event IN ({marks}) ORDER BY seq",
        names,
    ).fetchall()
    return [{"event": r["event"], "attempt_id": r["attempt_id"], "outcome": r["outcome"],
             "detail": json.loads(r["detail_json"])} for r in rows]


class QuotaStopTagTest(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.board.agent_registry.add(AgentProfile(name="agy", agent_cli="agy", model="gemini-4-neon-high"))
        self.meter = FakeMeter(self.fake, {"group": "Gemini Models", "weekly": 0.80, "five_hour": 0.03})
        self.dispatcher.transports["fake"] = self.meter

    def failed(self, evidence=NO_OUTPUT, step_id=None):
        key = self.submit(**({"step_id": step_id} if step_id else {}))["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.complete_attempt(attempt, "failed", {**evidence, "model_choice": CHOICE})
        return attempt

    def test_a_silent_failure_with_a_low_reading_after_is_tagged_as_a_likely_quota_stop(self):
        attempt = self.failed()
        self.dispatcher.record_quota()
        events = usage_rows(self.board, "model_quota_limit")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["attempt_id"], attempt)
        self.assertEqual(events[0]["detail"], {"source": "reading_after", "window": "five_hour"})
        view = self.board.get_attempt(attempt)
        self.assertEqual(view["state"], "failed")
        self.assertEqual(view["events"][-1]["to"], "failed")
        # The event log is never rewritten: the likely cause lives with the reading taken after the attempt.
        self.assertNotIn("likely_cause", view["events"][-1]["evidence"])
        self.assertEqual(view["quota_after"]["likely_cause"], "quota")
        self.assertEqual(self.board.quota_mark(attempt)["likely_cause"], "quota")
        self.assertEqual(self.board.agent_registry.get("agy").blocks, {})
        self.dispatcher.record_quota()  # read once: no second event
        self.assertEqual(len(usage_rows(self.board, "model_quota_limit")), 1)

    def test_the_weekly_window_counts_too(self):
        self.meter.reading = {"group": "Gemini Models", "weekly": 0.05, "five_hour": 0.60}
        self.failed()
        self.dispatcher.record_quota()
        self.assertEqual([e["detail"]["window"] for e in usage_rows(self.board, "model_quota_limit")], ["weekly"])

    def test_a_healthy_reading_after_records_nothing(self):
        self.meter.reading = {"group": "Gemini Models", "weekly": 0.80, "five_hour": 0.30}
        attempt = self.failed()
        self.dispatcher.record_quota()
        self.assertEqual(usage_rows(self.board, "model_quota_limit"), [])
        self.assertNotIn("likely_cause", self.board.get_attempt(attempt)["events"][-1]["evidence"])
        self.assertNotIn("likely_cause", self.board.quota_mark(attempt))

    def test_a_failure_already_classified_as_quota_is_not_counted_twice(self):
        attempt = self.failed({**NO_OUTPUT, "cause": "quota", "reason": "usage limit reached"})
        self.dispatcher.record_quota()
        events = usage_rows(self.board, "model_quota_limit")
        self.assertEqual([(e["attempt_id"], e["outcome"]) for e in events], [(attempt, "failed")])
        self.assertNotIn("source", events[0]["detail"])

    def test_a_failure_with_another_recognised_cause_is_not_tagged(self):
        self.failed({**NO_OUTPUT, "cause": "auth", "reason": "not logged in"})
        self.dispatcher.record_quota()
        self.assertEqual(usage_rows(self.board, "model_quota_limit"), [])

    def test_a_succeeded_attempt_is_never_tagged(self):
        key = self.submit()["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.complete_attempt(attempt, "succeeded", {"via": "test", "model_choice": CHOICE})
        self.dispatcher.record_quota()
        self.assertEqual(usage_rows(self.board, "model_quota_limit"), [])

    def test_the_usage_report_counts_tagged_attempts_as_hitting_quota(self):
        self.failed()
        self.dispatcher.record_quota()
        self.assertEqual(usage_report(self.board)["model_routing"]["attempts_hitting_quota"], 1)


class StallHistoryTest(OrchestrationBase):
    AFTER = 300.0

    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        transport = self.dispatcher.transports["orca-orchestration"]
        self.dispatcher = Dispatcher(self.board, {"orca-orchestration": transport}, worker_id="w1",
                                     stall_after_seconds=self.AFTER, clock=lambda: self.now)
        self.attempt = self.submit_and_send()["attempt_id"]
        self.dispatch_id = next(iter(self.orca.dispatches))
        self.orca.set_state(self.dispatch_id, "ready", stage="input_accepted")

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    def flag(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER + 1)
        self.assertEqual(len(self.dispatcher.watch_stalls()), 1)

    def stall_events(self):
        return usage_rows(self.board, "stall_flagged", "stall_cleared")

    def test_an_idle_agent_that_is_not_yet_flagged_logs_nothing(self):
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER - 1)
        self.dispatcher.watch_stalls()
        self.orca.set_activity(self.dispatch_id, "working")
        self.dispatcher.watch_stalls()
        self.assertEqual(self.stall_events(), [])

    def test_a_flag_cleared_by_activity_is_logged_as_a_false_alarm(self):
        self.flag()
        self.advance(60)
        self.dispatcher.watch_stalls()  # still idle: no second flag
        self.orca.set_activity(self.dispatch_id, "working")
        self.dispatcher.watch_stalls()
        events = self.stall_events()
        self.assertEqual([e["event"] for e in events], ["stall_flagged", "stall_cleared"])
        self.assertTrue(all(e["attempt_id"] == self.attempt for e in events))
        flagged, cleared = events[0]["detail"], events[1]["detail"]
        self.assertEqual(flagged["idle_seconds"], self.AFTER + 1)
        self.assertEqual(flagged["host_state"], "ready")
        self.assertEqual(flagged["stage"], "input_accepted")
        self.assertEqual(cleared["reason"], "activity")
        self.assertEqual(cleared["idle_seconds"], self.AFTER + 61)
        self.assertNotIn("final_state", cleared)

    def test_a_flag_cleared_because_the_attempt_succeeded_records_the_final_state(self):
        self.flag()
        self.board.complete_attempt(self.attempt, "succeeded", {"via": "cli"})
        self.dispatcher.watch_stalls()
        events = self.stall_events()
        self.assertEqual([e["event"] for e in events], ["stall_flagged", "stall_cleared"])
        self.assertEqual(events[1]["detail"]["reason"], "ended")
        self.assertEqual(events[1]["detail"]["final_state"], "succeeded")
        self.dispatcher.watch_stalls()
        self.assertEqual(len(self.stall_events()), 2)

    def test_abandoning_a_flagged_attempt_logs_it_as_ended_cancelled(self):
        self.flag()
        self.dispatcher.abandon_stalled(self.attempt)
        cleared = self.stall_events()[-1]
        self.assertEqual(cleared["event"], "stall_cleared")
        self.assertEqual(cleared["detail"]["reason"], "ended")
        self.assertEqual(cleared["detail"]["final_state"], "cancelled")

    def test_the_usage_report_summarises_stalls(self):
        self.flag()
        self.orca.set_activity(self.dispatch_id, "working")
        self.dispatcher.watch_stalls()
        self.orca.set_activity(self.dispatch_id, "idle")
        self.dispatcher.watch_stalls()
        self.advance(self.AFTER + 99)
        self.dispatcher.watch_stalls()
        self.board.complete_attempt(self.attempt, "failed", {"via": "cli"})
        self.dispatcher.watch_stalls()
        stalls = usage_report(self.board)["stalls"]
        self.assertEqual(stalls["flagged"], 2)
        self.assertEqual(stalls["cleared_by_activity"], 1)
        self.assertEqual(stalls["cleared_by_end"], {"failed": 1})
        self.assertEqual(stalls["idle_seconds_at_flag"], {"median": 350.0, "p90": 399})

    def test_an_empty_log_reports_no_stalls(self):
        self.assertEqual(usage_report(self.board)["stalls"], {
            "flagged": 0, "cleared_by_activity": 0, "cleared_by_end": {},
            "idle_seconds_at_flag": {"median": None, "p90": None}})


if __name__ == "__main__":
    import unittest

    unittest.main()
