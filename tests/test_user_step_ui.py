import re
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, WEB, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class UserStepUiTest(unittest.TestCase):
    def run_node(self, assertions):
        code = (
            extract("function h(tag", "// Reading window.localStorage")
            + extract("const statusIcons =", "const liveTimers =")
            + extract("function eventId()", "async function api(")
            + extract("function syncSelectTitle(", "$('repo').addEventListener")
            + extract("function attemptStatus(", "function reasonList(")
            + extract("function failedCheckOutput", "function closeSessionControls")
            + extract("function renderStep", "function renderStalled")
            + extract("function acceptanceLine", "function modelChoiceText")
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
let nextApiError = null;
let detailReloads = 0;
let boardRefreshes = 0;
async function api(path, options) {
  calls.push({ path, method: options.method, body: JSON.parse(options.body) });
  if (nextApiError) throw nextApiError;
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

    def test_user_step_renders_mark_done_and_done_states_safely(self):
        self.run_node(r"""
(async () => {
  currentId = 'T-7';
  const pendingStep = renderStep({ step_id: 'T-7.S2', position: 2, title: 'Approve', role: 'user', done: null });
  const badge = find(pendingStep, (node) => byClass(node, 'status-badge'));
  assert.match(badge.textContent, /Waiting for you/);
  const markBtn = find(pendingStep, (node) => node.tagName === 'button' && node.textContent === 'Mark done');
  assert.ok(markBtn, 'expected Mark done button for uncompleted user step');

  await markBtn.listeners.click();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/tasks/T-7/steps/T-7.S2/done');
  assert.equal(calls[0].method, 'POST');
  assert.ok(calls[0].body.event_id);
  assert.equal(liveMessages.at(-1), 'Step marked done');
  assert.equal(detailReloads, 1);
  assert.equal(boardRefreshes, 1);

  // If the POST fails, the button must re-enable and retry with the same event_id.
  nextApiError = Object.assign(new Error('network error'), { status: 500 });
  const retryStep = renderStep({ step_id: 'T-7.S3', position: 3, title: 'Sign off', role: 'user', done: null });
  const retryBtn = find(retryStep, (node) => node.tagName === 'button' && node.textContent === 'Mark done');
  await retryBtn.listeners.click();
  assert.equal(retryBtn.disabled, false);
  const failedEventId = calls.at(-1).body.event_id;
  nextApiError = null;
  await retryBtn.listeners.click();
  assert.equal(calls.at(-1).body.event_id, failedEventId);

  // Completed user step shows Done badge, safe text note/revision, and no Mark done button.
  const hostile = '<img src=x onerror=alert(1)>';
  const doneStep = renderStep({
    step_id: 'T-7.S2',
    position: 2,
    title: 'Approve',
    role: 'user',
    done: { at: '2026-12-01T00:00:00+00:00', by: 'user', decision_revision: 3, note: hostile },
  });
  const doneBadge = find(doneStep, (node) => byClass(node, 'status-badge'));
  assert.match(doneBadge.textContent, /Done/);
  assert.equal(find(doneStep, (node) => node.tagName === 'button' && node.textContent === 'Mark done'), undefined);
  const noteNode = find(doneStep, (node) => byClass(node, 'user-step-done-note'));
  assert.ok(noteNode, 'expected done note');
  assert.equal(noteNode.textContent, `Decision revision 3 · ${hostile}`);
  assert.equal(find(doneStep, (node) => node.tagName === 'img'), undefined);
})().catch((err) => { console.error(err); process.exit(1); });
""")

    def test_decision_composer_disables_send_for_user_step_and_passes_step_id_on_save_only(self):
        self.run_node(r"""
(async () => {
  targets = [{ kind: 'profile', adapter: 'orca-orchestration', session_ref: 'agent-1', label: 'agent-1' }];
  const data = {
    task: { task_id: 'T-9', revision: 4 },
    steps: [
      { step_id: 'T-9.S1', position: 1, title: 'Implement', role: 'implementer' },
      { step_id: 'T-9.S2', position: 2, title: 'Review decision', role: 'user' },
    ],
    artifacts: [{ artifact_id: 'A-1', name: 'plan.md', kind: 'plan', latest_version: 1 }],
  };
  const section = renderDecision(data, { available: true });
  const textarea = find(section, (node) => node.attrs?.id === 'decision-text');
  const stepSelect = find(section, (node) => node.attrs?.id === 'decision-step');
  const targetSelect = find(section, (node) => node.attrs?.id === 'decision-target');
  const buttons = findAll(section, (node) => node.tagName === 'button');
  const saveBtn = buttons.find((b) => b.textContent === 'Save only');
  const sendBtn = buttons.find((b) => b.textContent === 'Save and send');

  textarea.value = 'approve option A';
  textarea.listeners.input();
  targetSelect.value = '0';
  targetSelect.listeners.change();

  // Agent step enables both buttons.
  stepSelect.value = 'T-9.S1';
  stepSelect.listeners.change();
  assert.equal(saveBtn.disabled, false);
  assert.equal(sendBtn.disabled, false);

  // User step disables Save and send while keeping Save only enabled.
  stepSelect.value = 'T-9.S2';
  stepSelect.listeners.change();
  assert.equal(saveBtn.disabled, false);
  assert.equal(sendBtn.disabled, true);

  // Clicking Save only POSTs to /decisions with step_id and without inputs or target.
  await saveBtn.listeners.click();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/tasks/T-9/decisions');
  assert.equal(calls[0].body.step_id, 'T-9.S2');
  assert.equal('inputs' in calls[0].body, false);
  assert.equal('target' in calls[0].body, false);

  // Even if Save only fails on a user step, Save and send stays disabled.
  nextApiError = Object.assign(new Error('temporary error'), { status: 500 });
  textarea.value = 'retry decision';
  textarea.listeners.input();
  await saveBtn.listeners.click();
  assert.equal(saveBtn.disabled, false);
  assert.equal(sendBtn.disabled, true);
  nextApiError = null;

  // Switching back to an agent step re-enables Save and send.
  stepSelect.value = 'T-9.S1';
  stepSelect.listeners.change();
  assert.equal(sendBtn.disabled, false);
})().catch((err) => { console.error(err); process.exit(1); });
""")


class UserStepSourceTest(unittest.TestCase):
    def test_app_js_uses_no_unsafe_dom_sinks(self):
        source = (WEB / "app.js").read_text(encoding="utf-8")
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\("):
            self.assertIsNone(re.search(pattern, source), pattern)


if __name__ == "__main__":
    unittest.main()
