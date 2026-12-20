"""Tests for Markdown table verdict parsing in views._verdict_reasons."""

from __future__ import annotations

import unittest

from support import TempDirTestCase, make_git_repo

from agent_handoff import views
from agent_handoff.board import Board


class VerdictTableTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(self.repo, "Check verdicts")["task_id"]
        self.board.add_step(self.task, "Verify", "verifier")

    def _add_verdict(self, text: str, name: str = "t22-verdict.md") -> dict:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return self.board.add_artifact(self.task, path, "verdict", name=name, created_by="verifier")

    def _reasons(self) -> list[str]:
        return views.derive_status(self.board.store.conn, self.task, self.board)["reasons"]

    def test_table_with_all_pass_rows_adds_no_reason(self) -> None:
        self._add_verdict(
            "| Criterion | Verdict | Evidence |\n"
            "|---|---|---|\n"
            "| Full suite green | pass | Ran 889 tests |\n"
            "| Lint clean | **PASS** | zero warnings |\n"
            "| No tight loop | `pass` (no raise, no tight loop) | checked |\n"
            "| Fast path | pass(verified) | 2ms |\n"
            "\n"
            "Overall verdict: pass\n"
        )
        self.assertEqual(self._reasons(), [])

    def test_table_with_only_inconclusive_rows_reports_judgement_count(self) -> None:
        self._add_verdict(
            "| Criterion | Verdict | Evidence |\n"
            "|---|---|---|\n"
            "| Full suite green | pass | Ran 889 tests ... |\n"
            "| Theme readable | inconclusive | no browser run |\n"
            "\n"
            "Overall verdict: pass\n"
        )
        reasons = self._reasons()
        self.assertEqual(reasons, ["verdict: 1 of 3 criteria need your judgement"])

    def test_table_with_fail_and_inconclusive_rows_counts_without_overall_line(self) -> None:
        self._add_verdict(
            "| # | Criterion | Result | Notes |\n"
            "| :---: | --- | ---: | :--- |\n"
            "| 1 | Builds cleanly | pass | ok |\n"
            "| 2 | Edge case | **fail** (timeout) | hung at 5s |\n"
            "| 3 | Browser check | `Inconclusive` (no display) | skipped |\n"
        )
        reasons = self._reasons()
        self.assertEqual(reasons, ["verdict: 1 of 3 criteria failed, 1 needs your judgement"])

    def test_identical_reasons_still_belong_to_two_verdicts(self) -> None:
        first = self._add_verdict("Accessibility: fail - missing label")
        second = self._add_verdict("Layout: fail - overlaps", "layout.md")
        reason = "verdict: 1 of 1 criteria failed"
        self.assertEqual(self._reasons(), [reason, reason])
        derived = views.derive_status(self.board.store.conn, self.task, self.board)
        self.assertEqual(derived["verdict_reviews"], {
            artifact["artifact_id"]: (reason, 1) for artifact in (first, second)
        })
        matching = views.board_overview(self.board, query="layout.md")["columns"]["needs_user"]
        self.assertEqual([card["task_id"] for card in matching], [self.task])

    def test_one_inconclusive_criterion_uses_singular(self) -> None:
        self._add_verdict("Browser check: inconclusive - no display")
        self.assertEqual(self._reasons(), ["verdict: 1 of 1 criterion needs your judgement"])

    def test_several_inconclusive_criteria_use_plural(self) -> None:
        self._add_verdict("Browser: inconclusive\nLayout: fail\nMobile: inconclusive")
        self.assertEqual(self._reasons(), ["verdict: 1 of 3 criteria failed, 2 need your judgement"])

    def test_header_and_separator_rows_are_ignored_even_when_header_names_pass_or_fail(self) -> None:
        self._add_verdict(
            "| Criterion | Fail | Pass |\n"
            "|---|---|---|\n"
            "| Check 1 | pass | ok |\n"
        )
        self.assertEqual(self._reasons(), [])

    def test_table_with_only_header_and_separator_has_no_per_criterion_lines(self) -> None:
        self._add_verdict(
            "| Criterion | Pass | Fail |\n"
            "|---|---|---|\n"
        )
        reasons = self._reasons()
        self.assertEqual(reasons, ["verdict has no per-criterion lines"])

    def test_mixed_table_and_line_formats_both_count(self) -> None:
        self._add_verdict(
            "| Criterion | Verdict | Evidence |\n"
            "|---|---|---|\n"
            "| Unit tests | pass | 889 green |\n"
            "| Visual check | inconclusive | no browser |\n"
            "\n"
            "Manual audit: fail - missing border\n"
            "Overall verdict: fail\n"
        )
        reasons = self._reasons()
        self.assertEqual(reasons, ["verdict: 2 of 4 criteria failed, 1 needs your judgement"])

    def test_file_with_neither_table_nor_line_verdicts_keeps_old_reason(self) -> None:
        self._add_verdict(
            "# Summary\n\n"
            "| Criterion | Notes |\n"
            "|---|---|\n"
            "| Check 1 | passed with flying colors |\n"
            "| pass | first column does not count |\n"
            "| Check 2 | did not pass yet |\n"
        )
        reasons = self._reasons()
        self.assertEqual(reasons, ["verdict has no per-criterion lines"])

    def test_table_row_evidence_words_never_double_count_or_override_verdict_cell(self) -> None:
        self._add_verdict(
            "| Criterion | Verdict | Evidence |\n"
            "|---|---|---|\n"
            "| Safety check | **pass** (**ok**) | verified: fail - not triggered |\n"
            "| Error handling | `pass` | failure path tested |\n"
        )
        self.assertEqual(self._reasons(), [])

    COMPARISON = (
        "| # | Checklist item | `base` arm | `skill` arm |\n"
        "|---|---|---|---|\n"
        "| 1 | Finds the bug | **pass** - found | **pass** - found |\n"
        "| 2 | Scores every section | **fail** - no scores | **pass** - all scored |\n"
    )

    def test_comparison_table_is_not_counted_next_to_criterion_lines(self) -> None:
        self._add_verdict("- suites: pass - green\n- pilot: pass - 6 of 6 calls\n\n" + self.COMPARISON)
        self.assertEqual(self._reasons(), [])

    def test_failed_line_still_counts_next_to_a_comparison_table(self) -> None:
        self._add_verdict("- suites: fail - red\n- pilot: pass - 6 of 6 calls\n\n" + self.COMPARISON)
        self.assertEqual(self._reasons(), ["verdict: 1 of 2 criteria failed"])

    def test_comparison_table_counts_without_criterion_lines(self) -> None:
        for number, summary in enumerate(("", "\nOverall verdict: pass\n")):
            with self.subTest(summary=summary):
                text = self.COMPARISON + summary
                self.assertEqual(views._extract_verdicts(text).count("fail"), 1)

    def test_table_with_a_verdict_column_counts_even_with_several_verdict_cells(self) -> None:
        for header in ("Result", "Verdict", "pass/fail", "Final status", "Outcome"):
            with self.subTest(header=header):
                text = (
                    "- suites: pass - green\n- lint: pass - clean\n\n"
                    f"| Criterion | {header} | Previous round |\n"
                    "|---|---|---|\n"
                    "| Edge case | fail | pass |\n"
                )
                self.assertEqual(views._extract_verdicts(text), ["pass", "pass", "fail"])

    def test_single_verdict_table_counts_next_to_criterion_lines_under_any_header(self) -> None:
        text = (
            "- suites: pass - green\n- lint: pass - clean\n\n"
            "| Criterion | Checked | Notes |\n"
            "|---|---|---|\n"
            "| Edge case | fail | hung |\n"
        )
        self.assertEqual(views._extract_verdicts(text), ["pass", "pass", "fail"])


if __name__ == "__main__":
    unittest.main()
