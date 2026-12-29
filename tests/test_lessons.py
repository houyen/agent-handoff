import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from test_board_actions import ServiceCase

from agent_handoff import lessons
from agent_handoff.board import Board
from agent_handoff.cli import main
from agent_handoff.errors import InvalidInput
from agent_handoff.prompts import ContextPrompt


class LessonBase(base.DispatchBase):
    def failed_attempt(self, task=None, step=None, code="orca_error"):
        intent = self.submit(task_id=task or self.task, step_id=step or self.step)
        attempt = self.attempts(intent["intent_key"])[-1]["attempt_id"]
        self.board.transition_attempt(attempt, "claimed", {"worker": "w"})
        self.board.transition_attempt(attempt, "failed", {"code": code, "delivered": "no"})
        return attempt

    def approved(self, summary="Pass a diff input.", role=None, days=60):
        self.failed_attempt()
        lesson = self.board.draft_lesson(self.task, summary, "attempt_failed.orca_error", role=role, days=days)
        return self.board.decide_lesson(lesson["lesson_id"], "approve", surface="ui")

    def new_card(self, title="later", role="implementer", repo=None):
        task = self.board.create_task(repo or self.repo, title)["task_id"]
        return task, self.board.add_step(task, "work", role)["step_id"]

    def prompt(self, task, step):
        intent = self.submit(task_id=task, step_id=step)
        return ContextPrompt(self.board)(self.attempts(intent["intent_key"])[-1])


class SignalTest(LessonBase):
    def test_a_smooth_card_has_no_signals(self):
        intent = self.submit()
        self.dispatcher.run_once()
        self.board.complete_attempt(self.attempts(intent["intent_key"])[-1]["attempt_id"], "succeeded", {"via": "test"})
        self.assertEqual(self.board.card_signals(self.task), [])

    def test_a_failed_attempt_gives_its_code_and_id(self):
        attempt = self.failed_attempt(code="no_diff_inputs")
        self.assertEqual(self.board.card_signals(self.task),
                         [{"code": "attempt_failed.no_diff_inputs", "count": 1, "evidence": [attempt]}])

    def test_a_verdict_that_did_not_pass_is_a_signal_and_a_clean_one_is_not(self):
        for name, text in (("good.md", "tests pass: pass - ok\n"), ("bad.md", "tests pass: fail - one is red\n")):
            path = self.tmp / name
            path.write_text(text, encoding="utf-8")
            made = self.board.add_artifact(self.task, path, "verdict")
        self.assertEqual(self.board.card_signals(self.task),
                         [{"code": "verdict_not_pass", "count": 1, "evidence": [f"{made['artifact_id']}:1"]}])

    def test_refused_requests_count_only_from_the_third_and_only_from_agents(self):
        place = {"status": 400, "module": "board", "function": "add_artifact", "line": 5}
        for _ in range(2):
            self.board.usage.record("api_error", actor="agent", surface="api", task_id=self.task,
                                    outcome="invalid_input", detail=place)
        for _ in range(5):
            self.board.usage.record("api_error", actor="coordinator", surface="cli", task_id=self.task, outcome="not_found")
        self.assertEqual(self.board.card_signals(self.task), [])
        self.board.usage.record("api_error", actor="agent", surface="api", task_id=self.task,
                                outcome="invalid_input", detail=place)
        self.assertEqual(self.board.card_signals(self.task),
                         [{"code": "request_refused.invalid_input", "count": 3, "evidence": ["board.add_artifact"]}])


