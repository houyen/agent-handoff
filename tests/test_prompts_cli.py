import json
import os
import re
import subprocess
from pathlib import Path

from support import SRC, TempDirTestCase, make_git_repo

from agent_handoff.board import ARTIFACT_KINDS, Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.prompts import ContextPrompt
from agent_handoff.transport import TargetKind
from agent_handoff.transport_fake import FakeTransport


class PromptLoopTest(TempDirTestCase):
    """The prompt's own commands must close the loop: output files in, attempt completed."""

    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        repo = make_git_repo(self.tmp, "book")
        self.task = self.board.create_task(repo, "BOOK-17 normalize table")["task_id"]
        csv = self.tmp / "table.csv"
        csv.write_text("item,count\nrice,10\nbeans,\n", encoding="utf-8")
        self.source = self.board.add_artifact(self.task, csv, "data_file", name="table.csv")
        self.step = self.board.add_step(
            self.task, "normalize the table", "implementer",
            acceptance=[{"text": "no empty cell was invented", "check": "human"}],
        )["step_id"]
        self.fake = FakeTransport()
        self.fake.add_target("agent-1", TargetKind.CODEX_AGENT)
        self.dispatcher = Dispatcher(
            self.board, {"fake": self.fake}, worker_id="w1", prompt_builder=ContextPrompt(self.board)
        )

    def dispatch(self):
        decided = self.board.decide_and_dispatch(
            self.task, self.step, "keep the two empty cells empty",
            {"adapter": "fake", "session_ref": "agent-1"}, event_id="click-1",
            inputs=[{"artifact_id": self.source["artifact_id"], "version": 1}],
        )
        self.dispatcher.run_once()
        return decided, self.fake.delivered["agent-1"][0]

    def run_shell(self, command: str) -> subprocess.CompletedProcess:
        return subprocess.run(command, shell=True, capture_output=True, text=True, env=dict(os.environ))

    def test_the_prompt_carries_the_step_the_decision_the_acceptance_and_the_pinned_input(self):
        _, prompt = self.dispatch()
        self.assertIn("BOOK-17 normalize table", prompt)
        self.assertIn("Step 1 (role: implementer): normalize the table", prompt)
        self.assertIn("keep the two empty cells empty", prompt)
        self.assertIn("no empty cell was invented [human]", prompt)
        self.assertIn(f"{self.source['artifact_id']} version 1", prompt)

    def test_the_prompt_tells_the_agent_not_to_leave_files_in_the_repository_by_default(self):
        _, prompt = self.dispatch()
        self.assertIn("temporary directory, not in the repository", prompt)

    def test_the_local_and_remote_prompts_name_the_valid_artifact_kinds(self):
        decided, local = self.dispatch()
        attempt = self.board.get_intent(decided["intent_key"])["attempts"][0]
        remote = ContextPrompt(self.board, remote_url="http://127.0.0.1:1")(attempt)
        for prompt in (local, remote):
            line = next(line for line in prompt.splitlines() if "<kind> is one of" in line)
            for kind in ARTIFACT_KINDS:
                self.assertIn(kind, line)

    def test_an_implementer_prompt_says_the_board_captures_the_diff(self):
        _, prompt = self.dispatch()
        self.assertIn("do not attach a diff", prompt)

    def test_the_input_command_in_the_prompt_exports_a_named_verified_copy(self):
        _, prompt = self.dispatch()
        self.assertIn("table.csv (", prompt)
        command = next(line.split("): ", 1)[1] for line in prompt.splitlines() if " artifact export " in line)
        folder = self.tmp / "inputs"
        done = self.run_shell(command.replace('"$INPUT_DIR"', f'"{folder}"'))
        self.assertEqual(done.returncode, 0, done.stderr)
        exported = json.loads(done.stdout)["result"]
        self.assertEqual(exported["sha256"], self.source["sha256"])
        self.assertEqual(Path(exported["path"]).name, "table.csv")
        self.assertEqual(Path(exported["path"]).read_text(encoding="utf-8"), "item,count\nrice,10\nbeans,\n")

    def test_following_the_report_back_steps_submits_the_output_and_completes_the_attempt(self):
        decided, prompt = self.dispatch()
        output = self.tmp / "normalized.csv"
        output.write_text("item,count\nrice,10\nbeans,\n", encoding="utf-8")
        add_cmd = re.search(r"1\. For each output file run: (.+)", prompt).group(1)
        add_cmd = add_cmd.replace("<path>", str(output)).replace("<kind>", "data_file")
        added = self.run_shell(add_cmd)
        self.assertEqual(added.returncode, 0, added.stderr)
        complete_cmd = re.search(r"2\. Report the result: (.+)", prompt).group(1).replace("<one line>", "done")
        completed = self.run_shell(complete_cmd)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        attempt = self.board.get_intent(decided["intent_key"])["attempts"][0]
        self.assertEqual(attempt["state"], "succeeded")
        self.assertEqual(attempt["events"][-1]["evidence"]["via"], "cli")
        names = [a["name"] for a in self.board.get_task(self.task)["artifacts"]]
        self.assertIn("normalized.csv", names)

    def test_reporting_failure_marks_the_attempt_failed_and_does_not_release_waiting_steps(self):
        decided, prompt = self.dispatch()
        complete_cmd = re.search(r"2\. Report the result: (.+)", prompt).group(1)
        complete_cmd = complete_cmd.replace("--outcome succeeded", "--outcome failed").replace("<one line>", "blocked")
        self.assertEqual(self.run_shell(complete_cmd).returncode, 0)
        self.assertEqual(self.board.get_intent(decided["intent_key"])["attempts"][0]["state"], "failed")

    def test_export_refuses_to_overwrite_and_never_writes_outside_the_destination(self):
        folder = self.tmp / "out"
        first = self.board.export_artifact(self.source["artifact_id"], 1, folder)
        self.assertEqual(Path(first["path"]).parent, folder)
        from agent_handoff.errors import InvalidInput
        with self.assertRaises(InvalidInput):
            self.board.export_artifact(self.source["artifact_id"], 1, folder)

    def test_identical_contents_under_two_names_are_exported_under_their_own_names(self):
        twin = self.tmp / "twin.csv"
        twin.write_text("item,count\nrice,10\nbeans,\n", encoding="utf-8")
        other = self.board.add_artifact(self.task, twin, "data_file", name="table-normalized.csv")
        folder = self.tmp / "both"
        a = self.board.export_artifact(self.source["artifact_id"], 1, folder)
        b = self.board.export_artifact(other["artifact_id"], 1, folder)
        self.assertEqual({Path(a["path"]).name, Path(b["path"]).name}, {"table.csv", "table-normalized.csv"})
        self.assertEqual(a["sha256"], b["sha256"])

    def test_prompt_includes_prior_decisions_in_revision_order_and_stays_deterministic(self):
        self.board.record_decision(self.task, "keep column names lowercase")
        self.board.record_decision(self.task, "do not invent missing counts")
        decided = self.board.decide_and_dispatch(
            self.task, self.step, "export as UTF-8 CSV",
            {"adapter": "fake", "session_ref": "agent-1"}, event_id="click-prior",
        )
        attempt = self.board.get_intent(decided["intent_key"])["attempts"][0]
        builder = ContextPrompt(self.board)
        prompt = builder(attempt)

        header = "Earlier decisions on this card:"
        rev1 = "- revision 1: keep column names lowercase"
        rev2 = "- revision 2: do not invent missing counts"
        current = "Decision from the user (revision 3): export as UTF-8 CSV"
        self.assertIn(header, prompt)
        self.assertIn(rev1, prompt)
        self.assertIn(rev2, prompt)
        self.assertIn(current, prompt)
        self.assertLess(prompt.index(header), prompt.index(rev1))
        self.assertLess(prompt.index(rev1), prompt.index(rev2))
        self.assertLess(prompt.index(rev2), prompt.index(current))
        self.assertNotIn("- revision 3:", prompt)

        # Adding a newer decision later must never alter the prompt rebuilt for this attempt.
        self.board.record_decision(self.task, "later decision after dispatch")
        rebuilt = builder(attempt)
        self.assertEqual(rebuilt, prompt)
        self.assertNotIn("later decision after dispatch", rebuilt)

    def test_prompt_with_no_decision_revision_has_no_earlier_decisions_block(self):
        self.board.record_decision(self.task, "saved earlier on card")
        submitted = self.board.submit_intent(
            self.task, self.step, {"adapter": "fake", "session_ref": "agent-1"}, decision_revision=None,
        )
        attempt = self.board.get_intent(submitted["intent_key"])["attempts"][0]
        prompt = ContextPrompt(self.board)(attempt)
        self.assertNotIn("Earlier decisions on this card:", prompt)
        self.assertNotIn("Decision from the user", prompt)

    def test_prompt_truncates_long_prior_decision_history_deterministically(self):
        for i in range(1, 13):
            self.board.record_decision(self.task, f"decision-{i:02d} " + ("x" * 500))
        decided = self.board.decide_and_dispatch(
            self.task, self.step, "final instruction",
            {"adapter": "fake", "session_ref": "agent-1"}, event_id="click-long",
        )
        attempt = self.board.get_intent(decided["intent_key"])["attempts"][0]
        builder = ContextPrompt(self.board)
        prompt_a = builder(attempt)
        prompt_b = builder(attempt)
        self.assertEqual(prompt_a, prompt_b)

        start = prompt_a.index("Earlier decisions on this card:")
        end = prompt_a.index("Decision from the user (revision 13):")
        section = prompt_a[start:end].rstrip("\n")
        self.assertLessEqual(len(section), 4000)
        self.assertIn("truncated", section.lower())
        self.assertIn("- revision 12:", section)
        self.assertNotIn("- revision 1:", section)
        revisions = [int(m) for m in re.findall(r"^- revision (\d+):", section, flags=re.MULTILINE)]
        self.assertEqual(revisions, sorted(revisions))
        self.assertLessEqual(len(revisions), 10)

    def test_prompt_truncates_single_oversized_prior_decision_under_cap(self):
        self.board.record_decision(self.task, "huge " + ("y" * 5000))
        decided = self.board.decide_and_dispatch(
            self.task, self.step, "short current",
            {"adapter": "fake", "session_ref": "agent-1"}, event_id="click-huge",
        )
        attempt = self.board.get_intent(decided["intent_key"])["attempts"][0]
        prompt = ContextPrompt(self.board)(attempt)
        start = prompt.index("Earlier decisions on this card:")
        end = prompt.index("Decision from the user (revision 2):")
        section = prompt[start:end].rstrip("\n")
        self.assertLessEqual(len(section), 4000)
        self.assertIn("truncated", section.lower())
        self.assertIn("- revision 1: huge ", section)
        self.assertTrue(section.endswith("..."))


