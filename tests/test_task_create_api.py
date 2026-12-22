import json
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_board_actions import ServiceCase

from agent_handoff.errors import InvalidInput


class TaskCreateApiTest(ServiceCase):
    def test_create_task_with_repo_path_creates_ready_card_and_dispatches_nothing(self):
        before = self.counts()
        created = self.result(
            "POST",
            "/api/tasks",
            {"title": "  Normalize invoice totals  ", "repo_id": None, "repo_path": str(self.repo_a), "event_id": "t1"},
        )
        self.assertEqual(created["title"], "Normalize invoice totals")
        self.assertEqual(created["status"], "ready")
        self.assertTrue(created["task_id"].startswith("T-"))
        self.assertTrue(created["repo_id"])

        after = self.counts()
        self.assertEqual(after["tasks"], before["tasks"] + 1)
        for table in ("steps", "decisions", "dispatch_intents", "attempts"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(self.fake.delivered, {})

        board = self.result("GET", "/api/board")
        ready_ids = [card["task_id"] for card in board["columns"]["ready"]]
        self.assertIn(created["task_id"], ready_ids)

    def test_create_task_with_plain_folder_repo_path_and_repo_id(self):
        folder = self.tmp / "plain-notes"
        folder.mkdir()
        first = self.result(
            "POST",
            "/api/tasks",
            {"title": "First folder card", "repo_id": None, "repo_path": str(folder), "event_id": "t-folder"},
        )
        second = self.result(
            "POST",
            "/api/tasks",
            {"title": "Second folder card", "repo_id": first["repo_id"], "repo_path": None, "event_id": "t-by-id"},
        )
        self.assertEqual(second["repo_id"], first["repo_id"])
        self.assertNotEqual(second["task_id"], first["task_id"])
        board = self.result("GET", "/api/board")
        titles = {card["title"] for card in board["columns"]["ready"]}
        self.assertEqual(titles, {"First folder card", "Second folder card"})

    def test_create_task_is_idempotent_on_event_id(self):
        body = {"title": "One card only", "repo_id": None, "repo_path": str(self.repo_a), "event_id": "dup-task"}
        first = self.result("POST", "/api/tasks", body)
        again = self.result("POST", "/api/tasks", body)
        self.assertEqual(first, again)
        self.assertEqual(self.counts()["tasks"], 1)

    def test_create_task_validation_errors(self):
        # missing or blank event_id
        self.assertEqual(
            self.error_code("POST", "/api/tasks", {"title": "x", "repo_path": str(self.repo_a)}, status=400),
            "invalid_input",
        )
        self.assertEqual(
            self.error_code(
                "POST", "/api/tasks", {"title": "x", "repo_path": str(self.repo_a), "event_id": "  "}, status=400
            ),
            "invalid_input",
        )
        # invalid title
        for bad_title in ("", "   ", "a" * 201, 123):
            self.assertEqual(
                self.error_code(
                    "POST",
                    "/api/tasks",
                    {"title": bad_title, "repo_path": str(self.repo_a), "event_id": "bad-title"},
                    status=400,
                ),
                "invalid_input",
            )
        # trimmed 200-char title is accepted
        ok = self.result(
            "POST",
            "/api/tasks",
            {"title": "  " + ("a" * 200) + "  ", "repo_path": str(self.repo_a), "event_id": "max-title"},
        )
        self.assertEqual(len(ok["title"]), 200)

        # neither repo_id nor repo_path
        self.assertEqual(
            self.error_code("POST", "/api/tasks", {"title": "x", "event_id": "no-repo"}, status=400),
            "invalid_input",
        )
        # both repo_id and repo_path
        self.assertEqual(
            self.error_code(
                "POST",
                "/api/tasks",
                {"title": "x", "repo_id": ok["repo_id"], "repo_path": str(self.repo_a), "event_id": "both-repos"},
                status=400,
            ),
            "invalid_input",
        )
        # unknown repo_id
        self.assertEqual(
            self.error_code(
                "POST", "/api/tasks", {"title": "x", "repo_id": "unknown-repo", "event_id": "unk-repo"}, status=400
            ),
            "invalid_input",
        )
        # non-existent repo_path
        self.assertEqual(
            self.error_code(
                "POST",
                "/api/tasks",
                {"title": "x", "repo_path": str(self.tmp / "missing-dir"), "event_id": "miss-dir"},
                status=400,
            ),
            "invalid_input",
        )
        # repo_path pointing to a file instead of a directory
        a_file = self.tmp / "plain.txt"
        a_file.write_text("hello\n", encoding="utf-8")
        self.assertEqual(
            self.error_code(
                "POST", "/api/tasks", {"title": "x", "repo_path": str(a_file), "event_id": "file-path"}, status=400
            ),
            "invalid_input",
        )

        # known repo_id whose checkout directory disappeared on disk
        gone_dir = self.tmp / "gone-folder"
        gone_dir.mkdir()
        gone_reg = self.seed.register_repo(gone_dir)
        gone_dir.rmdir()
        self.assertEqual(
            self.error_code(
                "POST",
                "/api/tasks",
                {"title": "x", "repo_id": gone_reg["repo_id"], "event_id": "gone-checkout"},
                status=400,
            ),
            "invalid_input",
        )

    def test_add_step_endpoint_supports_roles_including_user_and_bumps_revision(self):
        task = self.result(
            "POST", "/api/tasks", {"title": "Card with steps", "repo_path": str(self.repo_a), "event_id": "tc1"}
        )["task_id"]
        rev0 = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]
        before = self.counts()

        step1 = self.result(
            "POST",
            f"/api/tasks/{task}/steps",
            {
                "title": "  Draft plan  ",
                "role": "planner",
                "acceptance": [{"text": "Covers edge cases", "check": "human"}, {"text": "Unit tests pass", "check": "machine"}],
                "event_id": "s1",
            },
        )
        self.assertEqual(step1, {"step_id": f"{task}.S1", "position": 1, "role": "planner"})
        rev1 = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]
        self.assertEqual(rev1, rev0 + 1)

        step2 = self.result(
            "POST",
            f"/api/tasks/{task}/steps",
            {"title": "Approve plan", "role": "user", "acceptance": [], "event_id": "s2"},
        )
        self.assertEqual(step2, {"step_id": f"{task}.S2", "position": 2, "role": "user"})
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["task"]["revision"], rev0 + 2)
        self.assertEqual([s["title"] for s in detail["steps"]], ["Draft plan", "Approve plan"])
        self.assertEqual(
            detail["steps"][0]["acceptance"],
            [{"text": "Covers edge cases", "check": "human"}, {"text": "Unit tests pass", "check": "machine"}],
        )

        after = self.counts()
        self.assertEqual(after["steps"], before["steps"] + 2)
        for table in ("decisions", "dispatch_intents", "attempts"):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(self.fake.delivered, {})

    def test_add_step_is_idempotent_on_event_id_and_preserves_revision(self):
        task = self.seed.create_task(self.repo_a, "Idempotent step")["task_id"]
        rev_before = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]
        payload = {
            "title": "Implement fix",
            "role": "implementer",
            "acceptance": [{"text": "Clean diff", "check": "human"}],
            "event_id": "step-evt-1",
        }
        first = self.result("POST", f"/api/tasks/{task}/steps", payload)
        rev_after = self.result("GET", f"/api/tasks/{task}")["task"]["revision"]
        again = self.result("POST", f"/api/tasks/{task}/steps", payload)
        self.assertEqual(first, again)
        self.assertEqual(rev_after, rev_before + 1)
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["revision"], rev_after)
        self.assertEqual(self.counts()["steps"], 1)

        # Direct Board.add_step idempotency check
        direct1 = self.seed.add_step(task, "Verify", "verifier", event_id="direct-s1")
        direct2 = self.seed.add_step(task, "Verify", "verifier", event_id="direct-s1")
        self.assertEqual(direct1, direct2)
        self.assertEqual(self.counts()["steps"], 2)

        # EventConflict if event_id reused across kinds
        self.assertEqual(
            self.error_code(
                "POST", "/api/tasks", {"title": "reuse", "repo_path": str(self.repo_a), "event_id": "step-evt-1"}, status=400
            ),
            "event_conflict",
        )

    def test_add_step_validation_and_not_found(self):
        task = self.seed.create_task(self.repo_a, "Validation card")["task_id"]

        # unknown task -> 404 not_found
        self.assertEqual(
            self.error_code(
                "POST",
                "/api/tasks/T-9999/steps",
                {"title": "Step", "role": "implementer", "acceptance": [], "event_id": "nf-1"},
                status=404,
            ),
            "not_found",
        )

        # missing or blank event_id
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {"title": "Step", "role": "implementer", "acceptance": []},
                status=400,
            ),
            "invalid_input",
        )

        # bad title
        for bad_title in ("", "   ", "x" * 201, 42):
            self.assertEqual(
                self.error_code(
                    "POST",
                    f"/api/tasks/{task}/steps",
                    {"title": bad_title, "role": "implementer", "acceptance": [], "event_id": "bad-t"},
                    status=400,
                ),
                "invalid_input",
            )

        # bad role
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {"title": "Step", "role": "wizard", "acceptance": [], "event_id": "bad-role"},
                status=400,
            ),
            "invalid_input",
        )

        # acceptance not a list
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {"title": "Step", "role": "implementer", "acceptance": "not-a-list", "event_id": "bad-acc-type"},
                status=400,
            ),
            "invalid_input",
        )

        # more than 10 acceptance items
        too_many = [{"text": f"c{n}", "check": "human"} for n in range(11)]
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {"title": "Step", "role": "implementer", "acceptance": too_many, "event_id": "too-many"},
                status=400,
            ),
            "invalid_input",
        )

        # exactly 10 acceptance items is allowed
        ten = [{"text": f"c{n}", "check": "human"} for n in range(10)]
        ok = self.result(
            "POST",
            f"/api/tasks/{task}/steps",
            {"title": "Step with 10", "role": "implementer", "acceptance": ten, "event_id": "ten-ok"},
        )
        self.assertEqual(ok["position"], 1)

        # acceptance item carrying 'run' is rejected
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {
                    "title": "Step",
                    "role": "verifier",
                    "acceptance": [{"text": "tests pass", "check": "machine", "run": ["pytest"]}],
                    "event_id": "has-run",
                },
                status=400,
            ),
            "invalid_input",
        )

        # bad acceptance check / empty text
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {
                    "title": "Step",
                    "role": "verifier",
                    "acceptance": [{"text": "ok", "check": "robot"}],
                    "event_id": "bad-chk",
                },
                status=400,
            ),
            "invalid_input",
        )
        self.assertEqual(
            self.error_code(
                "POST",
                f"/api/tasks/{task}/steps",
                {
                    "title": "Step",
                    "role": "verifier",
                    "acceptance": [{"text": "   ", "check": "human"}],
                    "event_id": "empty-acc-txt",
                },
                status=400,
            ),
            "invalid_input",
        )

    def test_capability_tokens_and_transport_checks_on_both_endpoints(self):
        task, (step,) = self.make_card()
        self.seed.submit_intent(task, step, {"adapter": "fake", "session_ref": "agent-1"})
        attempt_id = self.seed.store.conn.execute("SELECT attempt_id FROM attempts").fetchone()["attempt_id"]

        tokens = [
            self.seed.issue_capability(task, "read", label="reader"),
            self.seed.issue_capability(task, "comment", label="commenter"),
            self.seed.write_capability(task, attempt_id, label="writer"),
        ]
        before = self.counts()
        for tok in tokens:
            self.assertEqual(
                self.error_code(
                    "POST",
                    "/api/tasks",
                    {"title": "Forbidden", "repo_path": str(self.repo_a), "event_id": "f1"},
                    token=tok,
                    status=403,
                ),
                "forbidden",
            )
            self.assertEqual(
                self.error_code(
                    "POST",
                    f"/api/tasks/{task}/steps",
                    {"title": "Forbidden", "role": "implementer", "acceptance": [], "event_id": "f2"},
                    token=tok,
                    status=403,
                ),
                "forbidden",
            )
        self.assertEqual(self.counts(), before)

        # Missing/bad token -> 401
        self.assertEqual(
            self.error_code(
                "POST", "/api/tasks", {"title": "No auth", "repo_path": str(self.repo_a), "event_id": "u1"}, token=None, status=401
            ),
            "unauthorized",
        )
        # Foreign Host -> 421, foreign Origin -> 403
        status, _, _ = self.request(
            "POST",
            "/api/tasks",
            {"title": "Host", "repo_path": str(self.repo_a), "event_id": "h1"},
            headers={"Host": "evil.example:80"},
        )
        self.assertEqual(status, 421)
        status, _, _ = self.request(
            "POST",
            f"/api/tasks/{task}/steps",
            {"title": "Origin", "role": "user", "acceptance": [], "event_id": "o1"},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
