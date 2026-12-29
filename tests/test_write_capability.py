import base64
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from test_board_actions import ServiceCase

from agent_handoff import service as service_module
from agent_handoff.backup import create_backup
from agent_handoff.board import ARTIFACT_KINDS
from agent_handoff.prompts import ContextPrompt

SRC = Path(__file__).resolve().parents[1] / "src"
ENV = dict(os.environ, PYTHONPATH=str(SRC))
CSV = b"a,b\n1,2\n"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class WriteCase(ServiceCase):
    """Cards with one running attempt each, as a dispatched agent would see them."""

    def setUp(self):
        super().setUp()
        self.task, (self.step,) = self.make_card()
        self.attempt = self.running_attempt(self.task, self.step)
        self.other_task, (self.other_step,) = self.make_card(title="BOOK-18 other card")
        self.other_attempt = self.running_attempt(self.other_task, self.other_step)
        self.write = self.seed.write_capability(self.task, self.attempt, "implementer")

    def running_attempt(self, task, step):
        self.seed.submit_intent(task_id=task, step_id=step, target={"adapter": "fake", "session_ref": "agent-1"})
        self.result("POST", "/api/dispatch/run", {})
        return self.result("GET", f"/api/tasks/{task}")["steps"][0]["intent"]["attempts"][-1]["attempt_id"]

    def add(self, attempt=None, token=None, status=None, **body):
        body = {"name": "out.csv", "kind": "data_file", "content_b64": b64(CSV), **body}
        path = f"/api/attempts/{attempt or self.attempt}/artifacts"
        if status is None:
            return self.result("POST", path, body, token=token or self.write)
        return self.error_code("POST", path, body, token=token or self.write, status=status)

    def complete(self, attempt=None, token=None, status=None, **body):
        body = {"outcome": "succeeded", "note": "done", **body}
        path = f"/api/attempts/{attempt or self.attempt}/complete"
        if status is None:
            return self.result("POST", path, body, token=token or self.write)
        return self.error_code("POST", path, body, token=token or self.write, status=status)


