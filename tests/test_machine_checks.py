import json
import os
import subprocess
import sys
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import views
from agent_handoff.acceptance_checks import run_check
from agent_handoff.errors import InvalidInput
from agent_handoff.prompts import ContextPrompt

SRC = Path(__file__).resolve().parents[1] / "src"
PY = sys.executable


def machine(text, code="pass", **extra):
    return {"text": text, "check": "machine", "run": [PY, "-c", code], **extra}


class CheckRunnerTest(base.DispatchBase):
    def test_a_passing_command_reports_exit_zero_and_what_it_printed(self):
        got = run_check([PY, "-c", "print('all good')"], self.repo, 30)
        self.assertEqual((got["exit"], got["timed_out"]), (0, False))
        self.assertIn("all good", got["tail"])

    def test_the_default_check_time_fits_a_full_suite_on_a_busy_machine(self):
        # The suite took 357 s with several agents running (22/12); 300 s timed out checks that had passed.
        from agent_handoff.board import CHECK_DEFAULT_SECONDS, CHECK_MAX_SECONDS
        self.assertEqual(CHECK_DEFAULT_SECONDS, 600)
        self.assertLessEqual(CHECK_DEFAULT_SECONDS, CHECK_MAX_SECONDS)

    def test_a_check_does_not_inherit_the_services_python_import_path(self):
        # The service runs with PYTHONPATH pointing at its own checkout. A check that ran with it imported the board's
        # code instead of the code in the working copy it was testing (AT-491, AT-494).
        script = "import os, sys; print('PP=' + os.environ.get('PYTHONPATH', '-')); print('PH=' + os.environ.get('PYTHONHOME', '-'))"
        old = {key: os.environ.get(key) for key in ("PYTHONPATH", "PYTHONHOME")}
        os.environ["PYTHONPATH"] = "/somewhere/else/src"
        os.environ["PYTHONHOME"] = "/somewhere/else"
        try:
            got = run_check([PY, "-c", script], self.repo, 30)
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(got["exit"], 0, got["tail"])
        self.assertIn("PP=-", got["tail"])
        self.assertIn("PH=-", got["tail"])

    def test_a_failing_command_reports_its_exit_and_the_end_of_its_error_output(self):
        got = run_check([PY, "-c", "import sys; print('x' * 900, file=sys.stderr); print('the reason', file=sys.stderr); sys.exit(3)"], self.repo, 30)
        self.assertEqual(got["exit"], 3)
        self.assertIn("the reason", got["tail"])
        self.assertLessEqual(len(got["tail"]), 400)

    def test_unittest_failure_excerpt_keeps_headers_and_exception_lines_in_order(self):
        block = "FAIL: test_first (TestCase)\nTraceback (most recent call last):\nAssertionError: first\n"
        output = (
            block + block + "FAIL: test_second (TestCase)\nTraceback\nAssertionError: second\n"
            "ERROR: test_third (TestCase)\nTraceback\nValueError: third\n"
            + "x" * 800 + "\nFAILED (failures=2, errors=1)\n"
        )
        got = run_check([PY, "-c", f"import sys; print({output!r}); sys.exit(1)"], self.repo, 30)
        self.assertEqual(
            got["tail"].split("\n...\n")[0].splitlines(),
            ["FAIL: test_first (TestCase)", "AssertionError: first", "FAIL: test_second (TestCase)",
             "AssertionError: second", "ERROR: test_third (TestCase)", "ValueError: third"],
        )
        self.assertTrue(got["tail"].endswith("FAILED (failures=2, errors=1)"))

    def test_pytest_failure_excerpt_and_tail_fit_in_storage_cap(self):
        output = (
            "FAILED tests/test_totals.py::test_tax - wrong total\n"
            "FAILED tests/test_totals.py::test_rounding - " + "x" * 3000
            + "\n" + "y" * 800 + "\nFAILED tests/test_totals.py::test_tax - wrong total\n2 failed, 13 passed\n"
        )
        got = run_check([PY, "-c", f"import sys; print({output!r}); sys.exit(1)"], self.repo, 30)
        self.assertEqual(got["tail"].count("FAILED tests/test_totals.py::test_tax - wrong total"), 1)
        self.assertIn("FAILED tests/test_totals.py::test_rounding", got["tail"])
        self.assertTrue(got["tail"].endswith("2 failed, 13 passed"))
        self.assertLessEqual(len(got["tail"]), 2000)

    def test_a_passing_run_keeps_only_the_original_tail(self):
        output = "FAILED is a word in this passing command's log\n" + "x" * 800
        got = run_check([PY, "-c", f"print({output!r})"], self.repo, 30)
        self.assertEqual(got["tail"], "x" * 400)

    def test_a_command_that_runs_too_long_is_stopped_and_marked(self):
        got = run_check([PY, "-c", "import time; time.sleep(30)"], self.repo, 1)
        self.assertTrue(got["timed_out"])
        self.assertNotEqual(got["exit"], 0)

    def test_a_command_that_does_not_exist_fails_cleanly(self):
        got = run_check(["definitely-not-a-program-xyz"], self.repo, 5)
        self.assertEqual(got["exit"], 127)

    def test_the_command_runs_in_the_folder_given_and_never_through_a_shell(self):
        got = run_check([PY, "-c", "import os; print(os.getcwd())"], self.repo, 30)
        self.assertEqual(Path(got["tail"].strip()).resolve(), Path(self.repo).resolve())
        got = run_check(["echo", "a; echo injected"], self.repo, 5)
        self.assertIn("a; echo injected", got["tail"])


