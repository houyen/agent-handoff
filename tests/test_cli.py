import json
import os
import subprocess
import sys

from support import SRC, TempDirTestCase, make_git_repo


class CliTest(TempDirTestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        # No -I here: isolated mode would ignore PYTHONPATH, which is how the package is found.
        return subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), *args],
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=str(SRC)),
        )

    def ok(self, *args: str) -> dict:
        completed = self.run_cli(*args)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        return payload["result"]

    def test_task_to_artifact_flow_through_the_command_line(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "table.csv"
        csv.write_text("a,b\n1,2\n", encoding="utf-8")

        task = self.ok("task", "create", "--repo", str(repo), "--title", "extract table", "--event-id", "e1")
        again = self.ok("task", "create", "--repo", str(repo), "--title", "extract table", "--event-id", "e1")
        self.assertEqual(task, again)

        self.ok("step", "add", "--task", task["task_id"], "--title", "extract", "--role", "implementer")
        self.ok("task", "bind", "--task", task["task_id"], "--adapter", "orca", "--session", "pane-1")
        added = self.ok("artifact", "add", "--task", task["task_id"], "--file", str(csv), "--kind", "data_file")
        opened = self.ok("artifact", "open", "--artifact", added["artifact_id"])
        self.assertEqual(opened["sha256"], added["sha256"])

        shown = self.ok("task", "show", "--task", task["task_id"])
        self.assertEqual(shown["steps"][0]["role"], "implementer")
        self.assertEqual(shown["sessions"], [{"adapter": "orca", "session_ref": "pane-1"}])
        self.assertEqual(shown["artifacts"][0]["latest_version"], 1)

    def test_errors_are_json_on_stderr_with_exit_code_2(self):
        completed = self.run_cli("task", "show", "--task", "T-404")
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, "")
        error = json.loads(completed.stderr)["error"]
        self.assertEqual(error["code"], "not_found")

    def test_bad_acceptance_syntax_is_rejected(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.ok("task", "create", "--repo", str(repo), "--title", "t")
        completed = self.run_cli(
            "step", "add", "--task", task["task_id"], "--title", "s", "--role", "verifier", "--accept", "no check"
        )
        self.assertEqual(completed.returncode, 2)