class WriteCapabilityTest(WriteCase):
    def test_the_token_is_the_same_each_time_for_one_attempt_and_differs_between_attempts(self):
        # A replayed send rebuilds the prompt, and the prompt carries the token: it must not change.
        self.assertEqual(self.seed.write_capability(self.task, self.attempt, "implementer"), self.write)
        self.assertNotEqual(self.seed.write_capability(self.other_task, self.other_attempt, "implementer"), self.write)

    def test_an_agent_adds_an_artifact_to_its_own_card_over_http(self):
        made = self.add()
        names = [a["name"] for a in self.seed.get_task(self.task)["artifacts"]]
        self.assertIn("out.csv", names)
        status, _, data = self.request("GET", f"/api/artifacts/{made['artifact_id']}/versions/1/content", token=self.write)
        self.assertEqual((status, data), (200, CSV))

    def test_the_name_is_reduced_to_a_plain_file_name(self):
        self.add(name="../../etc/passwd")
        names = [a["name"] for a in self.seed.get_task(self.task)["artifacts"]]
        self.assertIn("passwd", names)
        self.assertFalse([n for n in names if "/" in n or ".." in n])

    def test_bad_kind_bad_content_and_oversized_content_are_refused(self):
        self.assertEqual(self.add(status=400, kind="movie"), "invalid_input")
        self.assertEqual(self.add(status=400, content_b64="not base64!!"), "invalid_input")
        self.assertEqual(self.add(status=400, content_b64=""), "invalid_input")
        original = service_module.REMOTE_ARTIFACT_MAX_BYTES
        service_module.REMOTE_ARTIFACT_MAX_BYTES = 4
        self.addCleanup(setattr, service_module, "REMOTE_ARTIFACT_MAX_BYTES", original)
        self.assertEqual(self.add(status=400), "invalid_input")

    def test_a_file_over_one_mebibyte_is_accepted_like_the_artifact_limit_promises(self):
        made = self.add(name="shot.png", content_b64=b64(b"x" * (3 * 1024 * 1024)))
        status, _, data = self.request("GET", f"/api/artifacts/{made['artifact_id']}/versions/1/content", token=self.write)
        self.assertEqual((status, len(data)), (200, 3 * 1024 * 1024))

    def test_a_refused_large_file_tells_the_agent_why_instead_of_dropping_the_connection(self):
        with patch.object(service_module, "REMOTE_ARTIFACT_MAX_BYTES", 1024):
            for _ in range(5):
                self.assertEqual(self.add(status=413, content_b64=b64(b"x" * (8 * 1024 * 1024))), "too_large")

    def test_other_routes_keep_the_small_body_limit_and_the_refusal_names_it(self):
        status, _, data = self.request("POST", f"/api/tasks/{self.task}/comments",
                                       {"body": "x" * (1024 * 1024 + 1)}, token=self.write)
        error = json.loads(data)["error"]
        self.assertEqual((status, error["code"]), (413, "too_large"))
        self.assertIn(str(1024 * 1024), error["message"])

    def test_the_agent_completes_its_attempt_once(self):
        done = self.complete()
        self.assertEqual(done["state"], "succeeded")
        events = self.seed.get_attempt(self.attempt)["events"]
        self.assertEqual(events[-1]["evidence"]["via"], "http")
        self.assertEqual(events[-1]["evidence"]["note"], "done")
        self.assertEqual(self.complete(status=400), "invalid_transition")

    def test_a_failed_outcome_is_recorded_as_failed(self):
        self.assertEqual(self.complete(outcome="failed", note="could not")["state"], "failed")
        self.assertEqual(self.complete(attempt=self.other_attempt, token=self.seed.write_capability(
            self.other_task, self.other_attempt, "implementer"), outcome="maybe", status=400), "invalid_input")

    def test_the_token_covers_one_attempt_and_one_card_only(self):
        self.assertEqual(self.add(attempt=self.other_attempt, status=403), "forbidden")
        self.assertEqual(self.complete(attempt=self.other_attempt, status=403), "forbidden")
        self.assertEqual(self.error_code("GET", f"/api/tasks/{self.other_task}", token=self.write, status=403), "forbidden")

    def test_read_and_comment_tokens_cannot_write(self):
        for scope in ("read", "comment"):
            token = self.seed.issue_capability(self.task, scope, attempt_id=self.attempt, label="x")
            self.assertEqual(self.add(token=token, status=403), "forbidden")
            self.assertEqual(self.complete(token=token, status=403), "forbidden")

    def test_a_write_token_can_also_read_and_comment_on_its_card(self):
        self.result("GET", f"/api/tasks/{self.task}", token=self.write)
        self.result("POST", f"/api/tasks/{self.task}/comments", {"body": "working on it"}, token=self.write)

    def test_an_expired_token_is_refused(self):
        stale = self.seed.write_capability(self.task, self.attempt, "implementer", ttl_seconds=-5)
        self.assertEqual(self.add(token=stale, status=401), "unauthorized")

    def test_the_secret_that_makes_tokens_never_leaves_in_a_backup(self):
        self.seed.set_dispatch_enabled(False)
        out = self.tmp / "bk"
        create_backup(self.seed, out)
        conn = sqlite3.connect(out / "board.sqlite3")
        keys = [r[0] for r in conn.execute("SELECT key FROM settings")]
        self.assertFalse([k for k in keys if "secret" in k or k == "capsecret"])

    def test_issue_capability_redraws_when_token_starts_with_dash(self):
        with patch("agent_handoff.board.secrets.token_urlsafe", side_effect=["-dash-first", "safe-second"]) as mock_draw:
            token = self.seed.issue_capability(self.task, "read", label="x")
        self.assertEqual(token, "safe-second")
        self.assertEqual(mock_draw.call_count, 2)

    def test_write_capability_rehashes_when_token_starts_with_dash(self):
        with patch("agent_handoff.board.base64.urlsafe_b64encode", side_effect=[b"-dash-first=", b"safe-second="]) as mock_b64:
            token = self.seed.write_capability(self.task, self.attempt, "implementer")
        self.assertEqual(token, "safe-second")
        self.assertEqual(mock_b64.call_count, 2)


