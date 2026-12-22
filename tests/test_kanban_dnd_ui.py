import re
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, SOURCE


HARNESS = r"""
const detach = (node) => {
  if (node.parent) node.parent.children = node.parent.children.filter((child) => child !== node);
  node.parent = null;
};
Element.prototype.append = function (...nodes) {
  for (const node of nodes) {
    detach(node);
    node.parent = this;
    this.children.push(node);
  }
};
Element.prototype.replaceChildren = function (...nodes) {
  for (const child of this.children.slice()) detach(child);
  this.append(...nodes);
};
Element.prototype.remove = function () { detach(this); };
Element.prototype.prepend = function (node) {
  detach(node);
  node.parent = this;
  this.children.unshift(node);
};
Element.prototype.contains = function (node) { return Boolean(find(this, (child) => child === node)); };
Element.prototype.querySelectorAll = function () { return all(this, (node) => node.dataset?.taskId); };
Element.prototype.scrollIntoView = function () {};
Object.defineProperty(Element.prototype, 'parentElement', { get() { return this.parent; } });
Element.prototype.closest = function (tag) {
  return this.tagName === tag ? this : this.parentElement?.closest(tag);
};
const all = (node, match) => [
  ...(match(node) ? [node] : []), ...(node.children || []).flatMap((child) => all(child, match)),
];
const get = (id) => [
  ...elements.values(),
].map((root) => find(root, (node) => node.id === id)).find(Boolean) || $(id);
document.getElementById = get;
const create = document.createElement;
document.createElement = (tag) => {
  const node = create(tag);
  node.id = '';
  if (['input', 'select', 'textarea'].includes(tag)) node.value = '';
  if (['input', 'select', 'button', 'textarea'].includes(tag)) node.disabled = false;
  if (tag === 'button') node.draggable = false;
  return node;
};
$('detail').showModal = () => {
  $('detail').open = true;
  $('detail-close').focus();
};
$('detail').close = () => { $('detail').open = false; };
const location = { hash: '#token=test', pathname: '/' };
const history = { replaceState() {} };
let nextTimer = 0;
const timers = new Map();
const setTimeout = (fn, delay) => { timers.set(++nextTimer, { fn, delay }); return nextTimer; };
const clearTimeout = (id) => timers.delete(id);
const calls = [];
let readBoard;
let stepError;
let detail;
let statuses;
const card = (status, states) => ({
  task_id: 'T-1', title: 'Example', status, step_states: states, steps_done: 1, steps_total: states.length, updated_at: new Date().toISOString(),
});
const step = (position, role, extras) => ({ step_id: 'T-1.S' + position, position, role, title: 'Step ' + position, ...extras });
function setup(status, states, steps) {
  statuses = Object.fromEntries(['ready', 'in_progress', 'needs_user', 'done'].map((key) => [key, []]));
  statuses[status] = [card(status, states)];
  detail = { task: { ...statuses[status][0], revision: 1 }, steps, artifacts: [], comments: [] };
}
const posts = () => calls.filter(({ method }) => method === 'POST');
async function fetch(path, options) {
  calls.push({ path, method: options.method, body: options.body && JSON.parse(options.body) });
  const respond = (result) => ({ ok: true, json: async () => ({ ok: true, result }) });
  if (path.startsWith('/api/board')) {
    await readBoard;
    const counts = Object.fromEntries(Object.entries(statuses).map(([key, cards]) => [key, cards.length]));
    return respond({ columns: statuses, counts, repos: [] });
  }
  if (path === '/api/tasks/T-1') return respond(detail);
  if (path === '/api/targets') return respond({ targets: [] });
  const stepId = path.match(/^\/api\/tasks\/T-1\/steps\/(T-1\.S\d+)\/done$/)?.[1];
  if (options.method === 'POST' && stepId) {
    if (stepId === stepError) throw new Error('temporary failure');
    detail.steps.find((item) => item.step_id === stepId).done = { by: 'user' };
    return respond({});
  }
  throw new Error('Unexpected request: ' + path);
}
const section = (index) => $('board').children[index];
const button = (root, label) => find(root, (node) => node.tagName === 'button' && node.textContent === label);
const source = () => $('board').querySelectorAll()[0];
const dragEvent = (target, dataTransfer) => ({
  currentTarget: target, dataTransfer, prevented: false,
  preventDefault() { this.prevented = true; },
});
function startDrag() {
  const node = source();
  const transfer = { setData(type, value) { this[type] = value; } };
  node.listeners.dragstart(dragEvent(node, transfer));
  return { node, transfer };
}
async function drop(index) {
  const { node, transfer } = startDrag();
  const target = section(index);
  const over = dragEvent(target, transfer);
  target.listeners.dragover(over);
  assert.equal(over.prevented, true);
  assert.equal(byClass(target, 'drop-ok'), true);
  const opening = target.listeners.drop(dragEvent(target, transfer));
  node.listeners.dragend();
  await opening;
}
const panel = $('detail-content');
const cardOptions = () => get('card-options');
const flush = async () => { for (let index = 0; index < 25; index++) await Promise.resolve(); };
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class KanbanDragDropUiTest(unittest.TestCase):
    def run_node(self, assertions):
        app = SOURCE[:SOURCE.index("document.addEventListener('visibilitychange'")]
        result = subprocess.run(
            ["node", "-"], input=DOM + HARNESS + "\n{\n" + app + "\n" + assertions + "\n}",
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drop_action_table(self):
        self.run_node(r"""