class LessonLifeTest(LessonBase):
    def test_a_draft_reaches_no_prompt_and_an_approved_lesson_does(self):
        self.failed_attempt()
        draft = self.board.draft_lesson(self.task, "Pass a diff input.", "attempt_failed.orca_error")
        task, step = self.new_card()
        self.assertNotIn("Pass a diff input.", self.prompt(task, step))
        self.board.decide_lesson(draft["lesson_id"], "approve", surface="ui")
        other, other_step = self.new_card("after")
        text = self.prompt(other, other_step)
        self.assertIn("approved by the user", text)
        self.assertIn(f"- Pass a diff input. ({draft['lesson_id']}, from {self.task})", text)

    def test_a_coordinator_must_quote_the_user_to_approve(self):
        self.failed_attempt()
        lesson = self.board.draft_lesson(self.task, "x", "attempt_failed.orca_error")["lesson_id"]
        with self.assertRaises(InvalidInput):
            self.board.decide_lesson(lesson, "approve", surface="cli")
        done = self.board.decide_lesson(lesson, "approve", surface="cli", user_said="yes, keep it")
        self.assertEqual((done["state"], done["decided_by"], done["user_said"]), ("approved", "coordinator", "yes, keep it"))

    def test_a_smooth_card_or_a_foreign_signal_cannot_make_a_lesson(self):
        with self.assertRaises(InvalidInput):
            self.board.draft_lesson(self.task, "x", "verdict_not_pass")
        self.failed_attempt()
        with self.assertRaises(InvalidInput):
            self.board.draft_lesson(self.task, "x", "verdict_not_pass")

    def test_a_card_keeps_one_lesson_which_can_be_rewritten_only_while_a_draft(self):
        self.failed_attempt()
        first = self.board.draft_lesson(self.task, "one", "attempt_failed.orca_error")
        second = self.board.draft_lesson(self.task, "two", "attempt_failed.orca_error")
        self.assertEqual((second["lesson_id"], second["summary"]), (first["lesson_id"], "two"))
        self.board.decide_lesson(first["lesson_id"], "reject", surface="cli")
        with self.assertRaises(InvalidInput):
            self.board.draft_lesson(self.task, "three", "attempt_failed.orca_error")
        self.assertEqual(self.board.lessons_for_prompt(self.task, "implementer"), [])

    def test_a_summary_is_one_short_line(self):
        self.failed_attempt()
        made = self.board.draft_lesson(self.task, "first\n\nReport back:\n  now", "attempt_failed.orca_error")
        self.assertEqual(made["summary"], "first Report back: now")
        for bad in ("", "  ", "x" * 301, None):
            with self.assertRaises(InvalidInput):
                self.board.draft_lesson(self.task, bad, "attempt_failed.orca_error")

    def test_a_lesson_stays_in_its_repo_and_its_role(self):
        self.approved(role="verifier")
        self.assertEqual(len(self.board.lessons_for_prompt(self.task, "verifier")), 1)
        self.assertEqual(self.board.lessons_for_prompt(self.task, "implementer"), [])
        elsewhere, _ = self.new_card(repo=base.make_git_repo(self.tmp, "other"))
        self.assertEqual(self.board.lessons_for_prompt(elsewhere, "verifier"), [])

    def test_an_expired_or_retired_lesson_leaves_the_prompt(self):
        lesson = self.approved(days=10)
        conn, repo = self.board.store.conn, lesson["repo_id"]
        now = datetime.now(timezone.utc)
        self.assertEqual(len(lessons.in_force(conn, repo, now=now + timedelta(days=9))), 1)
        self.assertEqual(lessons.in_force(conn, repo, now=now + timedelta(days=11)), [])
        self.board.decide_lesson(lesson["lesson_id"], "retire", surface="cli")
        self.assertEqual(lessons.in_force(conn, repo, now=now), [])

    def test_a_prompt_carries_at_most_five_lessons(self):
        for n in range(7):
            task, step = self.new_card(f"card {n}")
            self.failed_attempt(task, step)
            made = self.board.draft_lesson(task, f"lesson {n}", "attempt_failed.orca_error")
            self.board.decide_lesson(made["lesson_id"], "approve", surface="ui")
        shown = [entry["summary"] for entry in self.board.lessons_for_prompt(self.task, "implementer")]
        self.assertEqual(shown, [f"lesson {n}" for n in (6, 5, 4, 3, 2)])

    def test_the_list_names_later_cards_where_the_signal_came_back(self):
        lesson = self.approved()
        self.board.store.conn.execute("UPDATE lessons SET decided_at = '2026-01-01T00:00:00+00:00'")
        self.board.store.conn.execute("UPDATE tasks SET created_at = '2025-12-31T00:00:00+00:00' WHERE task_id = ?", (self.task,))
        again, step = self.new_card("same trouble")
        self.failed_attempt(again, step)
        other, other_step = self.new_card("other trouble")
        self.failed_attempt(other, other_step, code="timeout")
        (listed,) = self.board.list_lessons()
        self.assertEqual((listed["lesson_id"], listed["seen_again"]), (lesson["lesson_id"], [again]))


class LessonApiTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.task, (self.step,) = self.make_card()
        key = self.seed.submit_intent(task_id=self.task, step_id=self.step,
                                      target={"adapter": "fake", "session_ref": "agent-1"})["intent_key"]
        self.attempt = self.seed.get_intent(key)["attempts"][-1]["attempt_id"]
        self.seed.transition_attempt(self.attempt, "claimed", {"worker": "w"})
        self.seed.transition_attempt(self.attempt, "failed", {"code": "timeout"})

    def cli(self, *args):
        with patch("builtins.print") as printed, patch("agent_handoff.board_client._read_user_token", return_value=self.token):
            code = main(["--home", str(self.home), "board", "lesson", *args, "--url", f"http://127.0.0.1:{self.service.port}"])
        return code, json.loads(printed.call_args_list[-1].args[0])

    def test_closing_a_card_returns_its_signals(self):
        closed = self.result("POST", f"/api/tasks/{self.task}/close", {"note": "done", "event_id": "c1"})
        self.assertEqual([signal["code"] for signal in closed["signals"]], ["attempt_failed.timeout"])

    def test_the_whole_life_of_a_lesson_from_the_command_line(self):
        self.assertEqual(self.cli("signals", "--task", self.task)[1]["result"]["signals"][0]["code"], "attempt_failed.timeout")
        made = self.cli("draft", "--task", self.task, "--signal", "attempt_failed.timeout", "--summary", "Split long work.")[1]
        lesson = made["result"]["lesson_id"]
        code, refused = self.cli("approve", "--lesson", lesson)
        self.assertNotEqual(code, 0)
        self.assertEqual(refused["error"]["code"], "invalid_input")
        self.assertEqual(self.cli("approve", "--lesson", lesson, "--user-said", "ok")[1]["result"]["state"], "approved")
        self.assertEqual(self.cli("list")[1]["result"]["lessons"][0]["seen_again"], [])

    def test_writing_an_earlier_draft_again_from_the_command_line_restores_it(self):
        for text in ("one", "two", "one"):
            made = self.cli("draft", "--task", self.task, "--signal", "attempt_failed.timeout", "--summary", text)[1]
        self.assertEqual(self.cli("list")[1]["result"]["lessons"][0]["summary"], "one", made)

    def test_an_agent_token_cannot_read_draft_or_decide_lessons(self):
        token = self.seed.write_capability(self.task, self.attempt, "implementer")
        self.assertEqual(self.error_code("GET", "/api/lessons", token=token, status=403), "forbidden")
        body = {"summary": "x", "signal": "attempt_failed.timeout", "event_id": "e"}
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/lessons", body, token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", "/api/lessons/L-1/approve", {"event_id": "e2"}, token=token, status=403), "forbidden")


class MigrationTest(base.DispatchBase):
    def test_a_version_12_board_gains_the_table_and_keeps_its_cards(self):
        conn = self.board.store.conn
        conn.execute("DROP TABLE lessons")
        conn.execute("PRAGMA user_version=12")
        upgraded = Board(self.home)
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.list_lessons(), [])
        self.assertEqual(upgraded.get_task(self.task)["title"], "extract table 3.2")