class CliDispatchCommandsTest(TempDirTestCase):
    def run_cli(self, *args):
        return subprocess.run(
            ["python3", "-m", "agent_handoff", "--home", str(self.home), *args],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)),
        )

    def ok(self, *args):
        done = self.run_cli(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["result"]

    def test_decision_intent_and_attempt_commands_work_together(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.ok("task", "create", "--repo", str(repo), "--title", "t")["task_id"]
        step = self.ok("step", "add", "--task", task, "--title", "s", "--role", "implementer")["step_id"]
        decision = self.ok("decision", "add", "--task", task, "--text", "keep empty")
        self.assertEqual(decision["revision"], 1)
        submitted = self.ok(
            "intent", "submit", "--task", task, "--step", step, "--adapter", "orca-terminal", "--session", "term-x",
            "--expect", "agent=claude", "--expect", "host=local", "--decision-revision", "1", "--event-id", "e1",
        )
        again = self.ok(
            "intent", "submit", "--task", task, "--step", step, "--adapter", "orca-terminal", "--session", "term-x",
            "--expect", "host=local", "--expect", "agent=claude", "--decision-revision", "1", "--event-id", "e1",
        )
        self.assertEqual(submitted, again)
        shown = self.ok("intent", "show", "--key", submitted["intent_key"])
        self.assertEqual(shown["attempts"][0]["target"]["expect"], {"agent": "claude", "host": "local"})
        attempt_id = shown["attempts"][0]["attempt_id"]
        self.assertEqual(self.ok("attempt", "show", "--attempt", attempt_id)["state"], "queued")

    def test_bad_pairs_and_inputs_are_rejected_with_exit_code_2(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.ok("task", "create", "--repo", str(repo), "--title", "t")["task_id"]
        step = self.ok("step", "add", "--task", task, "--title", "s", "--role", "implementer")["step_id"]
        base = ["intent", "submit", "--task", task, "--step", step, "--adapter", "orca-terminal", "--session", "x"]
        self.assertEqual(self.run_cli(*base, "--expect", "novalue").returncode, 2)
        self.assertEqual(self.run_cli(*base, "--input", "garbage").returncode, 2)

    def test_step_done_and_decision_add_with_step_cli_round_trip(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.ok("task", "create", "--repo", str(repo), "--title", "user step cli")["task_id"]
        impl_step = self.ok("step", "add", "--task", task, "--title", "code", "--role", "implementer")["step_id"]
        user_step_a = self.ok("step", "add", "--task", task, "--title", "review a", "--role", "user")["step_id"]
        user_step_b = self.ok("step", "add", "--task", task, "--title", "review b", "--role", "user")["step_id"]

        # Rejecting non-user step with exit code 2.
        self.assertEqual(self.run_cli("step", "done", "--task", task, "--step", impl_step).returncode, 2)
        self.assertEqual(
            self.run_cli("decision", "add", "--task", task, "--text", "nope", "--step", impl_step).returncode, 2
        )

        # Marking a user step done directly is idempotent.
        done = self.ok(
            "step", "done", "--task", task, "--step", user_step_a, "--note", "verified", "--by", "alice", "--event-id", "sd1",
        )
        again = self.ok(
            "step", "done", "--task", task, "--step", user_step_a, "--note", "verified", "--by", "alice", "--event-id", "sd1",
        )
        self.assertEqual(done, again)
        self.assertEqual(done["step_id"], user_step_a)
        self.assertEqual(done["done"]["note"], "verified")
        self.assertEqual(done["done"]["by"], "alice")

        # Recording a decision bound to a user step completes that step too.
        decided = self.ok("decision", "add", "--task", task, "--text", "ship option b", "--step", user_step_b)
        self.assertEqual(decided["revision"], 1)
        board = Board(self.home)
        self.addCleanup(board.close)
        self.assertEqual(board.step_done(user_step_a)["note"], "verified")
        self.assertEqual(board.step_done(user_step_b)["decision_revision"], 1)
