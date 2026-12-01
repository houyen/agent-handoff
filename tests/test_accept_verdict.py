"""Exercise verdict acceptance through the board API and CLI."""

import json
import subprocess
import sys

from support import SRC
from test_board_actions import ServiceCase
from agent_handoff import board_signin


class AcceptVerdictEndpointTest(ServiceCase):
    def add_verdict(self, task, name="review.md", verdict="inconclusive"):
        path = self.tmp / name
        path.write_text(f"| Visuals | {verdict} | Human review |\n| Tests | pass | Green |\n", encoding="utf-8")
        return self.seed.add_artifact(task, path, "verdict", name=name, created_by="verifier")

    def accept_path(self, artifact):
        return f"/api/artifacts/{artifact['artifact_id']}/versions/{artifact['version']}/accept"

    def test_acceptance_records_note_once_and_applies_only_to_the_version(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_verdict(task)
        detail_path = f"/api/tasks/{task}"
        before = self.result("GET", detail_path)
        self.assertEqual(before["task"]["status"], "needs_user")
        path = self.accept_path(artifact)
        first = self.result("POST", path, {"event_id": "accept-1", "note": "Reviewed light and dark."})
        self.assertEqual(self.result("POST", path, {"event_id": "accept-1"}), first)
        self.assertEqual(self.result("POST", path, {"event_id": "accept-again"}), first)
        detail = self.result("GET", detail_path)
        self.assertEqual(detail["task"]["reasons"], [])
        self.assertEqual(detail["artifacts"][0]["accepted"], first["accepted"])
        self.assertEqual(first["accepted"]["by"], "user")
        self.assertTrue(first["accepted"]["at"])
        self.assertEqual(first["accepted"]["note"], "Reviewed light and dark.")
        self.assertEqual(detail["artifacts"][0]["verdict_reason_count"], 0)
        self.assertEqual(
            [comment["body"] for comment in detail["comments"]],
            ["Accepted review.md v1 (1 of 2 criteria not pass)\n\nReviewed light and dark."],
        )
        updated = self.add_verdict(task, verdict="fail")
        self.assertEqual(updated["artifact_id"], artifact["artifact_id"])
        latest = self.result("GET", detail_path)
        self.assertIsNone(latest["artifacts"][0]["accepted"])
        self.assertEqual(latest["artifacts"][0]["verdict_reason_count"], 1)
        self.assertEqual(latest["task"]["status"], "needs_user")

    def test_accepting_one_verdict_leaves_the_other_reason(self):
        task, _ = self.make_card(self.repo_a)
        first = self.add_verdict(task)
        second = self.add_verdict(task, "follow-up.md", verdict="fail")
        self.result("POST", self.accept_path(first), {"event_id": "accept-first"})
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["task"]["reasons"], ["verdict follow-up.md: 1 of 2 criteria are not pass"])
        artifacts = {artifact["artifact_id"]: artifact for artifact in detail["artifacts"]}
        self.assertIsNone(artifacts[second["artifact_id"]]["accepted"])
        self.assertEqual(artifacts[second["artifact_id"]]["verdict_reason_count"], 1)

    def test_bad_requests_are_refused(self):
        task, (step,) = self.make_card(self.repo_a)
        artifact = self.add_verdict(task)
        csv = self.add_csv(task)
        submitted = self.seed.submit_intent(task, step, {"adapter": "fake", "session_ref": "agent-1"})
        token = self.seed.write_capability(task, submitted["attempt_ids"][0], "agent")
        path = self.accept_path(artifact)
        body = {"event_id": "accept"}
        self.assertEqual(self.error_code("POST", path, body, token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", self.accept_path(csv), body, status=400), "invalid_input")
        self.assertEqual(self.error_code("POST", path, {}, status=400), "invalid_input")
        self.assertEqual(self.error_code("POST", path, {**body, "note": 9}, status=400), "invalid_input")
        self.assertEqual(self.error_code("POST", path.replace("/1/", "/9/"), body, status=404), "not_found")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["comments"], [])


    def test_cli_accepts_the_requested_version_with_note(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_verdict(task)
        (self.home / board_signin.FILE_NAME).write_text(
            json.dumps({board_signin.KEY: self.token}), encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "artifact", "accept",
             "--url", self.service.origin, "--artifact", artifact["artifact_id"], "--version", "1", "--note", "Reviewed"],
            capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"]["accepted"]["note"], "Reviewed")
