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


if __name__ == "__main__":
    unittest.main()
