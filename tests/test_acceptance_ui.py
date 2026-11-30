import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"

HARNESS = r"""
'use strict';
__FUNC__
const cases = {
  passed: acceptanceLine({ text: 'tests', check: 'machine', run: ['x'] }, { status: 'passed', exit: 0 }),
  failed: acceptanceLine({ text: 'tests', check: 'machine', run: ['x'] }, { status: 'failed', exit: 2 }),
  timedOut: acceptanceLine({ text: 'tests', check: 'machine', run: ['x'] }, { status: 'failed', exit: 124, timed_out: true }),
  pending: acceptanceLine({ text: 'tests', check: 'machine', run: ['x'] }, { status: 'pending' }),
  waiting: acceptanceLine({ text: 'tests', check: 'machine', run: ['x'] }, undefined),
  human: acceptanceLine({ text: 'read it', check: 'human' }, { status: 'human' }),
  humanNoData: acceptanceLine({ text: 'read it', check: 'human' }, undefined),
  unchecked: acceptanceLine({ text: 'no secrets', check: 'machine' }, undefined),
};
process.stdout.write(JSON.stringify(cases));
"""


def extract_function(source: str, signature: str) -> str:
    begin = source.index(signature)
    return source[begin:source.index("\n}\n", begin) + 3]


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class AcceptanceLineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        function = extract_function(APP_JS.read_text(encoding="utf-8"), "function acceptanceLine(item, check)")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.js"
            path.write_text(HARNESS.replace("__FUNC__", function), encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_a_machine_criterion_shows_what_the_program_found(self):
        self.assertEqual(self.out["passed"]["status"], "passed")
        self.assertIn("Passed", self.out["passed"]["detail"])
        self.assertIn("exit 2", self.out["failed"]["detail"])
        self.assertIn("timed out", self.out["timedOut"]["detail"])
        self.assertIn("Checking", self.out["pending"]["detail"])

    def test_a_criterion_with_a_command_that_has_not_run_says_when_it_will(self):
        self.assertEqual(self.out["waiting"]["status"], "waiting")
        self.assertIn("after the attempt succeeds", self.out["waiting"]["detail"])

    def test_a_human_criterion_is_never_shown_as_checked_and_a_machine_one_without_a_command_says_so(self):
        for key in ("human", "humanNoData"):
            self.assertEqual(self.out[key]["status"], "human")
            self.assertNotIn("Passed", self.out[key]["detail"])
        self.assertEqual(self.out["unchecked"]["status"], "unchecked")
        self.assertIn("Not checked by the program", self.out["unchecked"]["detail"])

    def test_the_step_no_longer_puts_a_tick_in_front_of_every_criterion(self):
        source = APP_JS.read_text(encoding="utf-8")
        self.assertNotIn("item.check ? '✓ '", source)
        self.assertIn("acceptanceLine(item,", source)


if __name__ == "__main__":
    unittest.main()
