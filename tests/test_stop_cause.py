import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff.stop_cause import classify_stop, format_tail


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


class FormatTailTest(unittest.TestCase):
    def test_strips_ansi_skips_blank_and_unknown_rows_and_keeps_last_20_lines(self):
        rows = [
            None,
            42,
            "",
            "   ",
            "\x1b[31m   \x1b[0m",
            *[f"\x1b[32m line {i} \x1b[0m" for i in range(1, 26)],
            {"text": "dict line"},
            {"other": "ignored"},
        ]
        got = format_tail(rows)
        lines = got.splitlines()
        self.assertEqual(len(lines), 20)
        self.assertEqual(lines[0], "line 7")
        self.assertEqual(lines[-1], "dict line")
        self.assertNotIn("\x1b", got)

    def test_caps_output_at_2000_chars_keeping_the_end(self):
        rows = [f"line-{i:02d}-" + ("x" * 200) for i in range(15)]
        got = format_tail(rows)
        self.assertLessEqual(len(got), 2000)
        self.assertTrue(got.endswith("line-14-" + ("x" * 200)))

    def test_empty_or_blank_rows_return_empty_string(self):
        self.assertEqual(format_tail([]), "")
        self.assertEqual(format_tail(["   ", "\x1b[0m", None]), "")


if __name__ == "__main__":
    unittest.main()