const keys = ['ready', 'in_progress', 'needs_user', 'done'];
const same = [false, null, 'Already in this column'];
const unsupported = [false, null, 'Not a move the board supports'];
const managed = [false, null, 'This column is set by the board, not by you'];
const reopen = [false, null, 'Add a step to reopen a card'];
const stop = [false, null, 'To stop an agent that has stopped, open the card and use Stop waiting'];
const send = [true, 'send', ''];
const finish = [true, 'finish', ''];
const table = [
  [same, send, managed, unsupported],
  [stop, same, managed, unsupported],
  [unsupported, unsupported, same, finish],
  [reopen, reopen, managed, same],
];
for (const [row, from] of keys.entries()) {
  for (const [column, to] of keys.entries()) {
    const [allowed, action, reason] = table[row][column];
    assert.deepEqual(dropAction(card(from, ['done', 'attention', 'waiting']), from, to), { allowed, action, reason }, from + ' -> ' + to);
  }
}
for (const state of ['running', 'stalled', 'failed']) {
  assert.deepEqual(dropAction(card('needs_user', ['done', state]), 'needs_user', 'done'), {
    allowed: false, action: null, reason: 'A step is still running or failed',
  });
}
""")

    def test_drag_keeps_board_in_place_and_refused_drop_shows_a_transient_reason(self):
        self.run_node(r"""
