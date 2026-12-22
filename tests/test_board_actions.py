import http.client
import json
import re
import subprocess
from functools import wraps
from unittest.mock import patch
from pathlib import Path

from support import SRC, TempDirTestCase, make_git_repo

from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.service import WEB_DIR, AgentHandoffService
from agent_handoff.transport import TargetKind
from agent_handoff.transport_fake import FakeTransport

TARGET = {"adapter": "fake", "session_ref": "agent-1"}
CSV_V1 = "item,count\nrice,10\nbeans,\n"
CSV_V2 = "item,count\nrice,10\nbeans,7\n"


class ServiceCase(TempDirTestCase):
    """A real HTTP service on an ephemeral loopback port, with a fake host behind its dispatcher."""

    auto_dispatch = False

    def setUp(self):
        super().setUp()
        self.logs: list[str] = []
        self.service = AgentHandoffService(
            self.home,
            dispatcher_factory=lambda board: Dispatcher(board, {"fake": self.fake}, worker_id="svc"),
            auto_dispatch=self.auto_dispatch,
            log=self.logs.append,
        )
        self.guard_host_calls()
        self.fake.add_target("agent-1", TargetKind.CODEX_AGENT)
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)  # a second connection for seeding; WAL allows it next to the service
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.repo_b = make_git_repo(self.tmp / "other", "book-b")
        self.token = self.service.user_token

    def guard_host_calls(self):
        violations = self.host_call_violations = []
        self.addCleanup(lambda: self.assertEqual(violations, []))

        def guard(original, label):
            @wraps(original)
            def checked(*args, **kwargs):
                for lock_name, lock in (("service.lock", self.service.lock), ("writer gate", self.service._write_lock)):
                    if lock._is_owned():
                        violations.append(f"{label} under {lock_name}")
                        raise AssertionError(violations[-1])
                return original(*args, **kwargs)

            return checked

        class GuardedFakeTransport(FakeTransport):
            def __getattribute__(self, name):
                method = super().__getattribute__(name)
                if not name.startswith("_") and callable(method):
                    return guard(method, f"FakeTransport.{name}")
                return method

        self.fake = GuardedFakeTransport()
        for owner, name in ((subprocess.Popen, "__init__"), (OrcaCli, "call")):
            self.enterContext(patch.object(owner, name, guard(getattr(owner, name), f"{owner.__name__}.{name}")))

    # ---- helpers ----------------------------------------------------------------------------

    def request(self, method, path, body=None, token="user", headers=None, raw_body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.service.port, timeout=10)
        sent = dict(headers or {})
        if token == "user":
            token = self.token
        if token:
            sent["X-Agent-Handoff-Token"] = token
        payload = raw_body
        if body is not None:
            payload = json.dumps(body)
            sent.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=payload, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, response, data

    def api(self, method, path, body=None, token="user", expect=200):
        status, _, data = self.request(method, path, body, token=token)
        self.assertEqual(status, expect, data[:300])
        return json.loads(data)

    def result(self, method, path, body=None, token="user"):
        return self.api(method, path, body, token)["result"]

    def error_code(self, method, path, body=None, token="user", status=None):
        status_seen, _, data = self.request(method, path, body, token=token)
        if status is not None:
            self.assertEqual(status_seen, status, data[:300])
        return json.loads(data)["error"]["code"]

    def make_card(self, repo=None, title="BOOK-17 normalize table", steps=1):
        task = self.seed.create_task(repo or self.repo_a, title)["task_id"]
        step_ids = [self.seed.add_step(task, f"step {n}", "implementer")["step_id"] for n in range(1, steps + 1)]
        return task, step_ids

    def add_csv(self, task, text=CSV_V1, name="table.csv", anchors=None):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return self.seed.add_artifact(task, path, "data_file", name=name, anchors=anchors)

    def counts(self):
        conn = self.seed.store.conn
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("tasks", "steps", "artifacts", "artifact_versions", "decisions", "dispatch_intents",
                          "attempts", "comments", "events")}


class HostCallGuardTest(ServiceCase):
    def test_guards_instance_hooks_and_new_transport_methods_under_both_locks(self):
        hooks = ("release", "stop", "observe", "settled", "completion", "pending_messages",
                 "reply_message", "close_idle_lanes")
        for name in hooks:
            setattr(self.fake, name, lambda: "called")
        with patch.object(FakeTransport, "future_host_method", lambda _: "called", create=True):
            for name in (*hooks, "future_host_method"):
                call = getattr(self.fake, name)
                self.assertEqual(call(), "called")
                for lock in (self.service.lock, self.service._write_lock):
                    with self.subTest(method=name, lock=lock), lock:
                        with self.assertRaisesRegex(AssertionError, name):
                            call()
                        self.host_call_violations.pop()


