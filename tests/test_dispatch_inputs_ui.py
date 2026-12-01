import re
import shutil
import subprocess
import unittest

from test_kanban_round2_ui import DOM, WEB, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DispatchInputsUiTest(unittest.TestCase):
    def run_node(self, assertions):
        code = (
            extract("function h(tag", "// Reading window.localStorage")
            + extract("function eventId()", "async function api(")
            + extract("function syncSelectTitle(", "$('repo').addEventListener")
            + extract("function targetUnavailable(item)", "function renderComments(")
        )
        prelude = r"""
const origCreate = document.createElement;
document.createElement = (tag) => {
  const el = origCreate(tag);
  if (tag === 'textarea' || tag === 'select' || tag === 'input') el.value = '';
  if (tag === 'input') el.checked = false;
  if (tag === 'button' || tag === 'input' || tag === 'select' || tag === 'textarea' || tag === 'option') el.disabled = false;
  el.hidden = false;
  return el;
};
const drafts = new Map();
const selections = new Map();
const pending = new Map();
let targets = [];
let currentId = 'T-1';
const read = () => '';
const write = () => {};
const liveMessages = [];
const live = (msg) => { liveMessages.push(msg); };
const calls = [];
let detailReloads = 0;
let boardRefreshes = 0;
async function api(path, options) {
  calls.push({ path, method: options.method, body: JSON.parse(options.body) });
  return {};
}
async function loadDetail() { detailReloads += 1; }
function refreshBoard() { boardRefreshes += 1; }
const findAll = (node, predicate, out = []) => {
  if (predicate(node)) out.push(node);
  for (const child of node.children || []) findAll(child, predicate, out);
  return out;
};
"""
        result = subprocess.run(
            ["node", "-"],
            input=DOM + prelude + code + assertions,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_defaults_role_switching_hostile_names_and_overrides(self):
        self.run_node(r"""
targets = [{ adapter: 'fake', session_ref: 'agent-1', label: 'agent-1', agent: 'codex', worktree_label: 'repo', expect: { agent: 'codex' } }];
const hostileName = '<img src=x onerror=alert(1)>.md';
const data = {
  task: { task_id: 'T-1', revision: 3 },
  steps: [
    { step_id: 'T-1.S1', position: 1, title: 'Implement', role: 'implementer' },
    { step_id: 'T-1.S2', position: 2, title: 'Verify', role: 'verifier' },
  ],
  artifacts: [
    { artifact_id: 'A-1', name: hostileName, kind: 'plan', latest_version: 2 },
    { artifact_id: 'A-2', name: 'notes.md', kind: 'research_note', latest_version: 1 },
    { artifact_id: 'A-3', name: 'table.csv', kind: 'data_file', latest_version: 3 },
    { artifact_id: 'A-4', name: 'AT-1.diff', kind: 'diff', latest_version: 1 },
    { artifact_id: 'A-5', name: 'verdict.md', kind: 'verdict', latest_version: 1 },
    { artifact_id: 'A-6', name: 'changelog.md', kind: 'doc_update', latest_version: 1 },
  ],
};
const section = renderDecision(data, { available: true });
const group = find(section, (node) => byClass(node, 'decision-inputs'));
assert.ok(group, 'expected decision-inputs fieldset');
const legend = find(group, (node) => node.tagName === 'legend');
assert.equal(legend.textContent, 'Inputs for this send');

const labels = findAll(group, (node) => node.tagName === 'label');
assert.equal(labels.length, 6);
assert.equal(labels[0].textContent, `${hostileName} · plan · v2`);
assert.equal(find(labels[0], (node) => node.tagName === 'img'), undefined);

const boxes = findAll(group, (node) => node.tagName === 'input' && node.attrs?.type === 'checkbox');
assert.deepEqual(boxes.map((b) => b.checked), [true, true, true, false, false, false]);

// Switching to verifier auto-checks diff while keeping other defaults intact.
const stepSelect = find(section, (node) => node.attrs?.id === 'decision-step');
stepSelect.value = 'T-1.S2';
stepSelect.listeners.change();
assert.deepEqual(boxes.map((b) => b.checked), [true, true, true, true, false, false]);

// Switching back to implementer unchecks diff again since it was not manually overridden.
stepSelect.value = 'T-1.S1';
stepSelect.listeners.change();
assert.deepEqual(boxes.map((b) => b.checked), [true, true, true, false, false, false]);

// Manual override persists across step changes and re-renders.
boxes[0].checked = false;
boxes[0].listeners.change();
boxes[3].checked = true;
boxes[3].listeners.change();
stepSelect.value = 'T-1.S2';
stepSelect.listeners.change();
assert.deepEqual(boxes.map((b) => b.checked), [false, true, true, true, false, false]);

const rerendered = renderDecision(data, { available: true });
const rerenderedBoxes = findAll(rerendered, (node) => node.tagName === 'input' && node.attrs?.type === 'checkbox');
assert.deepEqual(rerenderedBoxes.map((b) => b.checked), [false, true, true, true, false, false]);
""")

    def test_submit_sends_checked_inputs_only_on_dispatch_and_updates_event_id(self):
        self.run_node(r"""
(async () => {
  targets = [{ adapter: 'fake', session_ref: 'agent-1', label: 'agent-1', agent: 'codex', worktree_label: 'repo', expect: { agent: 'codex' } }];
  const data = {
    task: { task_id: 'T-2', revision: 5 },
    steps: [{ step_id: 'T-2.S1', position: 1, title: 'Implement', role: 'implementer' }],
    artifacts: [
      { artifact_id: 'A-1', name: 'plan.md', kind: 'plan', latest_version: 2 },
      { artifact_id: 'A-2', name: 'AT-1.diff', kind: 'diff', latest_version: 1 },
    ],
  };
  const section = renderDecision(data, { available: true });
  const textarea = find(section, (node) => node.attrs?.id === 'decision-text');
  const stepSelect = find(section, (node) => node.attrs?.id === 'decision-step');
  const targetSelect = find(section, (node) => node.attrs?.id === 'decision-target');
  const buttons = findAll(section, (node) => node.tagName === 'button');
  const saveBtn = buttons.find((b) => b.textContent === 'Save only');
  const sendBtn = buttons.find((b) => b.textContent === 'Save and send');
  const boxes = findAll(section, (node) => node.tagName === 'input' && node.attrs?.type === 'checkbox');

  textarea.value = 'proceed with plan';
  textarea.listeners.input();
  stepSelect.value = 'T-2.S1';
  stepSelect.listeners.change();
  targetSelect.value = '0';
  targetSelect.listeners.change();

  // Save only must POST to /decisions and must not include inputs.
  await saveBtn.listeners.click();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/tasks/T-2/decisions');
  assert.equal('inputs' in calls[0].body, false);

  // Save and send must POST checked inputs to /dispatch.
  await sendBtn.listeners.click();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].path, '/api/tasks/T-2/dispatch');
  assert.deepEqual(calls[1].body.inputs, [{ artifact_id: 'A-1', version: 2 }]);
  const firstEventId = calls[1].body.event_id;

  // Unchecking all inputs sends inputs: [] with a distinct event_id.
  boxes[0].checked = false;
  boxes[0].listeners.change();
  await sendBtn.listeners.click();
  assert.equal(calls.length, 3);
  assert.equal(calls[2].path, '/api/tasks/T-2/dispatch');
  assert.deepEqual(calls[2].body.inputs, []);
  assert.notEqual(calls[2].body.event_id, firstEventId);

  // Changing inputs after a failed send must produce a new actionId (not reuse the stale one).
  const key = 'decision:T-2:true';
  const idA = actionId(key, { text: 'go', inputs: [{ artifact_id: 'A-1', version: 2 }] });
  const idASame = actionId(key, { text: 'go', inputs: [{ artifact_id: 'A-1', version: 2 }] });
  const idB = actionId(key, { text: 'go', inputs: [] });
  assert.equal(idA, idASame);
  assert.notEqual(idA, idB);
})().catch((err) => { console.error(err); process.exit(1); });
""")

    def test_empty_artifact_list_omits_inputs_fieldset(self):
        self.run_node(r"""
targets = [];
const section = renderDecision({
  task: { task_id: 'T-3', revision: 1 },
  steps: [{ step_id: 'T-3.S1', position: 1, title: 'Plan', role: 'planner' }],
  artifacts: [],
}, { available: false, note: 'no targets' });
assert.equal(find(section, (node) => byClass(node, 'decision-inputs')), undefined);
""")


class DispatchInputsSourceTest(unittest.TestCase):
    def test_app_js_uses_no_unsafe_dom_sinks(self):
        source = (WEB / "app.js").read_text(encoding="utf-8")
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\("):
            self.assertIsNone(re.search(pattern, source), pattern)


if __name__ == "__main__":
    unittest.main()