(async () => {
  setup('in_progress', ['running'], []);
  await refreshBoard();
  const original = section(2);
  let release;
  readBoard = new Promise((resolve) => { release = resolve; });
  const refreshing = refreshBoard();
  const { node, transfer } = startDrag();
  assert.equal(node.draggable, true);
  assert.equal(transfer['text/plain'], 'T-1');
  assert.equal(transfer.effectAllowed, 'move');
  assert.equal(dragging, 'T-1');
  assert.equal(byClass(node, 'dragging'), true);
  release();
  await refreshing;
  assert.equal(section(2), original);
  await refreshBoard();
  assert.equal(section(2), original);
  const over = dragEvent(original, transfer);
  original.listeners.dragover(over);
  assert.equal(over.prevented, false);
  assert.equal(transfer.dropEffect, 'none');
  assert.equal(byClass(original, 'drop-no'), true);
  original.listeners.dragleave({ ...over, relatedTarget: original.children[0] });
  assert.equal(byClass(original, 'drop-no'), true);
  original.listeners.dragleave({ ...over, relatedTarget: null });
  assert.equal(byClass(original, 'drop-no'), false);
  // The browser suppresses a denied native drop and ends the drag instead.
  const beforeEnd = calls.length;
  node.listeners.dragend();
  await flush();
  assert.equal(dragging, null);
  assert.equal(byClass(node, 'dragging'), false);
  assert.notEqual(section(2), original);
  assert.equal(calls.length, beforeEnd + 1);
  const reason = 'To stop an agent that has stopped, open the card and use Stop waiting';
  assert.equal($('live').textContent, reason);
  assert.ok(section(2).textContent.includes(reason));
  const expiry = [...timers.values()].find(({ delay }) => delay === 4000);
  assert.ok(expiry);
  expiry.fn();
  assert.ok(!section(2).textContent.includes(reason));

  const second = startDrag();
  const denied = dragEvent(section(3), second.transfer);
  const beforeDrop = calls.length;
  await section(3).listeners.drop(denied);
  assert.equal(calls.length, beforeDrop);
  assert.ok(section(3).textContent.includes('Not a move the board supports'));
  second.node.listeners.dragend();
  const third = startDrag();
  assert.ok(!section(3).textContent.includes('Not a move the board supports'));
  third.node.listeners.dragend();
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_finish_requires_confirmation_and_posts_user_steps_in_order(self):
        self.run_node(r"""
(async () => {
  setup('needs_user', ['done', 'attention', 'waiting'], [
    step(1, 'implementer', { intent: { attempts: [{ state: 'succeeded' }] } }),
    step(2, 'implementer', { voided_at: '2026-12-02' }),
    step(3, 'user'), step(4, 'user'),
  ]);
  await refreshBoard();
  await drop(3);
  assert.match(panel.children[0].textContent, /Mark step 3, step 4 done\?/);
  assert.equal(posts().length, 0);
  button(panel, 'Cancel').listeners.click();
  assert.equal(button(panel, 'Confirm'), undefined);
  assert.equal(posts().length, 0);

  const select = get('move-card');
  assert.equal(select.attrs['aria-label'], 'Move card');
  assert.deepEqual(select.children.map((node) => [node.attrs.value, node.textContent]), [
    ['', 'Move to...'], ['done', 'Done'],
  ]);
  select.value = 'done';
  select.listeners.change();
  cardOptions().open = true;
  button(cardOptions(), 'Move').listeners.click();
  assert.match(panel.children[0].textContent, /Mark step 3, step 4 done\?/);
  assert.equal(posts().length, 0);
  stepError = 'T-1.S4';
  await button(panel, 'Confirm').listeners.click();
  assert.equal(button(panel, 'Confirm').disabled, false);
  assert.match(panel.children[0].textContent, /Mark step 4 done\?/);
  const failedEvent = posts().at(-1).body.event_id;
  stepError = null;
  await button(panel, 'Confirm').listeners.click();
  assert.deepEqual(posts().map(({ path }) => path), [
    '/api/tasks/T-1/steps/T-1.S3/done',
    '/api/tasks/T-1/steps/T-1.S4/done',
    '/api/tasks/T-1/steps/T-1.S4/done',
  ]);
  assert.ok(posts().every(({ body }) => body.event_id));
  assert.equal(posts().at(-1).body.event_id, failedEvent);
  assert.equal(button(panel, 'Confirm'), undefined);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_finish_refuses_when_loaded_detail_has_running_work_or_no_user_step(self):
        self.run_node(r"""
(async () => {
  for (const steps of [
    [step(1, 'implementer', { intent: { attempts: [{ state: 'running' }] } }), step(2, 'user')],
    [step(1, 'user', { done: { by: 'user' } })],
  ]) {
    setup('needs_user', ['attention'], steps);
    await refreshBoard();
    await drop(3);
    assert.match(panel.children[0].textContent, /A step is still running or failed|No user step to finish/);
    assert.equal(button(panel, 'Confirm'), undefined);
    assert.equal(posts().length, 0);
    closeDetail();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_send_prepares_the_existing_form_without_dispatching(self):
        self.run_node(r"""
(async () => {
  setup('ready', ['done', 'waiting'], [
    step(1, 'implementer', { intent: { attempts: [{ state: 'succeeded' }] } }),
    step(2, 'implementer'),
  ]);
  await refreshBoard();
  await drop(1);
  assert.equal(document.activeElement, get('decision-text'));
  assert.equal(get('decision-fold').open, true);
  assert.equal(get('decision-step').value, 'T-1.S2');
  assert.equal(posts().length, 0);
  const select = get('move-card');
  assert.deepEqual(select.children.map((option) => option.attrs.value), ['', 'in_progress']);
  select.value = 'in_progress';
  select.listeners.change();
  cardOptions().open = true;
  get('decision-fold').open = false;
  button(cardOptions(), 'Move').listeners.click();
  assert.equal(document.activeElement, get('decision-text'));
  assert.equal(get('decision-fold').open, true);
  assert.equal(posts().length, 0);
  closeDetail();

  setup('ready', ['waiting'], [step(1, 'user')]);
  await refreshBoard();
  await drop(1);
  assert.match($('detail-live').textContent, /next action|send/i);
  assert.equal(posts().length, 0);
  closeDetail();

  setup('done', ['done'], [step(1, 'user', { done: { by: 'user' } })]);
  await refreshBoard();
  await source().listeners.click();
  assert.equal(button(cardOptions(), 'Move'), undefined);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")


class KanbanDragDropSourceTest(unittest.TestCase):
    def test_app_uses_no_unsafe_dom_sinks_or_native_confirmation(self):
        self.assertIsNone(re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\beval\s*\(|window\.confirm", SOURCE))
