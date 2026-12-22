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

    def page(self, path, body):
        """POST as the page does: it always says it is the UI."""
        status, _, data = self.request("POST", path, body, headers={"X-Agent-Handoff-Client": "ui"})
        self.assertEqual(status, 200, data[:300])
        return json.loads(data)["result"]

    def test_acceptance_records_note_once_and_applies_only_to_the_version(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_verdict(task)
        detail_path = f"/api/tasks/{task}"
        before = self.result("GET", detail_path)
        self.assertEqual(before["task"]["status"], "needs_user")
        path = self.accept_path(artifact)
        first = self.page(path, {"event_id": "accept-1", "note": "Reviewed light and dark."})
        self.assertEqual(self.page(path, {"event_id": "accept-1"}), first)
        self.assertEqual(self.page(path, {"event_id": "accept-again"}), first)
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
        self.page(self.accept_path(first), {"event_id": "accept-first"})
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["task"]["reasons"], ["verdict: 1 of 2 criteria failed"])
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
             "--url", self.service.origin, "--artifact", artifact["artifact_id"], "--version", "1", "--note", "Reviewed",
             "--user-said", "accept it"],
            capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"]["accepted"]["note"], "Reviewed")
        self.assertEqual(json.loads(result.stdout)["result"]["accepted"]["user_said"], "accept it")


