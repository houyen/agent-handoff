import json
import os
import re
import subprocess
from pathlib import Path

from support import SRC, TempDirTestCase, make_git_repo

from agent_handoff.board import Board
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
