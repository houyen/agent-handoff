import json
import subprocess
import sys
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import attempt_worktrees, board_signin
from agent_handoff.dispatch import Dispatcher
from support import SRC
from test_board_actions import ServiceCase, TARGET
from test_machine_checks import machine


class CheckActionsTest(ServiceCase):
    failure = {"exit": 2, "tail": "Test failed", "seconds": 0.2, "timed_out": False}
    success = {"exit": 0, "tail": "Passed", "seconds": 0.1, "timed_out": False}

    def attempt(self, outcome="succeeded"):
        task, _ = self.make_card(steps=0)
        step = self.seed.add_step(task, "Build", "implementer", [
            machine("unit tests"), {"text": "Review it", "check": "human"},
            {"text": "Check it", "check": "machine"},
        ])["step_id"]
        intent = self.seed.submit_intent(task, step, TARGET)
        dispatch = Dispatcher(self.seed, {"fake": self.fake})
        dispatch.run_once()
        attempt = intent["attempt_ids"][0]
        self.seed.complete_attempt(attempt, outcome, {"via": "test"})
        return task, attempt, dispatch

    def post(self, attempt, action, event, **body):
        return self.result("POST", f"/api/attempts/{attempt}/checks/0/{action}", {"event_id": event, **body})

    def test_rerun_schedules_the_runner_again_and_replays_without_clearing_the_new_result(self):
        task, attempt, dispatch = self.attempt()
        with patch("agent_handoff.dispatch.run_check", side_effect=[self.failure, self.success, self.success]) as runner:
            dispatch.run_checks()
            pending = self.post(attempt, "rerun", "rerun")
            self.assertEqual((pending["status"], pending["runs_in"]), ("pending", "checkout"))
            self.assertNotIn("exit", pending)
            self.assertNotIn(str(self.repo_a), json.dumps(pending))
            self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "pending")
            (job,) = dispatch.run_checks()
            self.assertEqual(job["attempt_id"], attempt)
            self.assertEqual(self.post(attempt, "rerun", "rerun"), pending)
            self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "passed")
            self.assertEqual(dispatch.run_checks(), [])
            self.assertEqual(runner.call_count, 2)
            self.assertEqual(runner.call_args.args[1], str(self.repo_a))
            comments = self.result("GET", f"/api/tasks/{task}")["comments"]
            self.assertEqual([(c["author"], c["body"]) for c in comments],
                             [("system", 'Running "unit tests" again (in the checkout).')])
            self.assertEqual(self.post(attempt, "rerun", "rerun-passed")["status"], "pending")
            dispatch.run_checks()
            self.assertEqual(runner.call_count, 3)

    def test_accept_preserves_failure_and_finishes_step_then_rerun_clears_acceptance(self):
        task, attempt, dispatch = self.attempt()
        copy = self.tmp / "working-copy"
        copy.mkdir()
        with self.seed.store.transaction() as conn:
            attempt_worktrees.register(conn, attempt, "copy", str(copy), None, str(self.repo_a), "base")
        with patch("agent_handoff.dispatch.run_check", return_value=self.failure) as runner:
            dispatch.run_checks()
            runner.assert_called_once()
            self.assertEqual(runner.call_args.args[1], str(copy))
        path = f"/api/tasks/{task}"
        self.assertEqual(self.result("GET", path)["task"]["reasons"], ["step 1: check failed: unit tests"])
        accepted = self.post(attempt, "accept", "accept", note="  Reviewed locally.  ")
        self.assertEqual((accepted["status"], accepted["exit"], accepted["tail"]), ("accepted", 2, "Test failed"))
        self.assertEqual(accepted["accepted"]["by"], "user")
        self.assertEqual(accepted["accepted"]["note"], "Reviewed locally.")
        self.assertTrue(accepted["accepted"]["at"])
        self.assertEqual(self.post(attempt, "accept", "accept"), accepted)
        view = self.result("GET", path)
        self.assertEqual(view["task"]["reasons"], [])
        self.assertEqual(view["task"]["status"], "done")
        (card,) = self.result("GET", "/api/board")["columns"]["done"]
        self.assertEqual(card["steps_done"], 1)
        self.assertEqual([(c["author"], c["body"]) for c in view["comments"]],
                         [("user", 'Accepted the failed check "unit tests"\n\nReviewed locally.')])
        pending = self.post(attempt, "rerun", "retry-accepted")
        self.assertEqual((pending["status"], pending["runs_in"]), ("pending", "working copy"))
        self.assertNotIn("accepted", pending)
        self.assertNotIn(str(copy), json.dumps(pending))
        self.assertEqual(self.post(attempt, "accept", "accept"), accepted)
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "pending")
        copy.rmdir()
        with patch("agent_handoff.dispatch.run_check", return_value=self.success) as runner:
            dispatch.run_checks()
            self.assertEqual(runner.call_args.args[1], str(self.repo_a))
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "passed")

    def test_refuses_ineligible_checks_and_agent_tokens(self):
        task, attempt, dispatch = self.attempt()
        _, failed_attempt, _ = self.attempt(outcome="failed")
        token = self.seed.write_capability(task, attempt, "agent")
        for action in ("rerun", "accept"):
            body = {"event_id": action}
            path = f"/api/attempts/{attempt}/checks/0/{action}"
            self.assertEqual(self.error_code("POST", path, body, token=token, status=403), "forbidden")
            self.assertEqual(self.error_code("POST", path, {}, status=400), "invalid_input")
            self.assertEqual(self.error_code("POST", path, body, status=400), "invalid_input")
            for index in (1, 2):
                other = f"/api/attempts/{attempt}/checks/{index}/{action}"
                self.assertEqual(self.error_code("POST", other, body, status=400), "invalid_input")
            other = f"/api/attempts/{failed_attempt}/checks/0/{action}"
            self.assertEqual(self.error_code("POST", other, body, status=400), "invalid_input")
        with patch("agent_handoff.dispatch.run_check", return_value=self.success):
            dispatch.run_checks()
        path = f"/api/attempts/{attempt}/checks/0/accept"
        self.assertEqual(self.error_code("POST", path, {"event_id": "passing"}, status=400), "invalid_input")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["comments"], [])

    def test_cli_accept_and_rerun_can_be_used_again_after_another_failure(self):
        _, attempt, dispatch = self.attempt()
        (self.home / board_signin.FILE_NAME).write_text(
            json.dumps({board_signin.KEY: self.token}), encoding="utf-8",
        )

        def run_cli(action, *args):
            done = subprocess.run(
                [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "check",
                 action, "--url", self.service.origin, "--attempt", attempt, "--index", "0", *args],
                capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)["result"]

        with patch("agent_handoff.dispatch.run_check", return_value=self.failure):
            for _ in range(2):
                dispatch.run_checks()
                self.assertEqual(run_cli("accept", "--note", "Reviewed")["accepted"]["note"], "Reviewed")
                self.assertEqual(run_cli("rerun")["status"], "pending")
                self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "pending")