class AcceptVerdictGroundsTest(ServiceCase):
    """Only the user judges a verdict that is not a full pass; the coordinator may accept on grounds only."""

    def add_rows(self, task, rows, name="review.md"):
        path = self.tmp / name
        path.write_text("".join(f"| Criterion {n} | {verdict} | note |\n" for n, verdict in enumerate(rows, 1)),
                        encoding="utf-8")
        return self.seed.add_artifact(task, path, "verdict", name=name, created_by="verifier")

    def accept_path(self, artifact):
        return f"/api/artifacts/{artifact['artifact_id']}/versions/{artifact['version']}/accept"

    def send(self, path, body, client):
        status, _, data = self.request("POST", path, body, headers={"X-Agent-Handoff-Client": client})
        return status, json.loads(data)

    def stored(self, artifact):
        row = self.seed.store.conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (f"verdict_accepted:{artifact['artifact_id']}:{artifact['version']}",),
        ).fetchone()
        return json.loads(row["value"]) if row else None

    def comments(self, task):
        return [comment["body"] for comment in self.result("GET", f"/api/tasks/{task}")["comments"]]

    def refused(self, path, body, client="cli", code="user_decision_required"):
        status, data = self.send(path, body, client)
        self.assertFalse(data["ok"], data)
        self.assertEqual(data["error"]["code"], code, data)
        return status

    def test_ui_accept_of_a_partial_verdict_is_the_users_judgement(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "inconclusive", "pass", "pass", "pass"])
        status, data = self.send(self.accept_path(artifact), {"event_id": "ui-accept", "note": "Looked."}, "ui")
        self.assertEqual(status, 200, data)
        accepted = data["result"]["accepted"]
        self.assertEqual(
            {key: accepted[key] for key in ("by", "surface", "grounds", "failing", "total", "note")},
            {"by": "user", "surface": "ui", "grounds": "judged", "failing": 2, "total": 5, "note": "Looked."},
        )
        self.assertTrue(accepted["at"])
        self.assertNotIn("superseded_by", accepted)
        self.assertNotIn("user_said", accepted)
        self.assertEqual(self.stored(artifact), accepted)
        self.assertEqual(self.comments(task), ["Accepted review.md v1 (2 of 5 criteria not pass)\n\nLooked."])
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["artifacts"][0]["accepted_label"], "Accepted by you")

    def test_cli_accept_of_a_partial_verdict_without_grounds_is_refused_and_stores_nothing(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "inconclusive", "pass", "pass", "pass"])
        before = self.counts()
        self.assertEqual(self.refused(self.accept_path(artifact), {"event_id": "cli-accept"}), 403)
        self.assertEqual(self.refused(self.accept_path(artifact), {"event_id": "cli-blank", "user_said": "  "}), 403)
        self.assertIsNone(self.stored(artifact))
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.result("GET", f"/api/tasks/{task}")["task"]["status"], "needs_user")

    def test_a_client_that_does_not_say_it_is_the_page_is_held_to_the_coordinator_rule(self):
        # The page always sends "ui"; a bare API call or an unknown client must not count as the user's judgement.
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "pass"])
        for client in ("", "curl", "api"):
            with self.subTest(client=client or "no header"):
                headers = {"X-Agent-Handoff-Client": client} if client else {}
                status, _, data = self.request("POST", self.accept_path(artifact),
                                               {"event_id": f"api-{client or 'none'}"}, headers=headers)
                self.assertEqual(status, 403, data)
                self.assertEqual(json.loads(data)["error"]["code"], "user_decision_required")
        self.assertIsNone(self.stored(artifact))

    def test_a_later_version_of_the_same_verdict_can_supersede_an_earlier_one(self):
        task, _ = self.make_card(self.repo_a)
        first = self.add_rows(task, ["fail", "pass"], name="same.md")
        second = self.add_rows(task, ["pass", "pass"], name="same.md")
        self.assertEqual((second["artifact_id"], second["version"]), (first["artifact_id"], 2))
        self.refused(self.accept_path(second), {"event_id": "sup-back", "superseded_by": f"{first['artifact_id']}:1"})
        status, data = self.send(self.accept_path(first),
                                 {"event_id": "sup-same", "superseded_by": f"{first['artifact_id']}:2"}, "cli")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["result"]["accepted"]["grounds"], "superseded")

    def test_cli_supersede_must_name_a_later_passing_or_accepted_verdict_on_the_same_card(self):
        task, _ = self.make_card(self.repo_a)
        other_task, _ = self.make_card(self.repo_a, title="other card")
        older = self.add_rows(task, ["pass", "pass"], name="round-0.md")
        other_card = self.add_rows(other_task, ["pass", "pass"], name="elsewhere.md")
        artifact = self.add_rows(task, ["fail", "pass"], name="round-1.md")
        later_failing = self.add_rows(task, ["fail", "pass"], name="round-2-draft.md")
        path = self.accept_path(artifact)

        def ref(item):
            return f"{item['artifact_id']}:{item['version']}"

        for name, target in (("older", older), ("other-card", other_card), ("later-failing", later_failing),
                             ("itself", artifact)):
            with self.subTest(name):
                self.refused(path, {"event_id": f"sup-{name}", "superseded_by": ref(target)})
        self.refused(path, {"event_id": "sup-missing", "superseded_by": "A-999:1"}, code="not_found")
        for bad in ("A-2", "round-2", "A-2:x", "A-2:0", 7):
            with self.subTest(bad=bad):
                self.refused(path, {"event_id": f"sup-bad-{bad}", "superseded_by": bad}, code="invalid_input")
        self.refused(path, {"event_id": "sup-both", "superseded_by": ref(older), "user_said": "fine"},
                     code="invalid_input")
        self.assertIsNone(self.stored(artifact))

        later = self.add_rows(task, ["pass", "pass", "pass"], name="round-2.md")
        status, data = self.send(path, {"event_id": "sup-ok", "superseded_by": ref(later)}, "cli")
        self.assertEqual(status, 200, data)
        accepted = data["result"]["accepted"]
        self.assertEqual(
            {key: accepted.get(key) for key in ("by", "surface", "grounds", "superseded_by", "failing", "total")},
            {"by": "coordinator", "surface": "cli", "grounds": "superseded", "superseded_by": ref(later),
             "failing": 1, "total": 2},
        )
        self.assertEqual(self.stored(artifact), accepted)
        self.assertEqual(self.comments(task)[-1],
                         f"Accepted round-1.md v1 (1 of 2 criteria not pass)\n\nSuperseded by {later['artifact_id']} v1")
        detail = self.result("GET", f"/api/tasks/{task}")
        labels = {item["artifact_id"]: item["accepted_label"] for item in detail["artifacts"]}
        self.assertEqual(labels[artifact["artifact_id"]], f"Superseded by {later['artifact_id']} v1")

    def test_cli_supersede_by_a_later_verdict_the_user_accepted(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "pass"], name="round-1.md")
        later = self.add_rows(task, ["inconclusive", "pass"], name="round-2.md")
        ref = f"{later['artifact_id']}:1"
        self.refused(self.accept_path(artifact), {"event_id": "too-soon", "superseded_by": ref})
        self.assertEqual(self.send(self.accept_path(later), {"event_id": "user-ok"}, "ui")[0], 200)
        status, data = self.send(self.accept_path(artifact), {"event_id": "sup", "superseded_by": ref}, "cli")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["result"]["accepted"]["grounds"], "superseded")

    def test_cli_accept_relaying_the_users_words_stores_the_quote(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "inconclusive", "pass", "pass", "pass"])
        self.refused(self.accept_path(artifact), {"event_id": "said-bad", "user_said": 3}, code="invalid_input")
        status, data = self.send(self.accept_path(artifact),
                                 {"event_id": "said", "user_said": "ok to ship", "note": "Relayed."}, "cli")
        self.assertEqual(status, 200, data)
        accepted = data["result"]["accepted"]
        self.assertEqual(
            {key: accepted.get(key) for key in ("by", "surface", "grounds", "user_said", "note")},
            {"by": "coordinator", "surface": "cli", "grounds": "on_behalf", "user_said": "ok to ship",
             "note": "Relayed."},
        )
        self.assertEqual(self.stored(artifact), accepted)
        self.assertEqual(
            self.comments(task),
            ["Accepted review.md v1 (2 of 5 criteria not pass)\n\n"
             "Accepted by coordinator on your behalf: 'ok to ship'\n\nRelayed."],
        )
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["artifacts"][0]["accepted_label"],
                         "Accepted by coordinator on your behalf: 'ok to ship'")

    def test_cli_accept_of_a_full_pass_needs_no_grounds(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["pass", "pass", "pass"])
        status, data = self.send(self.accept_path(artifact), {"event_id": "full"}, "cli")
        self.assertEqual(status, 200, data)
        accepted = data["result"]["accepted"]
        self.assertEqual(
            {key: accepted[key] for key in ("by", "surface", "grounds", "failing", "total")},
            {"by": "coordinator", "surface": "cli", "grounds": "judged", "failing": 0, "total": 3},
        )
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["artifacts"][0]["accepted_label"], "Accepted by the coordinator")

    def test_existing_records_load_unchanged(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "pass"])
        old = {"by": "user", "at": "2026-12-01T10:00:00+00:00", "note": "Old."}
        self.seed.store.conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (f"verdict_accepted:{artifact['artifact_id']}:1", json.dumps(old), old["at"]),
        )
        self.seed.store.conn.commit()
        detail = self.result("GET", f"/api/tasks/{task}")
        self.assertEqual(detail["artifacts"][0]["accepted"], old)
        self.assertEqual(detail["artifacts"][0]["accepted_label"], "Accepted (source not recorded)")
        self.assertEqual(detail["task"]["reasons"], [])
        status, data = self.send(self.accept_path(artifact), {"event_id": "again"}, "cli")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["result"]["accepted"], old)
        unaccepted = self.add_rows(task, ["fail", "pass"], name="other.md")
        detail = self.result("GET", f"/api/tasks/{task}")
        labels = {item["artifact_id"]: item["accepted_label"] for item in detail["artifacts"]}
        self.assertIsNone(labels[unaccepted["artifact_id"]])

    def run_cli(self, *extra):
        (self.home / board_signin.FILE_NAME).write_text(
            json.dumps({board_signin.KEY: self.token}), encoding="utf-8",
        )
        return subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "board", "artifact", "accept",
             "--url", self.service.origin, *extra],
            capture_output=True, text=True, env={"PYTHONPATH": str(SRC)}, timeout=30,
        )

    def test_cli_flags_reach_the_service(self):
        task, _ = self.make_card(self.repo_a)
        artifact = self.add_rows(task, ["fail", "pass"], name="round-1.md")
        later = self.add_rows(task, ["pass", "pass"], name="round-2.md")
        quoted = self.add_rows(task, ["inconclusive", "pass"], name="human.md")
        refused = self.run_cli("--artifact", artifact["artifact_id"], "--version", "1")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("user_decision_required", refused.stderr)
        superseded = self.run_cli("--artifact", artifact["artifact_id"], "--version", "1",
                                  "--superseded-by", f"{later['artifact_id']}:1")
        self.assertEqual(superseded.returncode, 0, superseded.stderr)
        self.assertEqual(json.loads(superseded.stdout)["result"]["accepted"]["grounds"], "superseded")
        relayed = self.run_cli("--artifact", quoted["artifact_id"], "--version", "1", "--user-said", "ok to ship")
        self.assertEqual(relayed.returncode, 0, relayed.stderr)
        self.assertEqual(json.loads(relayed.stdout)["result"]["accepted"]["user_said"], "ok to ship")
