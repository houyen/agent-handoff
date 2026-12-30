import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"

HARNESS = r"""
'use strict';
__FUNCS__
const profile = { adapter: 'orca-orchestration', session_ref: 'agy', kind: 'profile', label: 'agy · antigravity', usable: true, note: '' };
const paused = { ...profile, usable: false, note: 'paused after hitting a usage limit' };
const fallback = { ...profile, name: 'agy', paused: true, note: 'paused: m1; this send will use m2' };
const tiered = { ...profile, tiers: true, quota: [
  { name: 'Gemini Models', weekly: 97, five_hour: 99, five_hour_resets: '2026-11-30T13:46:28+00:00' },
  { name: 'Claude and GPT models', weekly: 48, five_hour: 96 }] };
const blind = { ...profile, tiers: true, quota: [] };
const terminal = { adapter: 'orca-terminal', session_ref: 'term_1', label: 'codex · repo · x', agent: 'codex', worktree_label: 'repo', expect: { agent: 'codex' } };
process.stdout.write(JSON.stringify({
  profileText: targetOptionText(profile),
  pausedText: targetOptionText(paused),
  pausedDisabled: targetUnavailable(paused),
  usableDisabled: targetUnavailable(profile),
  fallbackText: targetOptionText(fallback),
  pausedNames: pausedTargets([profile, fallback, paused, terminal]).map((t) => t.name),
  quotaLines: quotaLines(tiered),
  blindLines: quotaLines(blind),
  plainLines: quotaLines(profile),
  tieredTarget: dispatchTarget(tiered, 'head', 'strong'),
  lockedTarget: dispatchTarget(tiered, 'head', 'auto', 'gemini'),
  plainLocked: dispatchTarget(profile, 'head', 'auto', 'gemini'),
  lockChoices: modelLockChoices({ ...tiered, models: ['gemini-4-neon-high', 'gemini-helium-low', 'claude-opus-5-5-high'] }).map((c) => c[0]),
  actual: modelChoiceText({ model_choice: null, actual_model: 'claude-sonnet-5-6' }),
  plainTarget: dispatchTarget(profile, 'head', 'strong'),
  tiers: TIER_CHOICES.map((c) => c[0]),
  choiceText: modelChoiceText({ model_choice: { model: 'm', reason: 'm: Gemini Models has 97% left' } }),
  noChoice: modelChoiceText({ model_choice: null }),
  terminalText: targetOptionText(terminal),
  terminalDisabled: targetUnavailable(terminal),
  profileTarget: dispatchTarget(profile, 'head'),
  terminalTarget: dispatchTarget(terminal, 'head'),
  writing: defaultIsolation('implementer'),
  reading: defaultIsolation('researcher'),
  none: defaultIsolation(undefined),
}));
"""


def extract(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


class TargetPickerSourceTest(unittest.TestCase):
    def test_the_picker_offers_the_three_worktree_modes_and_sends_no_path(self):
        source = APP_JS.read_text(encoding="utf-8")
        for mode in ("'head'", "'working_tree'", "'none'"):
            self.assertIn(mode, source)
        self.assertIn("decision-isolation", source)
        self.assertIn("/unblock", source)
        self.assertIn("decision-tier", source)
        self.assertNotRegex(source, r"isolated:")  # the browser never builds the target string itself
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\("):
            self.assertIsNone(re.search(pattern, source), pattern)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TargetPickerBehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = APP_JS.read_text(encoding="utf-8")
        funcs = extract(source, "function targetUnavailable(item)", "function renderDecision(")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.js"
            path.write_text(HARNESS.replace("__FUNCS__", funcs), encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_a_usable_profile_reads_as_an_agent_with_its_own_session(self):
        self.assertIn("agy · antigravity", self.out["profileText"])
        self.assertFalse(self.out["usableDisabled"])

    def test_a_paused_profile_is_shown_but_cannot_be_chosen_and_says_why(self):
        self.assertTrue(self.out["pausedDisabled"])
        self.assertIn("usage limit", self.out["pausedText"])

    def test_a_profile_running_on_its_fallback_model_says_so_in_the_list(self):
        self.assertIn("this send will use m2", self.out["fallbackText"])
        self.assertEqual(self.out["pausedNames"], ["agy"])

    def test_quota_is_shown_per_group_and_an_unreadable_one_says_so(self):
        lines = self.out["quotaLines"]
        self.assertIn("Gemini Models: week 97% · 5h 99%", lines[0])
        self.assertIn("Claude and GPT models: week 48% · 5h 96%", lines[1])
        self.assertIn("not readable", self.out["blindLines"][0])
        self.assertEqual(self.out["plainLines"], [])  # a profile without tiers has nothing to route by

    def test_a_send_can_be_locked_to_a_family_or_a_model(self):
        self.assertEqual(self.out["lockedTarget"]["model"], "gemini")
        self.assertNotIn("model", self.out["tieredTarget"])
        self.assertNotIn("model", self.out["plainLocked"])
        self.assertEqual(self.out["lockChoices"], ["", "gemini", "claude", "gemini-4-neon-high", "gemini-helium-low",
                                                   "claude-opus-5-5-high"])

    def test_the_model_that_really_ran_is_shown(self):
        self.assertEqual(self.out["actual"], "Ran on claude-sonnet-5-6")

    def test_a_tiered_profile_sends_its_tier_and_a_plain_one_does_not(self):
        self.assertEqual(self.out["tieredTarget"], {"adapter": "orca-orchestration", "session_ref": "agy", "isolation": "head", "tier": "strong"})
        self.assertNotIn("tier", self.out["plainTarget"])
        self.assertEqual(self.out["tiers"], ["auto", "strong", "balanced", "fast"])

    def test_the_card_says_which_model_ran_and_why(self):
        self.assertEqual(self.out["choiceText"], "Model: m: Gemini Models has 97% left")
        self.assertIsNone(self.out["noChoice"])

    def test_terminal_targets_look_and_behave_as_before(self):
        self.assertEqual(self.out["terminalText"], "codex · repo · x · codex · repo")
        self.assertFalse(self.out["terminalDisabled"])
        self.assertEqual(self.out["terminalTarget"], {"adapter": "orca-terminal", "session_ref": "term_1", "expect": {"agent": "codex"}})

    def test_a_profile_target_carries_the_worktree_mode_and_no_expect_or_path(self):
        self.assertEqual(self.out["profileTarget"], {"adapter": "orca-orchestration", "session_ref": "agy", "isolation": "head"})

    def test_writing_roles_default_to_their_own_worktree_and_others_to_the_shared_checkout(self):
        self.assertEqual((self.out["writing"], self.out["reading"], self.out["none"]), ("head", "none", "none"))


if __name__ == "__main__":
    unittest.main()
