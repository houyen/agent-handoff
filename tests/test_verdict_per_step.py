import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import views


class VerdictPerStepTest(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.first, self.second = (self.attempt_of(self.board.add_step(self.task, title, "verifier")["step_id"])
                                   for title in ("check one", "check two"))

    def attempt_of(self, step):
        return self.attempts(self.submit(step_id=step)["intent_key"])[-1]["attempt_id"]

    def add(self, text, attempt=None, name="verdict.txt", kind="verdict"):
        path = self.tmp / "upload"
        path.write_text(text, encoding="utf-8")
        return self.board.add_artifact(self.task, path, kind, name=name, attempt_id=attempt)

    def names(self):
        return [row["name"] for row in self.board.store.conn.execute("SELECT name FROM artifacts ORDER BY seq")]

    def test_a_passing_verdict_of_one_step_does_not_hide_a_failing_one_of_another(self):
        failed = self.add("rules hold: fail - broken\n", self.first)
        passed = self.add("rules hold: pass - ok\n", self.second)
        self.assertNotEqual(failed["artifact_id"], passed["artifact_id"])
        self.assertEqual((passed["version"], passed["name"]), (1, "verdict-S3.txt"))
        self.assertIn("verdict: 1 of 1 criteria failed",
                      views.derive_status(self.board.store.conn, self.task, self.board)["reasons"])

    def test_a_step_that_judges_again_adds_a_version_to_its_own_verdict(self):
        first = self.add("rules hold: fail - broken\n", self.first)
        second = self.add("rules hold: fail - broken\n", self.second)
        revised = self.add("rules hold: pass - ok\n", self.second)
        self.assertEqual((revised["artifact_id"], revised["version"]), (second["artifact_id"], 2))
        again = self.add("rules hold: pass - ok\n", self.first)
        self.assertEqual((again["artifact_id"], again["version"]), (first["artifact_id"], 2))
        self.assertEqual(self.names(), ["verdict.txt", "verdict-S3.txt"])

    def test_a_verdict_is_not_filed_under_an_output_of_another_kind(self):
        self.add("notes\n", self.first, name="report.md", kind="data_file")
        made = self.add("rules hold: fail - broken\n", self.first, name="report.md")
        self.assertEqual((made["name"], made["version"]), ("report-S2.md", 1))
        self.assertIn("verdict: 1 of 1 criteria failed",
                      views.derive_status(self.board.store.conn, self.task, self.board)["reasons"])

    def test_other_outputs_and_uploads_by_the_user_keep_one_artifact_per_name(self):
        self.add("a\n", self.first, name="out.json", kind="data_file")
        self.assertEqual(self.add("b\n", self.second, name="out.json", kind="data_file")["version"], 2)
        self.add("rules hold: fail - broken\n")
        self.assertEqual(self.add("rules hold: pass - ok\n")["version"], 2)
        self.assertEqual(self.names(), ["out.json", "verdict.txt"])
