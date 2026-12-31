import re
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, WEB, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class StepEditUiTest(unittest.TestCase):
    def run_node(self, assertions):
        code = (
            extract("function h(tag", "// Reading window.localStorage")
            + extract("const statusIcons =", "const liveTimers =")
            + extract("function eventId()", "async function api(")
            + extract("function syncSelectTitle(", "$('repo').addEventListener")
            + extract("function reasonStatus(", "async function openDetail")
            + extract("function drawerDisclosure", "function renderStalled")
            + extract("function targetUnavailable(item)", "function renderComments(")
            + extract("function setFieldError(", "function formErrorField(")
        )
        prelude = r"""
const create = document.createElement;
document.createElement = (tag) => {
  const node = create(tag);
  node.hidden = false;
  if (['input', 'select', 'textarea'].includes(tag)) node.value = '';
  if (['button', 'input', 'select', 'textarea', 'fieldset'].includes(tag)) node.disabled = false;
  return node;
};
const calls = [], messages = [], reloads = [];
const pending = new Map(), drafts = new Map(), selections = new Map();
const currentId = 'T-1', targets = [];
const read = () => '', write = () => {};
let nextError;
const live = (message) => { messages.push(message); };
async function api(path, options) {
  calls.push({ path, method: options.method, body: JSON.parse(options.body) });
  if (nextError) throw nextError;
  return { task_revision: 2 };
}
async function loadDetail(id) { reloads.push(id); }
function refreshBoard() { reloads.push('board'); }
const renderAddStep = () => null, renderComments = () => null;
$('detail-content').contains = () => false;
document.activeElement = $('detail-close');
const all = (node, match) => node.hidden ? [] :
  [...(match(node) ? [node] : []), ...(node.children || []).flatMap((child) => all(child, match))];
const buttons = (node) => all(node, (item) => item.tagName === 'button');
const button = (node, label) => {
  const matches = buttons(node).filter((item) => item.textContent === label);
  assert.equal(matches.length, 1, 'button: ' + label);
  return matches[0];
};
const click = (node, label) => button(node, label).listeners.click();
const input = (node) => all(node, (item) => item.tagName === 'input')[0];
const submit = (node, label = 'Save') => {
  const form = all(node, (item) => item.tagName === 'form')[0];
  return form.listeners.submit({ preventDefault() {}, submitter: button(form, label) });
};
const step = (edit, extras = {}) => ({
  step_id: 'T-1.S2', position: 2, title: 'Review draft', role: 'implementer', edit, ...extras,
});
const full = { full: true, remove: 'delete', up: true, down: true };
const titleOnly = { full: false, remove: 'void', up: false, down: false };
const dataFor = (steps = []) => ({
  task: { task_id: currentId, revision: 1, title: 'Original', status: 'ready' },
  steps, artifacts: [], comments: [],
});
const assertPost = (path, fields) => {
  const { path: actualPath, method, body: { event_id, ...payload } } = calls.at(-1);
  assert.equal(actualPath, '/api/tasks/T-1/' + path);
  assert.equal(method, 'POST');
  assert.ok(event_id);
  assert.deepEqual(payload, fields);
  return event_id;
};
"""
        result = subprocess.run(
            ["node", "-"], input=DOM + prelude + code + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_menu_uses_server_capabilities_and_keyboard_controls(self):
        self.run_node(r"""
for (const [capabilities, expected] of [
  [full, ['Edit details', 'Move up', 'Move down', 'Remove']],
  [titleOnly, ['Edit details', 'Remove']],
  [{ full: false, remove: null, up: false, down: false }, ['Edit details']],
  [undefined, []],
]) {
  const row = renderStep(step(capabilities));
  assert.deepEqual(buttons(row).map((item) => item.textContent), expected.length ? ['Edit'] : []);
  if (!expected.length) continue;
  const toggle = button(row, 'Edit');
  assert.equal(toggle.attrs['aria-expanded'], 'false');
  toggle.listeners.click();
  assert.equal(toggle.attrs['aria-expanded'], 'true');
  assert.deepEqual(buttons(row).filter((item) => item !== toggle).map((item) => item.textContent), expected);
  if (capabilities === full) {
    assert.equal(button(row, 'Move up').attrs['aria-label'], 'Move step 2 up');
    assert.equal(button(row, 'Move down').attrs['aria-label'], 'Move step 2 down');
  }
  buttons(row).find((item) => item !== toggle && item.textContent === 'Edit details').listeners.click();
  assert.equal(document.activeElement, input(row));
  assert.equal(input(row).value, 'Review draft');
  assert.equal(all(row, (item) => item.tagName === 'textarea').length, 0);
  const roles = all(row, (item) => item.tagName === 'option').map((item) => item.attrs.value);
  assert.deepEqual(roles, capabilities.full ? ['planner', 'researcher', 'implementer', 'verifier', 'recorder', 'user'] : []);
  click(row, 'Cancel');
  assert.equal(input(row), undefined);
}
""")

    def test_updates_post_only_changes_and_preserve_form_after_error(self):
        self.run_node(r"""
(async () => {
  const row = renderStep(step(full));
  drawerRefresh = { editors: new Set() };
  const toggle = button(row, 'Edit');
  toggle.listeners.click();
  buttons(row).find((item) => item !== toggle && item.textContent === 'Edit details').listeners.click();
  await submit(row);
  assert.equal(calls.length, 0);
  assert.equal(drawerRefresh.editors.size, 0);
  click(row, 'Edit details');
  all(row, (item) => item.tagName === 'select')[0].value = 'verifier';
  nextError = new Error('Server rejected this edit');
  await submit(row);
  const eventId = assertPost('steps/T-1.S2/update', { role: 'verifier' });
  assert.match(messages.at(-1), /Server rejected this edit/);
  assert.equal(input(row).value, 'Review draft');
  assert.equal(button(row, 'Save').disabled, false);
  assert.equal(drawerBusy(drawerRefresh), true);
  assert.deepEqual(reloads, []);
  nextError = null;
  await submit(row);
  assert.equal(assertPost('steps/T-1.S2/update', { role: 'verifier' }), eventId);
  assert.deepEqual(reloads, ['T-1', 'board']);

  const limitedRow = renderStep(step(titleOnly));
  const limitedToggle = button(limitedRow, 'Edit');
  limitedToggle.listeners.click();
  buttons(limitedRow).find((item) => item !== limitedToggle && item.textContent === 'Edit details').listeners.click();
  input(limitedRow).value = '  Review changes  ';
  await submit(limitedRow);
  assertPost('steps/T-1.S2/update', { title: 'Review changes' });
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_remove_needs_confirmation_and_only_void_accepts_reason(self):
        self.run_node(r"""
(async () => {
  for (const [capabilities, warning, payload] of [
    [full, /erased/, {}],
    [titleOnly, /history.*stops counting/, { reason: 'Duplicate work' }],
    [titleOnly, /history.*stops counting/, {}],
  ]) {
    const row = renderStep(step(capabilities));
    const previousCalls = calls.length;
    click(row, 'Edit');
    click(row, 'Remove');
    assert.equal(calls.length, previousCalls);
    assert.match(row.textContent, warning);
    click(row, 'Cancel');
    assert.equal(calls.length, previousCalls);
    click(row, 'Remove');
    if (capabilities === titleOnly) {
      assert.equal(input(row).attrs.maxLength, '200');
      input(row).value = payload.reason || '';
    } else {
      assert.equal(input(row), undefined);
    }
    await submit(row, 'Confirm remove');
    assert.equal(calls.length, previousCalls, 'implicit submit must not confirm removal');
    await click(row, 'Confirm remove');
    assert.equal(calls.length, previousCalls + 1);
    assertPost('steps/T-1.S2/remove', payload);
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_moves_and_renames_use_task_endpoints_and_refresh(self):
        self.run_node(r"""
(async () => {
  const row = renderStep(step(full));
  click(row, 'Edit');
  for (const direction of ['up', 'down']) {
    await click(row, 'Move ' + direction);
    assertPost('steps/T-1.S2/move', { direction });
  }

  renderDetail(dataFor(), { available: true });
  const options = find($('detail-content'), (node) => node.attrs?.id === 'card-options');
  assert.equal(options.open, false);
  options.open = true;
  click(options, 'Rename');
  assert.equal(input(options).value, 'Original');
  click(options, 'Cancel');
  assert.equal(input(options), undefined);
  assert.equal(calls.length, 2);
  click(options, 'Rename');
  input(options).value = '  Revised title  ';
  await submit(options);
  assertPost('rename', { title: 'Revised title' });
  assert.deepEqual(reloads, ['T-1', 'board', 'T-1', 'board', 'T-1', 'board']);
  assert.equal(messages.length, 3);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_saving_a_blank_or_unchanged_title_always_answers(self):
        self.run_node(r"""
(async () => {
  renderDetail(dataFor(), { available: true });
  const options = find($('detail-content'), (node) => node.attrs?.id === 'card-options');
  const row = renderStep(step(full));
  for (const [area, open, original] of [[options, 'Rename', 'Original'], [row, 'Edit', 'Review draft']]) {
    if (area === options) area.open = true;
    click(area, open);
    if (area === row) click(area, 'Edit details');
    input(area).value = '   ';
    await submit(area);
    assert.match(area.textContent, /Enter a title/);
    assert.equal(input(area).attrs['aria-invalid'], 'true');
    assert.equal(document.activeElement, input(area));
    input(area).value = ` ${original} `;
    await submit(area);
    assert.equal(input(area), undefined, 'nothing to save: the editor closes');
  }
  assert.equal(calls.length, 0);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_history_lists_attempts_of_earlier_sends_first(self):
        self.run_node(r"""
renderDetail(dataFor([step(full, {
  earlier_attempts: [{ attempt_id: 'AT-4', state: 'succeeded', label: 'Done' }],
  intent: { attempts: [{ attempt_id: 'AT-7', number: 1, state: 'running', label: 'Running' }] },
})]), { available: true });
const rows = all($('detail-content'), (node) => byClass(node, 'history-row')).map((node) => node.textContent);
assert.equal(rows.length, 2);
assert.match(rows[0], /Attempt 1 · AT-4.*Done/);
assert.match(rows[1], /Attempt 2 · AT-7.*Running/);
""")

    def test_voided_rows_keep_history_but_never_drive_progress_or_selection(self):
        self.run_node(r"""
const voided = step(full, {
  role: 'implementer', voided_at: '2026-12-01', void_reason: '<archived>',
  intent: { attempts: [{ number: 1, attempt_id: 'AT-1', state: 'failed',
    messages: [{ type: 'question', message_id: 'M-1' }] }] },
});
const complete = step(undefined, { step_id: 'T-1.S3', position: 3, role: 'user', done: {} });
const data = dataFor([voided, complete]);
selections.set(currentId, { step: voided.step_id });
renderDetail(data, { available: true });
const panel = $('detail-content');
const row = find(panel, (item) => byClass(item, 'step-voided'));
assert.equal(row.tagName, 'li');
assert.equal(row.className, 'step step-voided');
assert.equal(find(row, (item) => byClass(item, 'step-voided-title')).textContent, voided.title);
assert.ok(find(row, (item) => byClass(item, 'badge') && item.textContent === 'Voided'));
assert.match(row.textContent, /<archived>/);
assert.deepEqual(buttons(row), []);
assert.match(panel.textContent, /Attempt 1 · AT-1/);
assert.equal(nextAction(data).text, 'All steps done');
assert.equal(nextAction(dataFor([voided])).kind, 'add');
const select = find(panel, (item) => item.attrs?.id === 'decision-step');
assert.deepEqual(select.children.map((option) => option.attrs.value), ['', 'T-1.S3']);
assert.equal(select.value, '');
""")

    def test_voided_row_has_dimmed_and_struck_through_styles(self):
        css = (WEB / "style.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.step-voided\s*\{[^}]*opacity:")
        self.assertRegex(css, r"\.step-voided-title\s*\{[^}]*text-decoration:\s*line-through")


class StepEditSourceTest(unittest.TestCase):
    def test_app_uses_no_unsafe_dom_sinks(self):
        source = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"innerHTML|outerHTML|insertAdjacentHTML", source))
