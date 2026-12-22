import json
import subprocess
import sys

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import board_signin
from agent_handoff.dispatch import Dispatcher
from support import SRC
from test_board_actions import ServiceCase, TARGET


class CardCloseTest(ServiceCase):
    def close(self, task, note="Completed outside the board"):
        return self.result("POST", f"/api/tasks/{task}/close", {"note": note})

    def detail(self, task):
        return self.result("GET", f"/api/tasks/{task}")

    def test_close_refuses_queued_and_running_attempts(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task, step, TARGET)
        for state in ("queued", "running"):
            if state == "running":
                Dispatcher(self.seed, {"fake": self.fake}).run_once()
            self.assertEqual(self.error_code("POST", f"/api/tasks/{task}/close",
                                             {"note": "Already done"}, status=400), "invalid_input")
            self.assertEqual(self.detail(task)["task"]["status"], "in_progress")

    def test_close_refuses_an_open_question(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task, step, TARGET)
        attempt = Dispatcher(self.seed, {"fake": self.fake}).run_once()["attempt_id"]
        self.seed.set_inbox_state(attempt, {"messages": [{"type": "question", "message_id": "q"}]})
        self.seed.complete_attempt(attempt, "failed", {})
        self.assertEqual(self.error_code("POST", f"/api/tasks/{task}/close",
                                         {"note": "Already done"}, status=400), "invalid_input")

    def test_close_keeps_the_steps_and_first_note_and_reopen_only_restores_its_steps(self):
        task, (sent, unused, voided) = self.make_card(steps=3)
        self.seed.submit_intent(task, sent, TARGET)
        attempt = Dispatcher(self.seed, {"fake": self.fake}).run_once()["attempt_id"]
        self.seed.complete_attempt(attempt, "failed", {})
        key = self.seed.submit_intent(task, voided, TARGET, inputs=[{"artifact_name": "missing"}])["intent_key"]
        self.seed.remove_step(task, voided, reason="Existing void")
        self.assertEqual(self.seed.get_intent(key)["status"], "cancelled")

        closed = self.close(task)
        self.assertEqual(self.close(task, "Different reason"), closed)
        detail = self.detail(task)
        self.assertEqual(detail["task"]["status"], "done")
        self.assertEqual(detail["task"]["closure"]["note"], "Completed outside the board")
        by_id = {step["step_id"]: step for step in detail["steps"]}
        self.assertIsNone(by_id[sent]["voided_at"])
        self.assertIsNotNone(by_id[unused]["voided_at"])
        self.assertEqual(by_id[unused]["void_reason"], "Completed outside the board")
        self.assertEqual(by_id[voided]["void_reason"], "Existing void")
        self.assertEqual(self.result("GET", "/api/board")["columns"]["done"][0]["task_id"], task)
        self.assertEqual(self.error_code("POST", f"/api/attempts/{attempt}/resend", {}, status=400),
                         "invalid_input")

        self.result("POST", f"/api/tasks/{task}/reopen", {})
        reopened = self.detail(task)
        self.assertIsNone(reopened["task"]["closure"])
        self.assertEqual(reopened["task"]["status"], "needs_user")
        self.assertIsNone(reopened["steps"][1]["voided_at"])
        self.assertIsNone(reopened["steps"][1]["void_reason"])
        self.assertEqual(reopened["steps"][2]["void_reason"], "Existing void")

    def test_close_voids_a_withdrawn_step_and_preserves_the_attempt_record(self):
        task, (step,) = self.make_card()
        attempt, = self.seed.submit_intent(task, step, TARGET)["attempt_ids"]
        self.seed.withdraw_attempt(attempt)
        self.close(task)
        (closed_step,) = self.detail(task)["steps"]
        self.assertEqual(closed_step["void_reason"], "Completed outside the board")
        self.assertEqual([a["attempt_id"] for a in closed_step["intent"]["attempts"]], [attempt])
        self.result("POST", f"/api/tasks/{task}/reopen", {})
        self.assertIsNone(self.detail(task)["steps"][0]["voided_at"])
        self.assertEqual(self.seed.get_attempt(attempt)["state"], "cancelled")

    def test_cli_close_show_and_reopen_an_empty_card(self):
        task, _ = self.make_card(steps=0)
        (self.home / board_signin.FILE_NAME).write_text(json.dumps({board_signin.KEY: self.token}))

        def card(action, *args):
            cmd = [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "card",
                   action, "--url", self.service.origin, "--task", task, *args]
            result = subprocess.run(cmd, capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)["result"]

        self.assertEqual(card("show")["task"]["status"], "ready")
        card("close", "--note", "Moved to another board")
        self.assertEqual(card("show")["task"]["closure"]["note"], "Moved to another board")
        self.assertEqual(card("show")["task"]["status"], "done")
        card("reopen")
        self.assertEqual(card("show")["task"]["status"], "ready")