class BoardViewTest(ServiceCase):
    def test_one_board_shows_cards_from_every_repo_and_filters_by_repo_and_needs_me(self):
        task_a, (step_a,) = self.make_card(self.repo_a, "card in repo A")
        task_b, _ = self.make_card(self.repo_b, "card in repo B")
        self.seed.submit_intent(task_a, step_a, {"adapter": "fake", "session_ref": "shell-1"})
        self.fake.add_target("shell-1", TargetKind.SHELL)
        Dispatcher(self.seed, {"fake": self.fake}).run_once()  # fails: a shell never gets a prompt
        board = self.result("GET", "/api/board")
        titles = {c["title"] for column in board["columns"].values() for c in column}
        self.assertEqual(titles, {"card in repo A", "card in repo B"})
        self.assertEqual({r["display_name"] for r in board["repos"]}, {"book-a", "book-b"})
        needs = self.result("GET", "/api/board?needs=1")
        self.assertEqual([c["title"] for c in needs["columns"]["needs_user"]], ["card in repo A"])
        self.assertEqual(needs["counts"]["ready"], 0)
        repo_b = next(r["repo_id"] for r in board["repos"] if r["display_name"] == "book-b")
        only_b = self.result("GET", f"/api/board?repo={repo_b}")
        self.assertEqual([c["title"] for c in only_b["columns"]["ready"]], ["card in repo B"])
        found = self.result("GET", "/api/board?q=repo%20a")
        self.assertEqual(sum(found["counts"].values()), 1)

    def test_status_is_derived_from_attempts_and_reasons_say_why(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task, step, TARGET)
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["status"], "in_progress")  # queued
        Dispatcher(self.seed, {"fake": self.fake}).run_once()
        attempt = self.seed.get_intent(self.seed.store.conn.execute("SELECT intent_key FROM dispatch_intents").fetchone()[0])["attempts"][0]
        self.seed.complete_attempt(attempt["attempt_id"], "succeeded", {})
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["status"], "done")
        task2, (step2,) = self.make_card(title="lost receipt")
        self.fake.ambiguous_refs.add("agent-1")
        self.seed.submit_intent(task2, step2, TARGET)
        Dispatcher(self.seed, {"fake": self.fake}).run_once()
        card = self.result("GET", f"/api/tasks/{task2}")["task"]
        self.assertEqual(card["status"], "needs_user")
        self.assertIn("not sure it was sent", card["reasons"][0])

    def test_open_csv_is_offered_for_a_csv_and_view_cells_only_when_anchors_exist(self):
        task, _ = self.make_card()
        plain = self.add_csv(task)
        anchored = self.add_csv(task, name="anchored.csv", anchors=[{"page": "47", "cell": "C3"}])
        detail = self.result("GET", f"/api/tasks/{task}")
        actions = {a["name"]: a["actions"] for a in detail["artifacts"]}
        self.assertEqual(actions["table.csv"], ["open_csv", "download"])
        self.assertEqual(actions["anchored.csv"], ["open_csv", "download", "view_cells"])
        self.assertEqual(plain["version"], 1)
        self.assertEqual(anchored["version"], 1)

    def test_csv_preview_is_a_bounded_table_and_non_csv_has_no_preview(self):
        task, _ = self.make_card()
        big = "a,b\n" + "\n".join(f"{n},{n}" for n in range(300)) + "\n"
        added = self.add_csv(task, big)
        preview = self.result("GET", f"/api/artifacts/{added['artifact_id']}/versions/1/preview?rows=5")
        self.assertEqual((preview["columns"], len(preview["rows"]), preview["total_rows"], preview["truncated"]),
                         (["a", "b"], 5, 300, True))
        capped = self.result("GET", f"/api/artifacts/{added['artifact_id']}/versions/1/preview?rows=100000")
        self.assertEqual(len(capped["rows"]), 200)
        blob = self.tmp / "blob.bin"
        blob.write_bytes(b"\x89PNG\r\n\x1a\n")
        other = self.seed.add_artifact(task, blob, "data_file", name="blob.bin")
        self.assertEqual(self.error_code("GET", f"/api/artifacts/{other['artifact_id']}/versions/1/preview", status=415), "not_previewable")

    def test_downloads_are_attachments_that_browsers_cannot_sniff_or_run(self):
        task, _ = self.make_card()
        added = self.add_csv(task, "<script>alert(1)</script>,x\n")
        status, response, data = self.request("GET", f"/api/artifacts/{added['artifact_id']}/versions/1/content")
        self.assertEqual(status, 200)
        self.assertTrue(response.getheader("Content-Disposition").startswith("attachment"))
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.getheader("Content-Type"), "application/octet-stream")
        self.assertIn(b"<script>", data)

    def test_hostile_text_is_returned_as_data_not_markup(self):
        task, _ = self.make_card(title="<img src=x onerror=alert(1)>")
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["task"]["title"], "<img src=x onerror=alert(1)>")
        status, response, _ = self.request("GET", f"/api/tasks/{task}")
        self.assertEqual(response.getheader("Content-Type"), "application/json")


