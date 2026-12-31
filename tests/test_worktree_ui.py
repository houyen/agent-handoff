import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"

STATE_TEXTS = [
    "Working copy in use: ",
    "Changes saved to the card. Working copy: ",
    "Working copy kept: ",
    "Working copy needs your attention: ",
    "Working copy removed after its changes were saved.",
]

FORBIDDEN = [r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\(", r"new\s+Function"]

# A tiny fake DOM, just enough for h(), renderWorktree() and removeWorktree().
HARNESS = r"""
'use strict';
class Node {}
class Element extends Node {
  constructor(tag) { super(); this.tagName = tag; this.children = []; this.attributes = {}; this.listeners = {};
    this.className = ''; this.type = ''; this.disabled = false; this._text = ''; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}
class Text extends Node { constructor(text) { super(); this.textContent = text; } }
const document = { createElement: (tag) => new Element(tag), createTextNode: (text) => new Text(text) };
const calls = [];
let currentId = 'T-9';
let nextError = null;
async function api(path, options) { calls.push(['api', path, options.method, options.body]);
  if (nextError) { const error = new Error(nextError.message); error.code = nextError.code; throw error; }
  return { state: 'removed' }; }
async function loadDetail(id, banner) { calls.push(['loadDetail', id, banner ?? null]); }
const live = (message) => { calls.push(['live', message]); };
__H__
__FUNCS__
function findByText(node, tag, text) { if (node.tagName === tag && node.textContent === text) return node;
  for (const child of node.children || []) { const hit = findByText(child, tag, text); if (hit) return hit; } return null; }
function find(node, tag) { if (node.tagName === tag) return node;
  for (const child of node.children || []) { const hit = find(child, tag); if (hit) return hit; } return null; }
function paragraphs(node, out = []) { if (node.tagName === 'p') out.push(node.textContent);
  for (const child of node.children || []) paragraphs(child, out); return out; }
(async () => {
  const result = { render: {}, remove: {} };
  const states = ['created', 'captured', 'kept', 'needs_attention', 'removed'];
  for (const state of states) {
    const node = renderWorktree({ attempt_id: 'AT-1', worktree: { state, name: '<b>wt-1</b>', branch: 'b', can_remove: false,
      diff_artifact_id: null, note: state === 'needs_attention' ? '<i>dirty files</i>' : null } });
    result.render[state] = { lines: paragraphs(node), button: Boolean(findByText(node, 'button', 'Remove working copy')) };
  }
  const based = renderWorktree({ attempt_id: 'AT-1', worktree: { state: 'created', name: 'wt', base: 'working_tree', can_remove: false } });
  const headed = renderWorktree({ attempt_id: 'AT-1', worktree: { state: 'created', name: 'wt', base: 'head', can_remove: false } });
  const gone = renderWorktree({ attempt_id: 'AT-1', worktree: { state: 'removed', name: 'wt', base: 'working_tree', can_remove: false } });
  const withDiffs = renderWorktree({ attempt_id: 'AT-1', worktree: { state: 'created', name: 'wt',
    base: 'head_with_diffs', diff_base_commit: 'abcd1234', can_remove: false } });
  result.render.base = { workingTree: paragraphs(based), head: paragraphs(headed), removed: paragraphs(gone),
    withDiffs: paragraphs(withDiffs) };
  const withButton = renderWorktree({ attempt_id: 'AT-1', worktree: { state: 'captured', name: 'wt', branch: 'b', can_remove: true, diff_artifact_id: 'AR-1', note: null } });
  const button = findByText(withButton, 'button', 'Remove working copy');
  result.render.button = { text: button.textContent, type: button.type };
  await button.listeners.click();
  result.remove.success = { calls: calls.splice(0), disabled: button.disabled };
  for (const code of ['worktree_changed', 'worktree_not_removable', 'boom']) {
    nextError = { code, message: `server says ${code}` };
    const target = new Element('button');
    await removeWorktree('AT-2', target);
    result.remove[code] = { calls: calls.splice(0), disabled: target.disabled };
  }
  process.stdout.write(JSON.stringify(result));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def extract(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


class WorktreeUiSourceTest(unittest.TestCase):
    """The worktree block on the card detail page, checked from the source text."""

    @classmethod
    def setUpClass(cls):
        cls.source = APP_JS.read_text(encoding="utf-8")

    def test_the_remove_endpoint_is_used(self):
        self.assertIn("/worktree/remove", self.source)
        self.assertIn("function renderWorktree(attempt)", self.source)
        self.assertIn("async function removeWorktree(attemptId, button)", self.source)

    def test_all_five_state_texts_are_present(self):
        for text in STATE_TEXTS:
            self.assertIn(text, self.source)

    def test_the_button_text_and_error_codes_are_present(self):
        self.assertIn("'Remove working copy'", self.source)
        self.assertIn("'worktree_changed'", self.source)
        self.assertIn("'worktree_not_removable'", self.source)
        self.assertIn("'Working copy removed'", self.source)

    def test_the_step_renders_the_block_after_the_session(self):
        session = self.source.index("if (latest.session) children.push(renderSession(latest));")
        worktree = self.source.index("if (latest.worktree) children.push(renderWorktree(latest));")
        self.assertLess(session, worktree)

    def test_forbidden_dom_apis_are_absent(self):
        for pattern in FORBIDDEN:
            self.assertIsNone(re.search(pattern, self.source), pattern)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class WorktreeUiBehaviourTest(unittest.TestCase):
    """Runs renderWorktree and removeWorktree against a tiny fake DOM in node."""

    @classmethod
    def setUpClass(cls):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "// Reading window.localStorage")
        funcs = extract(source, "function renderWorktree(attempt)", "async function resend(")
        script = HARNESS.replace("__H__", helper).replace("__FUNCS__", funcs)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.result = json.loads(done.stdout)

    def test_each_state_shows_its_text_and_server_strings_as_plain_text(self):
        render = self.result["render"]
        self.assertEqual(render["created"]["lines"], ["Working copy in use: <b>wt-1</b>"])
        self.assertEqual(render["captured"]["lines"], ["Changes saved to the card. Working copy: <b>wt-1</b>"])
        self.assertEqual(render["kept"]["lines"], ["Working copy kept: <b>wt-1</b>", "Kept: the board will not remove it."])
        self.assertEqual(render["needs_attention"]["lines"],
                         ["Working copy needs your attention: <b>wt-1</b>", "<i>dirty files</i>"])
        self.assertEqual(render["removed"]["lines"], ["Working copy removed after its changes were saved."])

    def test_the_remove_button_appears_only_when_removal_is_allowed(self):
        for state in ["created", "captured", "kept", "needs_attention", "removed"]:
            self.assertFalse(self.result["render"][state]["button"], state)
        self.assertEqual(self.result["render"]["button"], {"text": "Remove working copy", "type": "button"})

    def test_a_successful_removal_posts_reloads_and_announces(self):
        success = self.result["remove"]["success"]
        self.assertEqual(success["calls"], [
            ["api", "/api/attempts/AT-1/worktree/remove", "POST", "{}"],
            ["loadDetail", "T-9", None],
            ["live", "Working copy removed"],
        ])
        self.assertTrue(success["disabled"])

    def test_known_refusals_reload_with_the_server_message(self):
        for code in ["worktree_changed", "worktree_not_removable"]:
            outcome = self.result["remove"][code]
            self.assertEqual(outcome["calls"][-1], ["loadDetail", "T-9", f"server says {code}"])

    def test_other_errors_re_enable_the_button(self):
        outcome = self.result["remove"]["boom"]
        self.assertFalse(outcome["disabled"])
        self.assertEqual(outcome["calls"][1:], [["live", "Could not remove the working copy: server says boom"]])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class WorktreeBaseLineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "// Reading window.localStorage")
        funcs = extract(source, "function renderWorktree(attempt)", "async function resend(")
        script = HARNESS.replace("__H__", helper).replace("__FUNCS__", funcs)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.base = json.loads(done.stdout)["render"]["base"]

    def test_a_working_tree_start_is_said_on_the_card(self):
        self.assertIn("Started from the repository's uncommitted working state.", self.base["workingTree"])

    def test_a_head_start_says_nothing_extra(self):
        self.assertEqual(self.base["head"], ["Working copy in use: wt"])

    def test_a_diff_start_shows_the_commit_used_before_applying_the_diffs(self):
        self.assertIn("Diff inputs were applied on top of commit abcd1234.", self.base["withDiffs"])

    def test_a_removed_working_copy_does_not_repeat_it(self):
        self.assertEqual(self.base["removed"], ["Working copy removed after its changes were saved."])
