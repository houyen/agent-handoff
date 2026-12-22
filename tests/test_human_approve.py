import json
import subprocess
import sys
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff import board_signin
from agent_handoff.dispatch import Dispatcher
from support import SRC
from test_board_actions import ServiceCase, TARGET
from test_machine_checks import machine


class HumanApproveTest(ServiceCase):
    """A person can record that a `human` acceptance criterion holds; the approval is kept and shown."""

    def attempt(self, outcome="succeeded", acceptance=None):
        task, _ = self.make_card(steps=0)
        step = self.seed.add_step(task, "Build", "implementer", acceptance or [
            {"text": "Verdict attached", "check": "human"}, machine("unit tests"),
            {"text": "Check it", "check": "machine"},
        ])["step_id"]
        intent = self.seed.submit_intent(task, step, TARGET)
        Dispatcher(self.seed, {"fake": self.fake}).run_once()
        attempt = intent["attempt_ids"][0]
        self.seed.complete_attempt(attempt, outcome, {"via": "test"})
        return task, attempt

    def post(self, attempt, index, action, event, **body):
        return self.result("POST", f"/api/attempts/{attempt}/checks/{index}/{action}", {"event_id": event, **body})

    def test_approving_a_human_criterion_records_who_when_and_why_once(self):
        task, attempt = self.attempt()
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "human")
        approved = self.post(attempt, 0, "approve", "approve-1", note="  Read the verdict.  ")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["text"], "Verdict attached")
        self.assertEqual(approved["approved"]["by"], "user")
        self.assertEqual(approved["approved"]["note"], "Read the verdict.")
        self.assertTrue(approved["approved"]["at"])
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0], approved)
        # The same request replayed, and a fresh second approval, both return the first entry unchanged.
        self.assertEqual(self.post(attempt, 0, "approve", "approve-1", note="Read the verdict."), approved)
        self.assertEqual(self.post(attempt, 0, "approve", "approve-2", note="other"), approved)
        comments = self.result("GET", f"/api/tasks/{task}")["comments"]
        self.assertEqual([(c["author"], c["body"]) for c in comments],
                         [("user", 'Approved "Verdict attached"\n\nRead the verdict.')])

    def test_approve_without_a_note_adds_a_plain_comment(self):
        task, attempt = self.attempt()
        approved = self.seed.update_machine_check(attempt, 0, "approve", event_id="plain")
        self.assertEqual((approved["status"], approved["approved"]["note"]), ("approved", ""))
        comments = self.result("GET", f"/api/tasks/{task}")["comments"]
        self.assertEqual([c["body"] for c in comments], ['Approved "Verdict attached"'])

    def test_approve_refuses_machine_criteria_unfinished_attempts_and_bad_indexes(self):
        task, attempt = self.attempt()
        _, failed = self.attempt(outcome="failed")
        token = self.seed.write_capability(task, attempt, "agent")
        path = f"/api/attempts/{attempt}/checks/0/approve"
        self.assertEqual(self.error_code("POST", path, {"event_id": "agent"}, token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", path, {}, status=400), "invalid_input")
        for index in (1, 2):
            other = f"/api/attempts/{attempt}/checks/{index}/approve"
            self.assertEqual(self.error_code("POST", other, {"event_id": f"machine-{index}"}, status=400),
                             "invalid_input")
        other = f"/api/attempts/{failed}/checks/0/approve"
        self.assertEqual(self.error_code("POST", other, {"event_id": "failed"}, status=400), "invalid_input")
        other = f"/api/attempts/{attempt}/checks/9/approve"
        self.assertEqual(self.error_code("POST", other, {"event_id": "bad-index"}, status=404), "not_found")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["comments"], [])
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "human")

    def test_rerun_and_accept_still_refuse_human_criteria_even_once_approved(self):
        _, attempt = self.attempt()
        self.post(attempt, 0, "approve", "approve")
        for action in ("rerun", "accept"):
            path = f"/api/attempts/{attempt}/checks/0/{action}"
            self.assertEqual(self.error_code("POST", path, {"event_id": action}, status=400), "invalid_input")
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][0]["status"], "approved")

    def test_an_approved_human_criterion_never_makes_the_card_need_the_user(self):
        task, attempt = self.attempt(acceptance=[{"text": "Verdict attached", "check": "human"}])
        before = self.result("GET", f"/api/tasks/{task}")["task"]
        self.assertEqual(before["reasons"], [])
        self.post(attempt, 0, "approve", "approve")
        after = self.result("GET", f"/api/tasks/{task}")["task"]
        self.assertEqual(after["reasons"], [])
        self.assertEqual(after["status"], "done")
        (card,) = self.result("GET", "/api/board")["columns"]["done"]
        self.assertEqual((card["task_id"], card["steps_done"]), (task, 1))

    def test_cli_approve_goes_through_the_http_route(self):
        _, attempt = self.attempt()
        (self.home / board_signin.FILE_NAME).write_text(
            json.dumps({board_signin.KEY: self.token}), encoding="utf-8",
        )

        def run_cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "check",
                 "approve", "--url", self.service.origin, "--attempt", attempt, *args],
                capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
            )

        done = run_cli("--index", "0", "--note", "Looks right")
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)["result"]
        self.assertEqual((result["status"], result["approved"]["note"]), ("approved", "Looks right"))
        refused = run_cli("--index", "1")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.seed.get_attempt(attempt)["checks"][1]["status"], "pending")

    def test_the_card_shows_a_label_for_approved_criteria(self):
        script = (Path(SRC) / "agent_handoff" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("approved: '✓ Approved by a person'", script)