class ZeroDispatchTest(ServiceCase):
    def test_viewing_refreshing_and_commenting_start_no_agent_and_create_no_attempt(self):
        task, (step,) = self.make_card()
        self.add_csv(task)
        before = self.counts()
        for _ in range(3):  # "refresh" the board and reopen the card
            self.result("GET", "/api/board")
            self.result("GET", f"/api/tasks/{task}")
        self.result("POST", f"/api/tasks/{task}/comments", {"body": "Claude, please normalize the table now"})
        self.result("POST", f"/api/tasks/{task}/comments", {"body": "@codex run step 1", "event_id": "c2"})
        after = self.counts()
        self.assertEqual(after["comments"], before["comments"] + 2)
        for table in ("dispatch_intents", "attempts", "decisions"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(self.fake.delivered, {})

    def test_a_comment_that_names_an_agent_is_only_text_and_does_not_invalidate_a_draft(self):
        task, _ = self.make_card()
        revision = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]
        self.result("POST", f"/api/tasks/{task}/comments", {"body": "Codex should look at this"})
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["revision"], revision)
        saved = self.result("POST", f"/api/tasks/{task}/decisions", {"text": "keep empty", "expected_revision": revision})
        self.assertEqual(saved["revision"], 1)

    def test_save_only_records_a_decision_and_nothing_else(self):
        task, _ = self.make_card()
        before = self.counts()
        self.result("POST", f"/api/tasks/{task}/decisions", {"text": "keep the two cells empty"})
        after = self.counts()
        self.assertEqual(after["decisions"], before["decisions"] + 1)
        self.assertEqual((after["dispatch_intents"], after["attempts"]), (before["dispatch_intents"], before["attempts"]))
        self.assertEqual(self.fake.delivered, {})

    def test_marking_a_user_step_done_requires_user_and_event_id_is_idempotent_and_starts_no_agent(self):
        task, (impl_step,) = self.make_card()
        user_step = self.seed.add_step(task, "approve", "user")["step_id"]
        token = self.seed.issue_capability(task, "comment", label="agent-worker")

        # Capability tokens are forbidden; missing event_id or non-user step are rejected.
        self.assertEqual(
            self.error_code("POST", f"/api/tasks/{task}/steps/{user_step}/done", {"event_id": "u0"}, token=token, status=403),
            "forbidden",
        )
        self.assertEqual(
            self.error_code("POST", f"/api/tasks/{task}/steps/{user_step}/done", {}, status=400),
            "invalid_input",
        )
        self.assertEqual(
            self.error_code("POST", f"/api/tasks/{task}/steps/{impl_step}/done", {"event_id": "u-bad-role"}, status=400),
            "invalid_input",
        )
        self.assertEqual(
            self.error_code("POST", f"/api/tasks/{task}/steps/{task}.S99/done", {"event_id": "u-missing"}, status=404),
            "not_found",
        )
        self.assertEqual(
            self.error_code(
                "POST", f"/api/tasks/{task}/steps/{user_step}/done",
                {"event_id": "u-long", "note": "x" * 501}, status=400,
            ),
            "invalid_input",
        )

        before = self.counts()
        first = self.result(
            "POST", f"/api/tasks/{task}/steps/{user_step}/done", {"event_id": "u1", "note": "looks good"},
        )
        replay = self.result(
            "POST", f"/api/tasks/{task}/steps/{user_step}/done", {"event_id": "u1", "note": "looks good"},
        )
        self.assertEqual(first["done"], replay["done"])
        self.assertEqual(first["step_id"], user_step)
        self.assertEqual(first["done"]["note"], "looks good")
        self.assertIsNone(first["done"]["decision_revision"])

        after = self.counts()
        self.assertEqual((after["dispatch_intents"], after["attempts"]), (before["dispatch_intents"], before["attempts"]))
        self.assertEqual(self.fake.delivered, {})
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["steps"][1]["done"], first["done"])

    def test_decision_with_user_step_id_marks_step_done_atomically_and_rejects_agent_step(self):
        task, (impl_step,) = self.make_card()
        user_step = self.seed.add_step(task, "decide", "user")["step_id"]
        before = self.counts()

        self.assertEqual(
            self.error_code("POST", f"/api/tasks/{task}/decisions", {"text": "x", "step_id": impl_step}, status=400),
            "invalid_input",
        )
        self.assertEqual(self.counts()["decisions"], before["decisions"])

        saved = self.result(
            "POST", f"/api/tasks/{task}/decisions",
            {"text": "choose option A", "step_id": user_step, "event_id": "dec-u1"},
        )
        self.assertEqual(saved["revision"], 1)
        after = self.counts()
        self.assertEqual(after["decisions"], before["decisions"] + 1)
        self.assertEqual((after["dispatch_intents"], after["attempts"]), (before["dispatch_intents"], before["attempts"]))
        self.assertEqual(self.fake.delivered, {})
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["steps"][1]["done"]["decision_revision"], 1)

    def test_dispatch_rejects_user_step_without_starting_anything(self):
        task, _ = self.make_card()
        user_step = self.seed.add_step(task, "approve", "user")["step_id"]
        before = self.counts()
        code = self.error_code("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": user_step, "text": "approve", "target": TARGET, "event_id": "u-dispatch",
        }, status=400)
        self.assertEqual(code, "invalid_input")
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.fake.delivered, {})


class AttemptReplyRouteTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.replied_calls: list[dict] = []

        def pending_messages(_ref):
            # The host keeps the seeded question pending until the board answers it: the reply re-reads the host.
            if any(call["message_id"] == "msg_q1" for call in self.replied_calls):
                return []
            return [{"message_id": "msg_q1", "type": "question", "subject": "Clarify", "body": "Which file?",
                     "thread_id": "thr_1", "created_at": "2026-12-01T10:00:00Z"}]

        def reply_message(ref, message_id, body, *, message_type="question", subject="", thread_id=None):
            self.replied_calls.append({
                "ref": ref, "message_id": message_id, "body": body,
                "message_type": message_type, "subject": subject, "thread_id": thread_id,
            })
            return {"ok": True}

        self.fake.pending_messages = pending_messages
        self.fake.reply_message = reply_message
        orig_send = self.fake.send

        def send_with_ref(session_ref, text, request_id):
            receipt = orig_send(session_ref, text, request_id)
            from dataclasses import replace

            return replace(receipt, ref={"run_id": "run_1", "dispatch_id": "ctx_1"})

        self.fake.send = send_with_ref

    def _active_attempt_with_question(self):
        task, (step,) = self.make_card()
        sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "text": "go", "target": TARGET, "event_id": "start-1",
        })
        attempt_id = sent["attempt_ids"][0]
        self.result("POST", "/api/dispatch/run", {})
        self.seed.set_inbox_state(attempt_id, {
            "messages": [{
                "message_id": "msg_q1",
                "type": "question",
                "subject": "Clarify",
                "body": "Which file?",
                "thread_id": "thr_1",
                "created_at": "2026-12-01T10:00:00Z",
            }],
            "replied_ids": [],
        })
        return task, attempt_id

    def test_reply_requires_user_token_and_event_id_and_is_idempotent_on_double_click(self):
        task, attempt_id = self._active_attempt_with_question()
        cap_read = self.seed.issue_capability(task, "read", label="viewer")
        cap_write = self.seed.write_capability(task, attempt_id, "worker")

        for cap in (cap_read, cap_write):
            self.assertEqual(
                self.error_code(
                    "POST", f"/api/attempts/{attempt_id}/reply",
                    {"message_id": "msg_q1", "body": "answer", "event_id": "ev-cap"},
                    token=cap, status=403,
                ),
                "forbidden",
            )
        self.assertEqual(self.replied_calls, [])

        self.assertEqual(
            self.error_code(
                "POST", f"/api/attempts/{attempt_id}/reply",
                {"message_id": "msg_q1", "body": "answer"}, status=400,
            ),
            "invalid_input",
        )
        self.assertEqual(
            self.error_code(
                "POST", f"/api/attempts/{attempt_id}/reply",
                {"message_id": "msg_q1", "body": "   ", "event_id": "ev-empty"}, status=400,
            ),
            "invalid_input",
        )

        payload = {"message_id": "msg_q1", "body": "Use src/app.py", "event_id": "ev-reply-1"}
        first = self.result("POST", f"/api/attempts/{attempt_id}/reply", payload)
        again = self.result("POST", f"/api/attempts/{attempt_id}/reply", payload)
        self.assertEqual(first, again)
        self.assertTrue(first["replied"])
        self.assertEqual(len(self.replied_calls), 1)
        self.assertEqual(self.replied_calls[0]["body"], "Use src/app.py")

        # A distinct event_id for the already-replied message is rejected with 409.
        self.assertEqual(
            self.error_code(
                "POST", f"/api/attempts/{attempt_id}/reply",
                {"message_id": "msg_q1", "body": "Again", "event_id": "ev-reply-2"}, status=409,
            ),
            "already_replied",
        )
        self.assertEqual(len(self.replied_calls), 1)


