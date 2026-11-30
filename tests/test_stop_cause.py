import unittest

from agent_handoff.stop_cause import classify_stop


class ClassifyStopTest(unittest.TestCase):
    def test_a_quota_message_is_recognised_and_quoted(self):
        found = classify_stop(["working...", "Error: Third-party quota reached. Please switch to Gemini models"])
        self.assertEqual(found["cause"], "quota")
        self.assertEqual(found["excerpt"], "Error: Third-party quota reached. Please switch to Gemini models")

    def test_other_limit_wordings_count(self):
        for line in ("You've hit your usage limit", "429 Too Many Requests: rate limit exceeded",
                     "RESOURCE_EXHAUSTED", "insufficient credits", "Out of credits"):
            self.assertEqual(classify_stop([line])["cause"], "quota", line)

    def test_ordinary_output_is_not_a_cause(self):
        self.assertIsNone(classify_stop(["running tests", "all 12 passed", "done"]))
        self.assertIsNone(classify_stop([]))

    def test_the_latest_match_wins(self):
        found = classify_stop(["quota reached", "retrying", "usage limit hit"])
        self.assertEqual(found["excerpt"], "usage limit hit")

    def test_the_excerpt_is_one_short_clean_line(self):
        noisy = "\x1b[31m" + "quota reached " + "x" * 400 + "\x1b[0m"
        found = classify_stop([noisy])
        self.assertLessEqual(len(found["excerpt"]), 160)
        self.assertNotIn("\x1b", found["excerpt"])

    def test_unknown_row_shapes_are_skipped_not_fatal(self):
        found = classify_stop([None, 7, {"text": "quota reached"}, {"other": 1}, ["x"]])
        self.assertEqual(found["cause"], "quota")

    def test_the_reset_time_in_the_message_is_read_in_seconds(self):
        for line, seconds in (("quota reached. Resets in 10m43s.", 643), ("usage limit. Resets in 2h", 7200),
                              ("usage limit, resets in 1h5m", 3900), ("quota reached resets in 45s", 45)):
            self.assertEqual(classify_stop([line])["reset_seconds"], seconds, line)
        self.assertIsNone(classify_stop(["quota reached"])["reset_seconds"])

    def test_a_signed_out_agent_is_its_own_cause(self):
        for line in ("Please sign in to continue", "Error: not logged in", "Authentication failed: invalid API key",
                     "401 Unauthorized"):
            found = classify_stop([line])
            self.assertEqual(found["cause"], "auth", line)
            self.assertNotIn("reset_seconds", found)

    def test_quota_wins_over_auth_when_both_appear_in_the_tail(self):
        self.assertEqual(classify_stop(["not logged in", "quota reached"])["cause"], "quota")


if __name__ == "__main__":
    unittest.main()