class AcceptanceValidationTest(base.DispatchBase):
    def add(self, *items):
        return self.board.add_step(self.task, "x", "implementer", list(items))

    def test_a_machine_item_may_carry_a_command_and_a_timeout(self):
        self.add(machine("tests", timeout_s=120))

    def test_bad_commands_are_refused(self):
        for bad in (
            {"text": "t", "check": "human", "run": [PY]},  # only a machine criterion can run
            {"text": "t", "check": "machine", "run": []},
            {"text": "t", "check": "machine", "run": "python3 -m unittest"},  # a list, not a shell string
            {"text": "t", "check": "machine", "run": [PY, 3]},
            {"text": "t", "check": "machine", "run": [PY], "timeout_s": 0},
            {"text": "t", "check": "machine", "run": [PY], "timeout_s": 99999},
        ):
            with self.assertRaises(InvalidInput):
                self.add(bad)


class MachineCheckFlowTest(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.fail_step = self.board.add_step(self.task, "needs failing check", "implementer",
                                             [machine("exits non-zero", "raise SystemExit(2)")])["step_id"]

    def finish(self, step, outcome="succeeded"):
        key = self.submit(step_id=step)["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.complete_attempt(attempt, outcome, {"via": "test"})
        return attempt

    def with_items(self, *items):
        step = self.board.add_step(self.task, f"s{len(items)}{os.urandom(2).hex()}", "implementer", list(items))["step_id"]
        return step, self.finish(step)

    def card(self):
        cards = [c for column in views.board_overview(self.board)["columns"].values() for c in column]
        return next(c for c in cards if c["task_id"] == self.task)

    def run_all(self):
        return self.dispatcher.run_checks()

    def test_every_criterion_gets_a_status_the_user_can_trust(self):
        step, attempt = self.with_items(machine("tests pass"), {"text": "someone reads it", "check": "human"},
                                        {"text": "no secrets", "check": "machine"})
        self.assertEqual([c["status"] for c in self.board.get_attempt(attempt)["checks"]], ["pending", "human", "unchecked"])
        self.run_all()
        self.assertEqual([c["status"] for c in self.board.get_attempt(attempt)["checks"]], ["passed", "human", "unchecked"])

    def test_checks_run_once_and_only_for_attempts_that_succeeded(self):
        self.with_items(machine("tests pass"))
        self.finish(self.fail_step, outcome="failed")
        self.assertEqual(len(self.run_all()), 1)
        self.assertEqual(self.run_all(), [])

    def test_a_failed_check_puts_the_card_in_front_of_the_user_and_the_step_is_not_done(self):
        attempt = self.finish(self.fail_step)
        self.run_all()
        check = self.board.get_attempt(attempt)["checks"][0]
        self.assertEqual((check["status"], check["exit"]), ("failed", 2))
        card = self.card()
        self.assertEqual(card["status"], "needs_user")
        self.assertTrue(any("check failed: exits non-zero" in r for r in card["reasons"]))
        self.assertEqual(card["steps_done"], 0)
        self.assertEqual(card["step_states"][1], "attention")

    def test_while_checks_are_pending_the_step_counts_as_running_not_done(self):
        self.finish(self.fail_step)
        card = self.card()
        self.assertEqual(card["step_states"][1], "running")
        self.assertEqual(card["steps_done"], 0)

    def test_a_passing_check_lets_the_step_count_as_done(self):
        self.with_items(machine("tests pass"))  # the third step: the first two have no attempt yet
        self.run_all()
        self.assertEqual(self.card()["step_states"][2], "done")

    def test_pending_checks_hold_a_worktree_back_until_they_are_recorded(self):
        _, attempt = self.with_items(machine("tests pass"))
        view = self.board.get_attempt(attempt)
        self.assertTrue(self.dispatcher.checks_pending(view))
        self.run_all()
        self.assertFalse(self.dispatcher.checks_pending(self.board.get_attempt(attempt)))

    def test_pending_work_is_listed_for_a_caller_that_runs_it_outside_its_lock(self):
        _, attempt = self.with_items(machine("tests pass"))
        (job,) = self.dispatcher.pending_checks()
        self.assertEqual((job["attempt_id"], job["index"]), (attempt, 0))
        self.assertEqual(job["argv"][0], PY)
        self.dispatcher.record_check(job["attempt_id"], job["index"], {"exit": 0, "seconds": 0.1, "timed_out": False, "tail": ""})
        self.assertEqual(self.dispatcher.pending_checks(), [])

    def test_the_checks_run_in_the_repository_checkout_when_the_attempt_has_no_worktree(self):
        _, attempt = self.with_items(machine("where", "import os; print(os.getcwd())"))
        self.run_all()
        tail = self.board.quota_mark  # noqa: F841  (the stored output is read through the view below)
        shown = self.board.get_attempt(attempt)["checks"][0]
        self.assertEqual(shown["status"], "passed")
        self.assertEqual(Path(shown["tail"].strip()).resolve(), Path(self.repo).resolve())


class MachineCheckSurfacesTest(base.DispatchBase):
    def test_the_command_line_takes_a_criterion_with_a_command(self):
        done = subprocess.run(
            [PY, "-m", "agent_handoff", "--home", str(self.home), "step", "add", "--task", self.task, "--title", "t",
             "--role", "implementer", "--accept-run", "unit tests pass|python3 -m unittest discover"],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)))
        self.assertEqual(done.returncode, 0, done.stderr)
        item = self.board.get_task(self.task)["steps"][-1]["acceptance"][0]
        self.assertEqual(item, {"text": "unit tests pass", "check": "machine",
                                "run": ["python3", "-m", "unittest", "discover"]})

    def test_a_criterion_without_a_command_in_accept_run_is_refused(self):
        done = subprocess.run(
            [PY, "-m", "agent_handoff", "--home", str(self.home), "step", "add", "--task", self.task, "--title", "t",
             "--role", "implementer", "--accept-run", "no command here"],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)))
        self.assertEqual(done.returncode, 2)

    def test_the_prompt_tells_the_agent_which_criteria_the_program_will_run(self):
        step = self.board.add_step(self.task, "x", "implementer", [machine("tests pass"), {"text": "read", "check": "human"}])["step_id"]
        key = self.submit(step_id=step)["intent_key"]
        self.dispatcher.run_once()
        view = self.board.get_intent(key)["attempts"][-1]
        text = ContextPrompt(self.board)(self.board.get_attempt(view["attempt_id"]))
        self.assertIn("tests pass [machine: the board runs", text)
        self.assertIn("read [human]", text)