class SaveAndSendTest(ServiceCase):
    def test_replaying_a_send_checks_the_latest_attempt_of_the_intent(self):
        task, (step,) = self.make_card()
        route = f"/api/tasks/{task}/dispatch"
        body = {"step_id": step, "text": "ship", "target": TARGET, "event_id": "send-1"}
        sent = self.result("POST", route, body)
        first, = sent["attempt_ids"]
        self.result("POST", "/api/dispatch/run", {})
        self.assertEqual(self.result("POST", route, body), sent)
        self.assertEqual(self.counts()["attempts"], 1)
        self.seed.complete_attempt(first, "failed", {"via": "test"})
        error = self.api("POST", route, body, expect=409)["error"]
        self.assertEqual(error["code"], "resend_required")
        self.assertIn(f"attempt {first} is failed", error["message"])
        self.assertIn(f"board resend --attempt {first}", error["message"])
        second = self.seed.resend(sent["intent_key"])["attempt_id"]
        self.assertEqual(self.result("POST", route, body)["attempt_ids"], [second])
        self.result("POST", "/api/dispatch/run", {})
        self.seed.complete_attempt(second, "succeeded", {"via": "test"})
        self.assertEqual(self.result("POST", route, body)["attempt_ids"], [second])
        self.assertEqual(self.counts()["attempts"], 2)

    def test_replaying_after_withdrawal_returns_a_conflict(self):
        task, (step,) = self.make_card()
        route = f"/api/tasks/{task}/dispatch"
        body = {"step_id": step, "text": "ship", "target": TARGET, "event_id": "send-1"}
        first, = self.result("POST", route, body)["attempt_ids"]
        self.seed.withdraw_attempt(first)
        error = self.api("POST", route, body, expect=409)["error"]
        self.assertEqual(error["code"], "resend_required")
        self.assertIn(f"attempt {first} is cancelled", error["message"])
        self.assertEqual(self.counts()["attempts"], 1)

    def test_save_and_send_makes_one_decision_one_intent_and_no_delivery_until_the_dispatcher_runs(self):
        task, (step,) = self.make_card()
        body = {"step_id": step, "text": "keep empty", "target": TARGET, "event_id": "click-1"}
        first = self.result("POST", f"/api/tasks/{task}/dispatch", body)
        again = self.result("POST", f"/api/tasks/{task}/dispatch", body)  # a double click
        self.assertEqual(first, again)
        counts = self.counts()
        self.assertEqual((counts["decisions"], counts["dispatch_intents"], counts["attempts"]), (1, 1, 1))
        self.assertEqual(self.fake.delivered, {})  # a durable intent, nothing sent yet
        handled = self.result("POST", "/api/dispatch/run", {})["handled"]
        self.assertEqual([h["state"] for h in handled], ["running"])
        self.assertEqual(self.fake.delivery_count("agent-1"), 1)

    def test_an_event_id_is_required_so_a_double_click_cannot_make_two(self):
        task, (step,) = self.make_card()
        code = self.error_code("POST", f"/api/tasks/{task}/dispatch", {"step_id": step, "text": "x", "target": TARGET}, status=400)
        self.assertEqual(code, "invalid_input")

    def test_a_new_event_id_is_a_new_decision(self):
        task, (step,) = self.make_card()
        one = self.result("POST", f"/api/tasks/{task}/dispatch", {"step_id": step, "text": "a", "target": TARGET, "event_id": "k1"})
        two = self.result("POST", f"/api/tasks/{task}/dispatch", {"step_id": step, "text": "b", "target": TARGET, "event_id": "k2"})
        self.assertNotEqual(one["intent_key"], two["intent_key"])

    def test_resend_needs_an_explicit_confirmation_when_the_send_is_unknown(self):
        task, (step,) = self.make_card()
        self.fake.ambiguous_refs.add("agent-1")
        sent = self.result("POST", f"/api/tasks/{task}/dispatch", {"step_id": step, "text": "x", "target": TARGET, "event_id": "k1"})
        self.result("POST", "/api/dispatch/run", {})
        self.fake.ambiguous_refs.clear()
        self.assertEqual(self.error_code("POST", f"/api/intents/{sent['intent_key']}/resend", {}, status=400), "attempt_active")
        resent = self.result("POST", f"/api/intents/{sent['intent_key']}/resend", {"confirm_unknown": True})
        self.assertTrue(resent["attempt_id"])

    def _add_file(self, task, name, kind, text, created_by="unknown"):
        path = self.tmp / f"{task}-{name}"
        path.write_text(text, encoding="utf-8")
        return self.seed.add_artifact(task, path, kind, name=name, created_by=created_by)

    def test_dispatch_with_explicit_inputs_pins_versions_and_empty_list_attaches_none(self):
        task, (step,) = self.make_card()
        plan_v1 = self._add_file(task, "plan.md", "plan", "plan v1\n")
        self._add_file(task, "plan.md", "plan", "plan v2\n")
        self._add_file(task, "table.csv", "data_file", CSV_V1)

        sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "text": "follow v1", "target": TARGET, "event_id": "k-explicit",
            "inputs": [{"artifact_id": plan_v1["artifact_id"], "version": 1}],
        })
        attempt = self.seed.get_attempt(sent["attempt_ids"][0])
        self.assertEqual(attempt["resolved_inputs"], [{"artifact_id": plan_v1["artifact_id"], "version": 1}])

        none_sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "text": "send nothing", "target": TARGET, "event_id": "k-empty",
            "inputs": [],
        })
        empty_attempt = self.seed.get_attempt(none_sent["attempt_ids"][0])
        self.assertEqual(empty_attempt["resolved_inputs"], [])

    def test_dispatch_with_invalid_inputs_returns_400_invalid_input(self):
        task, (step,) = self.make_card()
        other_task, _ = self.make_card(self.repo_b, title="other card")
        plan = self._add_file(task, "plan.md", "plan", "plan\n")
        other_plan = self._add_file(other_task, "other.md", "plan", "other\n")

        bad_cases = [
            "not-a-list",
            [123],
            [{"artifact_id": plan["artifact_id"]}],
            [{"artifact_id": plan["artifact_id"], "version": True}],
            [{"artifact_id": plan["artifact_id"], "version": "1"}],
            [{"artifact_id": ["nested"], "version": 1}],
            [{"artifact_id": "A-9999", "version": 1}],
            [{"artifact_id": other_plan["artifact_id"], "version": 1}],
            [{"unknown": "field"}],
        ]
        for index, bad in enumerate(bad_cases):
            with self.subTest(bad=bad):
                code = self.error_code("POST", f"/api/tasks/{task}/dispatch", {
                    "step_id": step, "text": "x", "target": TARGET, "event_id": f"k-bad-{index}",
                    "inputs": bad,
                }, status=400)
                self.assertEqual(code, "invalid_input")

    def test_dispatch_omitting_inputs_auto_attaches_default_card_artifacts_by_role(self):
        task = self.seed.create_task(self.repo_a, "auto inputs")["task_id"]
        impl_step = self.seed.add_step(task, "implement", "implementer")["step_id"]
        verify_step = self.seed.add_step(task, "verify", "verifier")["step_id"]

        self._add_file(task, "plan.md", "plan", "plan v1\n")
        plan_v2 = self._add_file(task, "plan.md", "plan", "plan v2\n")
        note = self._add_file(task, "notes.md", "research_note", "notes\n")
        data = self._add_file(task, "table.csv", "data_file", CSV_V1)
        diff = self._add_file(task, "changes.diff", "diff", "--- a\n+++ b\n")
        self._add_file(task, "verdict.md", "verdict", "pass\n")

        impl_sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": impl_step, "text": "do work", "target": TARGET, "event_id": "k-impl",
        })
        impl_attempt = self.seed.get_attempt(impl_sent["attempt_ids"][0])
        self.assertEqual(
            impl_attempt["resolved_inputs"],
            sorted([
                {"artifact_id": plan_v2["artifact_id"], "version": 2},
                {"artifact_id": note["artifact_id"], "version": 1},
                {"artifact_id": data["artifact_id"], "version": 1},
            ], key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"))),
        )

        verify_target = {"adapter": "fake", "session_ref": "verifier-1"}
        verify_sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": verify_step, "text": "check work", "target": verify_target, "event_id": "k-verify",
        })
        verify_attempt = self.seed.get_attempt(verify_sent["attempt_ids"][0])
        self.assertEqual(
            verify_attempt["resolved_inputs"],
            sorted([
                {"artifact_id": plan_v2["artifact_id"], "version": 2},
                {"artifact_id": note["artifact_id"], "version": 1},
                {"artifact_id": data["artifact_id"], "version": 1},
                {"artifact_id": diff["artifact_id"], "version": 1},
            ], key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"))),
        )


    def test_verifier_defaults_to_board_diffs_using_the_latest_version_author(self):
        task = self.seed.create_task(self.repo_a, "board diff defaults")["task_id"]
        step = self.seed.add_step(task, "verify", "verifier")["step_id"]
        plan = self._add_file(task, "plan.md", "plan", "plan\n")
        self._add_file(task, "AT-1.diff", "diff", "board v1\n", created_by="board")
        worker_diff = self._add_file(task, "AT-1.diff", "diff", "worker v2\n", created_by="implementer")
        self._add_file(task, "changes.diff", "diff", "worker v1\n", created_by="implementer")
        board_diff = self._add_file(task, "changes.diff", "diff", "board v2\n", created_by="board")
        second_board_diff = self._add_file(task, "AT-2.diff", "diff", "board v1\n", created_by="board")

        sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "text": "check work", "event_id": "board-diff-verify",
            "target": {"adapter": "fake", "session_ref": "verifier-1"},
        })
        attempt = self.seed.get_attempt(sent["attempt_ids"][0])
        self.assertCountEqual(attempt["resolved_inputs"], [
            {"artifact_id": plan["artifact_id"], "version": 1},
            {"artifact_id": board_diff["artifact_id"], "version": 2},
            {"artifact_id": second_board_diff["artifact_id"], "version": 1},
        ])

        detail = self.result("GET", f"/api/tasks/{task}")
        authors = {artifact["artifact_id"]: artifact["created_by"] for artifact in detail["artifacts"]}
        self.assertEqual(authors[worker_diff["artifact_id"]], "implementer")
        self.assertEqual(authors[board_diff["artifact_id"]], "board")