class RemoteClientTest(WriteCase):
    """The commands an agent runs: plain HTTP to the board, no access to its data folder."""

    def run_remote(self, *args, env=None):
        done = subprocess.run([sys.executable, "-m", "agent_handoff", "remote", *args], capture_output=True, text=True,
                              env={**ENV, **(env or {})})
        return done

    def base_args(self):
        return ["--url", f"http://127.0.0.1:{self.service.port}", "--token", self.write]

    def test_add_rejects_an_unknown_kind_before_any_request_and_lists_the_valid_ones(self):
        # Agents used to guess "--kind json" for a JSON file and only learned the valid kinds from the server.
        done = self.run_remote("artifact", "add", "--url", "http://127.0.0.1:1", "--token", "unused",
                               "--attempt", self.attempt, "--file", "out.json", "--kind", "json")
        self.assertEqual(done.returncode, 2)
        for kind in ARTIFACT_KINDS:
            self.assertIn(kind, done.stdout + done.stderr)

    def test_add_get_and_complete_work_end_to_end(self):
        source = self.tmp / "result.csv"
        source.write_bytes(CSV)
        added = self.run_remote("artifact", "add", *self.base_args(), "--attempt", self.attempt, "--file", str(source),
                                "--kind", "data_file")
        self.assertEqual(added.returncode, 0, added.stderr)
        artifact = json.loads(added.stdout)["result"]["artifact_id"]
        target = self.tmp / "inputs"
        target.mkdir()
        got = self.run_remote("artifact", "get", *self.base_args(), "--artifact", artifact, "--version", "1",
                              "--name", "result.csv", "--to", str(target))
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual((target / "result.csv").read_bytes(), CSV)
        done = self.run_remote("attempt", "complete", *self.base_args(), "--attempt", self.attempt,
                               "--outcome", "succeeded", "--note", "ok")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["result"]["state"], "succeeded")

    def test_the_url_and_token_can_come_from_the_environment(self):
        done = self.run_remote("attempt", "complete", "--attempt", self.attempt, "--outcome", "succeeded",
                               env={"AGENT_HANDOFF_URL": f"http://127.0.0.1:{self.service.port}",
                                    "AGENT_HANDOFF_TOKEN": self.write})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_refusal_is_reported_with_its_code_and_a_failing_exit(self):
        done = self.run_remote("attempt", "complete", "--url", f"http://127.0.0.1:{self.service.port}",
                               "--token", "wrong", "--attempt", self.attempt, "--outcome", "succeeded")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stderr)["error"]["code"], "unauthorized")

    def test_a_service_that_is_not_there_is_a_clear_error(self):
        done = self.run_remote("attempt", "complete", "--url", "http://127.0.0.1:9", "--token", "t",
                               "--attempt", "AT-1", "--outcome", "succeeded")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stderr)["error"]["code"], "service_unreachable")

    def test_a_file_name_from_the_board_cannot_escape_the_target_folder(self):
        target = self.tmp / "inputs"
        target.mkdir()
        made = self.add()
        got = self.run_remote("artifact", "get", *self.base_args(), "--artifact", made["artifact_id"], "--version", "1",
                              "--name", "../../evil.txt", "--to", str(target))
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertTrue((target / "evil.txt").exists())
        self.assertFalse((self.tmp / "evil.txt").exists())


class RemotePromptTest(base.DispatchBase):
    def view(self):
        key = self.submit()["intent_key"]
        self.dispatcher.run_once()
        return self.board.get_intent(key)["attempts"][-1]

    def test_with_a_service_the_prompt_reports_over_http_and_never_shows_the_data_folder(self):
        add = self.add_csv()
        prompt = ContextPrompt(self.board, remote_url="http://127.0.0.1:8765")
        view = self.view()
        text = prompt(self.board.get_attempt(view["attempt_id"]))
        self.assertIn("remote attempt complete", text)
        self.assertIn("remote artifact add", text)
        self.assertIn("AGENT_HANDOFF_TOKEN=", text)
        self.assertIn("AGENT_HANDOFF_URL=http://127.0.0.1:8765", text)
        self.assertNotIn("AGENT_HANDOFF_HOME", text)
        self.assertNotIn(str(self.board.store.home), text)
        self.assertEqual(text, prompt(self.board.get_attempt(view["attempt_id"])))  # a replay sends the same text

    def test_inputs_are_fetched_over_http_too(self):
        added = self.add_csv()
        self.board.record_decision(self.task, "go", created_by="user")
        key = self.submit(inputs=[{"artifact_id": added["artifact_id"], "version": 1}])["intent_key"]
        self.dispatcher.run_once()
        view = self.board.get_intent(key)["attempts"][-1]
        text = ContextPrompt(self.board, remote_url="http://127.0.0.1:8765")(self.board.get_attempt(view["attempt_id"]))
        self.assertIn("remote artifact get", text)
        self.assertIn("--name table.csv", text)

    def test_without_a_service_the_prompt_is_the_command_line_one_as_before(self):
        text = ContextPrompt(self.board)(self.board.get_attempt(self.view()["attempt_id"]))
        self.assertIn("AGENT_HANDOFF_HOME", text)
        self.assertNotIn("remote ", text)
