import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_dnd_ui import HARNESS
from test_kanban_round2_ui import DOM, SOURCE, WEB


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class BoardDrawerTopbarUiTest(unittest.TestCase):
    def run_node(self, assertions):
        app = SOURCE[:SOURCE.index("document.addEventListener('visibilitychange'")]
        result = subprocess.run(
            ["node", "-"], input=DOM + HARNESS + "\n{\n" + app + assertions + "\n}",
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_column_order_limits_counts_and_focus(self):
        self.run_node(r"""
(async () => {
  const now = Date.now();
  const day = 86400000;
  Date.now = () => now;
  const dated = (id, status, age) => ({ ...card(status, []), task_id: id,
    updated_at: new Date(now - age).toISOString() });
  setup('done', [], []);
  statuses.done = [0, 1, 2, 3, 4, 5, 6].map((age) => dated('D-' + age, 'done', age));
  statuses.ready = [
    dated('R-new', 'ready', 3 * day), dated('R-old', 'ready', 3 * day + 1),
  ];
  await refreshBoard();
  assert.deepEqual($('board').children.map((col) => col.attrs['aria-label']),
    ['Needs you', 'In progress', 'Ready', 'Done']);
  const ids = (index) => all(section(index), (node) => node.dataset?.taskId).map((node) => node.dataset.taskId);
  assert.deepEqual(ids(2), ['R-new']);
  assert.deepEqual(ids(3), ['D-0', 'D-1', 'D-2', 'D-3', 'D-4']);
  assert.equal(find(section(3), (node) => byClass(node, 'count')).textContent, '7');
  await button(section(2), 'Older (1)').listeners.click();
  await button(section(3), 'Show all (7)').listeners.click();
  await refreshBoard();
  assert.deepEqual(ids(2), ['R-new', 'R-old']);
  assert.equal(ids(3).length, 7);
  const doneToggle = button(section(3), 'Show fewer');
  const olderDone = get(doneToggle.attrs['aria-controls']);
  assert.ok(section(3).children.indexOf(doneToggle) < section(3).children.indexOf(olderDone));
  assert.deepEqual(olderDone.children.map((node) => node.dataset.taskId), ['D-5', 'D-6']);
  await button(section(3), 'Show fewer').listeners.click();
  assert.equal(document.activeElement, button(section(3), 'Show all (7)'));
  filters.q = 'D';
  await refreshBoard();
  assert.equal(ids(3).length, 7);
  assert.equal(ids(2).length, 2);
  assert.equal(button(section(3), 'Show all (7)'), undefined);
  findCard('D-6').focus();
  filters.q = '';
  await refreshBoard();
  assert.equal(document.activeElement, button(section(3), 'Show all (7)'));
  await button(section(3), 'Show all (7)').listeners.click();
  statuses.done.push(dated('T-1', 'done', 7));
  await refreshBoard();
  await findCard('T-1').listeners.click();
  expandedColumns.delete('done');
  await refreshBoard();
  assert.equal($('detail').open, true);
  closeDetail();
  assert.equal(document.activeElement, button(section(3), 'Show all (8)'));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_drawer_disclosures_drafts_validation_and_shortcuts(self):
        self.run_node(r"""
(async () => {
  setup('ready', ['waiting'], [step(1, 'implementer')]);
  detail.steps[0].intent = { attempts: [{ state: 'succeeded', number: 1, attempt_id: 'AT-1' }] };
  detail.artifacts = [{ artifact_id: 'A-1', kind: 'verdict', name: 'Verdict', latest_version: 1,
    verdict_reason: 'Review this', actions: [] }];
  await openDetail('T-1', 'Example');
  const fold = (label) => find(panel, (node) => node.tagName === 'details' &&
    node.children[0]?.textContent === label);
  assert.equal(fold('More')?.open, false);
  for (const label of ['Comment', 'Card options', 'Attempt history'])
    assert.ok(find(fold('More'), (node) => node === fold(label)), label);
  for (const label of ['Add step', 'Decision', 'Comment', 'Card options', 'Attempt history'])
    assert.equal(fold(label)?.open, false, label);
  const visible = (node) => node.hidden ? [] : [
    ...(['button', 'input', 'textarea', 'select'].includes(node.tagName) ? [node] : []),
    ...(node.tagName === 'details' && !node.open ? node.children.slice(0, 1) : node.children || [])
      .flatMap(visible),
  ];
  assert.ok(visible(panel).length + visible($('detail-close')).length + visible($('decision-jump')).length < 10);
  assert.ok(button(fold('Card options'), 'Rename'));
  assert.ok(button(fold('Card options'), 'Move'));
  fold('Card options').open = true;
  button(fold('Card options'), 'Rename').listeners.click();
  get('rename-card-title').value = 'Unsent title';
  button(panel, 'Send back').listeners.click();
  assert.equal(fold('Decision').open, true);
  assert.equal(document.activeElement, get('decision-text'));
  get('decision-text').value = 'Revised instructions';
  get('decision-text').listeners.input();
  fold('Decision').open = false;
  fold('Decision').listeners.toggle();
  assert.equal(fold('Decision').open, true);
  fold('Attempt history').open = true;
  fold('Comment').open = true;
  get('comment-text').value = 'Unsent comment';
  fold('Add step').open = true;
  const addForm = find(fold('Add step'), (node) => node.tagName === 'form');
  addForm.listeners.submit({ preventDefault() {} });
  get('add-step-acceptance').value = 'Unsent criterion';
  await loadDetail('T-1');
  assert.equal(fold('Attempt history').open, true);
  assert.equal(get('decision-text').value, 'Revised instructions');
  assert.equal(get('comment-text').value, 'Unsent comment');
  assert.equal(fold('More').open, true);
  assert.equal(get('rename-card-title').value, 'Unsent title');
  assert.equal(fold('Card options').open, true);
  assert.equal(get('add-step-acceptance').value, 'Unsent criterion');
  assert.equal(get('add-step-title-error').textContent, 'Enter a step title.');
  assert.equal(fold('Add step').open, true);
  closeDetail();

  setup('ready', [], []);
  await openDetail('T-1', 'Example');
  assert.equal(fold('Add step').open, true);
  fold('Decision').open = false;
  $('decision-jump').listeners.click();
  assert.equal(fold('Decision').open, true);
  assert.equal(document.activeElement, get('decision-text'));
  closeDetail();

  setup('needs_user', ['attention'], [step(1, 'implementer', { intent: { attempts: [{
    state: 'running', messages: [{ type: 'question', message_id: 'M-1' }],
  }] } })]);
  await openDetail('T-1', 'Example');
  button(panel, 'Answer').listeners.click();
  assert.equal(document.activeElement, get('reply-M-1'));
  get('reply-M-1').value = 'Unsent reply';
  get('reply-M-1').listeners.input();
  await loadDetail('T-1');
  assert.equal(get('reply-M-1').value, 'Unsent reply');
  assert.ok(visible(panel).includes(get('reply-M-1')));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_quick_send_disclosure_keeps_the_draft_and_returns_focus(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'<form id="quick-send"[^>]*\bhidden\b')
        self.assertRegex(html, r'<button id="quick-send-toggle"[^>]*aria-expanded="false"')
        self.run_node(r"""
const toggle = $('quick-send-toggle');
const form = $('quick-send');
const input = $('quick-send-text');
form.hidden = true;
toggle.listeners.click();
assert.equal(form.hidden, false);
assert.equal(toggle.attrs['aria-expanded'], 'true');
assert.equal(document.activeElement, input);
input.value = 'Draft task';
let prevented = false;
form.listeners.keydown({ key: 'Escape', preventDefault() { prevented = true; } });
assert.equal(prevented, true);
assert.equal(form.hidden, true);
assert.equal(toggle.attrs['aria-expanded'], 'false');
assert.equal(document.activeElement, toggle);
toggle.listeners.click();
assert.equal(input.value, 'Draft task');
""")