class AutoDispatchTest(ServiceCase):
    auto_dispatch = True

    def test_with_sending_on_save_and_send_delivers_exactly_once_and_reads_never_do(self):
        task, (step,) = self.make_card()
        self.result("GET", "/api/board")
        self.assertEqual(self.fake.delivered, {})
        body = {"step_id": step, "text": "keep empty", "target": TARGET, "event_id": "click-1"}
        self.result("POST", f"/api/tasks/{task}/dispatch", body)
        self.result("POST", f"/api/tasks/{task}/dispatch", body)
        deadline = __import__("time").time() + 5
        while self.fake.delivery_count("agent-1") == 0 and __import__("time").time() < deadline:
            __import__("time").sleep(0.05)
        __import__("time").sleep(0.3)
        self.assertEqual(self.fake.delivery_count("agent-1"), 1)


class StaleViewTest(ServiceCase):
    def test_two_clients_on_one_card_the_second_save_is_refused_and_nothing_is_lost(self):
        task, _ = self.make_card()
        loaded = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]  # both clients load revision N
        self.result("POST", f"/api/tasks/{task}/decisions", {"text": "client one: keep empty", "expected_revision": loaded})
        status, _, data = self.request("POST", f"/api/tasks/{task}/decisions",
                                       {"text": "client two: fill with zero", "expected_revision": loaded})
        self.assertEqual(status, 409)
        error = json.loads(data)["error"]
        self.assertEqual(error["code"], "revision_conflict")
        self.assertGreater(error["data"]["current_revision"], loaded)
        self.assertEqual(error["data"]["task"]["task_id"], task)
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual([d["text"] for d in detail["decisions"]], ["client one: keep empty"])
        retried = self.result("POST", f"/api/tasks/{task}/decisions",
                              {"text": "client two: fill with zero", "expected_revision": detail["task"]["revision"]})
        self.assertEqual(retried["revision"], 2)

    def test_a_csv_that_changes_while_the_user_types_blocks_the_save_and_lists_what_changed(self):
        task, (step,) = self.make_card()
        added = self.add_csv(task, CSV_V1)
        viewed = [{"artifact_id": added["artifact_id"], "version": 1}]
        revision = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]
        self.add_csv(task, CSV_V2)  # the agent replaces the file: version B
        before = self.counts()
        status, _, data = self.request("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "text": "keep the two cells empty", "target": TARGET, "event_id": "k1",
            "expected_revision": revision, "viewed_artifacts": viewed})
        self.assertEqual(status, 409)
        error = json.loads(data)["error"]
        self.assertEqual(error["code"], "input_changed")
        self.assertEqual(error["data"]["changed"], [{"artifact_id": added["artifact_id"], "viewed_version": 1, "current_version": 2}])
        after = self.counts()
        for table in ("decisions", "dispatch_intents", "attempts"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(self.fake.delivered, {})
        fresh = self.result("GET", f"/api/tasks/{task}")
        sent = self.result("POST", f"/api/tasks/{task}/dispatch", {
            "step_id": step, "text": "keep the two cells empty", "target": TARGET, "event_id": "k2",
            "expected_revision": fresh["task"]["revision"],
            "viewed_artifacts": [{"artifact_id": added["artifact_id"], "version": 2}]})
        self.assertEqual(sent["status"], "ready")


class AccessTest(ServiceCase):
    def test_a_read_only_session_can_read_its_card_but_cannot_write_anything(self):
        task, (step,) = self.make_card()
        token = self.seed.issue_capability(task, "read", label="claude-reviewer")
        self.assertEqual(self.result("GET", f"/api/tasks/{task}", token=token)["task"]["task_id"], task)
        before = self.counts()
        self.assertEqual(self.error_code("POST", f"/api/tasks/{task}/comments", {"body": "hi"}, token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", f"/api/tasks/{task}/decisions", {"text": "x"}, token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", f"/api/tasks/{task}/dispatch",
                                         {"step_id": step, "text": "x", "target": TARGET, "event_id": "e"}, token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", "/api/dispatch/run", {}, token=token, status=403), "forbidden")
        self.assertEqual(self.counts(), before)

    def test_a_comment_scoped_session_can_comment_as_an_agent_and_nothing_more(self):
        task, (step,) = self.make_card()
        token = self.seed.issue_capability(task, "comment", label="codex-worker")
        self.result("POST", f"/api/tasks/{task}/comments", {"body": "found two empty cells"}, token=token)
        comment = self.result("GET", f"/api/tasks/{task}")["comments"][0]
        self.assertEqual((comment["author"], comment["author_kind"]), ("codex-worker", "agent"))
        self.assertEqual(self.error_code("POST", f"/api/tasks/{task}/decisions", {"text": "x"}, token=token, status=403), "forbidden")
        self.assertEqual(self.counts()["decisions"], 0)

    def test_a_session_cannot_see_another_card_or_the_board_and_gets_no_bytes_from_its_artifacts(self):
        mine, _ = self.make_card(title="mine")
        other, _ = self.make_card(self.repo_b, title="other")
        secret = self.add_csv(other, "secret,data\nSSN,123-45-6789\n", name="secret.csv")
        token = self.seed.issue_capability(mine, "read")
        self.assertEqual(self.error_code("GET", f"/api/tasks/{other}", token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("GET", "/api/board", token=token, status=403), "forbidden")
        for suffix in ("content", "preview"):
            status, _, data = self.request("GET", f"/api/artifacts/{secret['artifact_id']}/versions/1/{suffix}", token=token)
            self.assertEqual(status, 403)
            self.assertNotIn(b"123-45-6789", data)
        self.assertEqual(self.error_code("POST", f"/api/tasks/{other}/comments", {"body": "x"}, token=token, status=403), "forbidden")

    def test_a_session_can_read_the_artifacts_of_its_own_card(self):
        task, _ = self.make_card()
        added = self.add_csv(task)
        token = self.seed.issue_capability(task, "read")
        preview = self.result("GET", f"/api/artifacts/{added['artifact_id']}/versions/1/preview", token=token)
        self.assertEqual(preview["columns"], ["item", "count"])

    def test_expired_and_unknown_tokens_are_refused(self):
        task, _ = self.make_card()
        expired = self.seed.issue_capability(task, "read", ttl_seconds=-5)
        self.assertEqual(self.error_code("GET", f"/api/tasks/{task}", token=expired, status=401), "unauthorized")
        self.assertEqual(self.error_code("GET", f"/api/tasks/{task}", token="not-a-token", status=401), "unauthorized")
        self.assertEqual(self.error_code("GET", f"/api/tasks/{task}", token=None, status=401), "unauthorized")

    def test_only_the_hash_of_a_capability_is_stored(self):
        task, _ = self.make_card()
        token = self.seed.issue_capability(task, "read")
        stored = [r[0] for r in self.seed.store.conn.execute("SELECT token_hash FROM capabilities")]
        self.assertNotIn(token, stored)
        self.assertEqual(len(stored[0]), 64)


class TransportSecurityTest(ServiceCase):
    def test_a_foreign_host_header_is_refused_which_stops_dns_rebinding(self):
        task, _ = self.make_card()
        status, _, _ = self.request("GET", f"/api/tasks/{task}", headers={"Host": "evil.example:80"})
        self.assertEqual(status, 421)

    def test_a_cross_site_origin_is_refused_even_with_a_valid_token(self):
        task, _ = self.make_card()
        status, _, _ = self.request("POST", f"/api/tasks/{task}/comments", {"body": "x"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.counts()["comments"], 0)
        status, _, _ = self.request("GET", "/api/board", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_our_own_origin_is_accepted(self):
        status, _, _ = self.request("GET", "/api/board", headers={"Origin": self.service.origin})
        self.assertEqual(status, 200)

    def test_a_write_must_be_json_so_a_plain_form_post_cannot_trigger_it(self):
        task, _ = self.make_card()
        status, _, _ = self.request("POST", f"/api/tasks/{task}/comments", raw_body="body=x",
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)
        self.assertEqual(self.counts()["comments"], 0)

    def test_no_cors_headers_are_ever_sent_and_preflights_are_refused(self):
        _, response, _ = self.request("GET", "/api/board")
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        status, response, _ = self.request("OPTIONS", "/api/board", token=None)
        self.assertEqual(status, 405)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_the_wrong_token_changes_nothing(self):
        task, _ = self.make_card()
        status, _, _ = self.request("POST", f"/api/tasks/{task}/comments", {"body": "x"}, token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(self.counts()["comments"], 0)

    def test_reading_never_changes_the_database(self):
        task, _ = self.make_card()
        added = self.add_csv(task)
        before = self.counts()
        for path in ("/api/board", "/api/board?needs=1", f"/api/tasks/{task}", "/api/targets",
                     f"/api/artifacts/{added['artifact_id']}/versions/1/preview",
                     f"/api/artifacts/{added['artifact_id']}/versions/1/content", "/", "/app.js", "/style.css"):
            status, _, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)
        self.assertEqual(self.counts(), before)

    def test_the_page_carries_no_secret_and_a_strict_content_security_policy(self):
        status, response, data = self.request("GET", "/", token=None)
        self.assertEqual(status, 200)
        csp = response.getheader("Content-Security-Policy")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        for path in ("/", "/app.js", "/style.css"):
            _, _, body = self.request("GET", path, token=None)
            self.assertNotIn(self.token.encode(), body)

    def test_logs_never_contain_tokens_or_request_bodies(self):
        task, _ = self.make_card()
        self.request("POST", f"/api/tasks/{task}/comments", {"body": "SECRET-BODY-TEXT"})
        self.request("GET", f"/api/tasks/{task}", token="some-other-token-value")
        joined = "\n".join(self.logs)
        self.assertNotIn(self.token, joined)
        self.assertNotIn("some-other-token-value", joined)
        self.assertNotIn("SECRET-BODY-TEXT", joined)
        self.assertTrue(self.logs)

    def test_oversized_and_malformed_bodies_are_rejected(self):
        task, _ = self.make_card()
        status, _, _ = self.request("POST", f"/api/tasks/{task}/comments", raw_body="{not json",
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", f"/api/tasks/{task}/comments", raw_body="[1]",
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)


class WebSourceRulesTest(ServiceCase):
    """The shipped page must follow the rendering rules the security design depends on."""

    def test_the_scripts_never_build_markup_from_strings(self):
        source = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\(", r"new Function"):
            self.assertIsNone(re.search(pattern, source), pattern)

    def test_the_html_has_no_inline_script_or_style(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html))
        self.assertIsNone(re.search(r"<style", html))
        self.assertIsNone(re.search(r"\sstyle=", html))
        self.assertIsNone(re.search(r"\son\w+=", html))

    def test_the_page_uses_no_external_resources(self):
        for name in ("index.html", "app.js", "style.css"):
            text = (WEB_DIR / name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"https?://(?!127\.0\.0\.1|localhost)", text.replace("http://www.w3.org", "")), name)
