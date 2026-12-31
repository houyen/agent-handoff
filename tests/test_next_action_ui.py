import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class NextActionUiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        result = subprocess.run(
            ["node", "-"],
            input=DOM + extract("function h(tag", "// Reading window.localStorage") + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_next_action_uses_latest_attempt_and_first_matching_priority(self):
        source = extract("function holdLabel", "function statusIcon") + extract("function drawerDisclosure", "function nullNode")
        self.run_node(source, r"""
const step = (n, attempt, extras = {}) => ({
  position: n, title: 'Step title ' + n, role: 'implementer', step_id: 'S-' + n,
  intent: attempt ? { attempts: [{ state: 'failed' }, attempt] } : null,
  ...extras,
});
const sent = (state) => ({ state, target: { expect: { agent: 'codex' } } });
const done = step(1, sent('succeeded'));
const waiting = step(2, null, { role: 'user' });
const finishedUser = { ...waiting, done: { note: 'done' } };
const running = step(3, sent('running'));
const failed = step(4, sent('failed'));
const stopped = step(5, { ...sent('running'), stalled: {} });
const reconcile = step(6, { ...sent('unknown_sent'), primary_action: 'reconcile' });
const asking = step(7, { ...sent('running'), stalled: {},
  messages: [{ type: 'escalation', message_id: 'M-7' }] });
const next = (steps) => nextAction({ steps });
const busy = { reason: 'busy', until: null };
const quota = { reason: 'quota_low', until: '2026-12-15T08:30:00Z' };
for (const [steps, text, kind, stepId = null, messageId = null] of [
  [[done, waiting, running, failed, stopped, reconcile, asking], 'Step 7: the agent is asking you', 'answer', 'S-7', 'M-7'],
  [[step(1, { ...sent('running'), messages: [{ type: 'question', message_id: 'M-1' }] })],
    'Step 1: the agent is asking you', 'answer', 'S-1', 'M-1'],
  [[step(1, { ...sent('running'), messages: [{ type: 'escalation', subject: 'Worker stopped without reporting', message_id: 'M-1' }] })],
    'Step 1: the agent paused, reply to continue', 'answer', 'S-1', 'M-1'],
  [[done, waiting, running, failed, stopped, reconcile], 'Step 5: the agent stopped', 'show', 'S-5'],
  [[done, waiting, running, failed, reconcile], 'Step 6: check before sending again', 'show', 'S-6'],
  [[done, waiting, running, failed], 'Step 4 failed', 'retry', 'S-4'],
  [[step(1, sent('cancelled'))], 'Step 1 failed', 'retry', 'S-1'],
  [[done, waiting, running], 'Step 2 is yours: Step title 2', 'done', 'S-2'],
  [[running, waiting], 'Step 3 is running (codex)', null, 'S-3'],
  [[step(1, sent('queued'))], 'Step 1 is queued (codex)', null, 'S-1'],
  [[step(1, { ...sent('queued'), held: busy })], 'Step 1 is waiting: another Codex task is running', null, 'S-1'],
  [[step(1, { ...sent('queued'), held: quota })], `Step 1 is ${holdLabel(quota).replace(/^Waiting/, 'waiting')}`, null, 'S-1'],
  [[step(1, sent('claimed'))], 'Step 1 is running (codex)', null, 'S-1'],
  [[step(1, sent('accepted'))], 'Step 1 is running (codex)', null, 'S-1'],
  [[done, step(2), step(3)], 'Next: step 2, Step title 2', 'send', 'S-2'],
  [[done, finishedUser], 'All steps done', null],
  [[], 'Add a step to start', 'add'],
]) assert.deepEqual(next(steps), { text, kind, stepId, messageId });
""")

    def test_drawer_actions_jump_and_send_shortcuts_prepare_the_form(self):
        source = (
            extract("// The host sends this subject", "function statusIcon")
            + extract("function drawerDisclosure", "function renderStalled")
            + extract("function renderMessages", "async function replyToMessage")
            + extract("function targetUnavailable(item)", "function renderComments(")
            + extract("function syncSelectTitle", "$('repo').addEventListener")
        )
        self.run_node(source, r"""
const originalCreate = document.createElement;
document.createElement = (tag) => {
  const element = originalCreate(tag);
  if (['input', 'textarea', 'select'].includes(tag)) element.value = '';
  return element;
};
Element.prototype.scrollIntoView = function () { this.scrolled = true; };
const panel = $('detail-content');
panel.contains = (node) => Boolean(find(panel, (item) => item === node));
elements.get = function (id) {
  return find(panel, (node) => node.attrs?.id === id) || Map.prototype.get.call(this, id);
};
const drafts = new Map();
const selections = new Map();
const targets = [{ kind: 'profile', session_ref: 'codex', label: 'Codex' }];
const read = () => '', write = () => {};
const calls = [];
const api = (...args) => calls.push(args);
const resends = [];
const resend = (...args) => resends.push(args);
const actionId = () => 'event-1';
const pending = new Map();
const currentId = 'T-1';
const live = () => {}, loadDetail = () => {}, refreshBoard = () => {};
const statusLabel = () => null, statusIcon = () => null, repoChip = () => null;
const taskStatus = () => null, attemptStatus = () => ['waiting', 'Waiting'];
const reasonList = () => null, renderComments = () => null, renderArtifact = () => null;
const renderAddStep = () => h('input', { id: 'add-step-title' });
const step = (position, role, attempt) => ({
  position, role, title: 'Task ' + position, step_id: 'S-' + position,
  intent: attempt ? { attempts: [attempt] } : null,
});
const draw = (...steps) => renderDetail({
  task: { task_id: 'T-1', title: 'Task', reasons: ['An issue'] },
  steps, artifacts: [{ artifact_id: 'A-1', kind: 'diff', name: 'build.diff', latest_version: 1 }], comments: [],
}, { available: true }, '');
const button = (node, label) => find(node, (item) => item.tagName === 'button' && item.textContent === label);
const block = (position) => find(panel, (node) => node.tagName === 'li' && node.textContent.startsWith(position + '.'));
const next = () => panel.children[0];
const failedStep = step(3, 'verifier', { state: 'failed', can_resend: true });
failedStep.intent.intent_key = 'I-3';
draw(step(1, 'implementer'), step(2, 'implementer'), failedStep, step(4, 'user'));
assert.equal(next().children[0].children[0].textContent, 'Next');
assert.match(next().textContent, /Step 3 failed/);
assert.ok(byClass(next(), 'attention-summary'));
assert.ok(button(block(1), 'Send step 1'));
assert.equal(button(block(2), 'Send step 2'), undefined);
assert.equal(button(block(3), 'Send again'), undefined, 'the Next line offers it');
assert.ok(button(block(3), 'Change instructions'));
assert.equal(button(block(4), 'Send step 4'), undefined);

// Send again keeps its one-click meaning: resend the last instructions.
button(next(), 'Send again').listeners.click();
assert.deepEqual(resends.map((args) => args.slice(0, 2)), [['I-3', false]]);

const target = $('decision-target');
target.value = '0';
target.listeners.change();
const input = find($('decision'), (node) => node.attrs?.type === 'checkbox');
for (const shortcut of [button(block(3), 'Change instructions')]) {
  shortcut.listeners.click();
  assert.equal($('decision-step').value, 'S-3');
  assert.equal($('decision-isolation').value, 'none');
  assert.equal(input.checked, true);
  assert.equal(selections.get('T-1').step, 'S-3');
  assert.equal(document.activeElement, $('decision-text'));
  assert.equal($('decision').scrolled, true);
}
button(block(1), 'Send step 1').listeners.click();
assert.equal($('decision-step').value, 'S-1');
assert.equal($('decision-isolation').value, 'head');
assert.equal(input.checked, false);
assert.deepEqual(calls, []);

draw(step(1, 'implementer', { state: 'running', messages: [{ type: 'question', message_id: 'M-1' }] }));
button(next(), 'Answer').listeners.click();
assert.equal(document.activeElement.tagName, 'textarea');
assert.ok(byClass(document.activeElement, 'message-reply-input'));
assert.equal(document.activeElement.scrolled, true);

draw(step(1, 'implementer', { state: 'unknown_sent', messages: [{ type: 'escalation', message_id: 'M-2',
  subject: 'Worker needs a person before it can start' }] }));
assert.match(next().textContent, /Step 1: answer the agent in its Orca terminal/);
assert.equal(button(next(), 'Answer'), undefined);
button(next(), 'Show').listeners.click();
assert.equal(block(1).scrolled, true);

draw(step(1, 'implementer', { state: 'unknown_sent', primary_action: 'reconcile' }));
button(next(), 'Show').listeners.click();
assert.equal(block(1).scrolled, true);
assert.equal(button(block(1), 'Send anyway').attrs.disabled, 'true');

draw();
button(next(), 'Add step').listeners.click();
assert.equal(document.activeElement, $('add-step-title'));

draw(step(1, 'implementer'));
assert.equal(button(block(1), 'Send step 1'), undefined, 'the Next line offers it');
button(next(), 'Send step 1').listeners.click();
assert.equal(document.activeElement, $('decision-text'));
assert.deepEqual(calls, []);

draw(step(1, 'user'));
const markDone = button(next(), 'Mark done');
markDone.listeners.click();
markDone.listeners.click();
assert.equal(calls.length, 1);
assert.equal(calls[0][0], '/api/tasks/T-1/steps/S-1/done');
""")

    def test_options_summary_is_live_and_disclosure_state_is_per_card(self):
        self.run_node(
            extract("function targetUnavailable(item)", "function renderComments(")
            + extract("function syncSelectTitle", "$('repo').addEventListener"),
            r"""
const originalCreate = document.createElement;
document.createElement = (tag) => {
  const element = originalCreate(tag);
  if (['input', 'textarea', 'select'].includes(tag)) element.value = '';
  if (tag === 'details') element.open = false;
  return element;
};
const drafts = new Map(), selections = new Map();
const read = () => '', write = () => {};
const targets = [
  { kind: 'profile', session_ref: 'agy', label: 'Antigravity', tiers: true, paused: true, name: 'agy' },
  { kind: 'profile', session_ref: 'pool:antigravity', label: 'antigravity · best account', tiers: true, members: ['agy'] },
  { kind: 'profile', session_ref: 'codex', label: 'Codex' },
];
const data = {
  task: { task_id: 'T-1' },
  steps: [{ step_id: 'S-1', position: 1, role: 'implementer' }, { step_id: 'S-2', position: 2, role: 'verifier' }],
  artifacts: [
    { artifact_id: 'A-1', name: 'plan.md', kind: 'plan', latest_version: 1 },
    { artifact_id: 'A-2', name: 'changes.diff', kind: 'diff', latest_version: 1 },
  ],
};
const draw = (task = data.task) => renderDecision({ ...data, task }, { available: true });
let decision = draw();
const field = (name) => find(decision, (node) => node.attrs?.id === 'decision-' + name);
const options = () => find(decision, (node) => node.tagName === 'details');
const summary = () => options().children[0].textContent;
const choose = (name, value) => {
  const node = field(name);
  node.value = value;
  node.listeners.change();
};
assert.equal(options().open, false);
assert.match(summary(), /^Options.*no target.*1 files/i);
choose('step', 'S-1');
choose('target', '0');
assert.match(summary(), /Antigravity · own copy of last commit · model Auto · 1 files/);
assert.ok(find(options(), (node) => node.textContent === 'Lift pause on agy'));
assert.ok(find(options(), (node) => node.textContent.startsWith('Quota not readable') && node.tagName === 'p'));
for (const [isolation, label] of [
  ['working_tree', 'own copy with uncommitted edits'], ['none', 'edits your folder'], ['head', 'own copy of last commit'],
]) {
  choose('isolation', isolation);
  assert.ok(summary().includes(label));
}
for (const [tier, label] of [['strong', 'Strongest'], ['balanced', 'Balanced'], ['fast', 'Fastest'], ['auto', 'Auto']]) {
  choose('tier', tier);
  assert.ok(summary().includes('model ' + label));
}
choose('step', 'S-2');
choose('target', '1');
assert.match(summary(), /antigravity pool · edits your folder · model Auto · 2 files/);
choose('target', '2');
assert.match(summary(), /Codex · edits your folder · 2 files$/);
const checkbox = (name) => find(options(), (node) => node.tagName === 'label' && node.textContent.includes(name)).children[0];
for (const name of ['plan.md', 'changes.diff']) {
  const box = checkbox(name);
  box.checked = false;
  box.listeners.change();
}
assert.match(summary(), /Codex · edits your folder · no files$/);
options().open = true;
options().listeners.toggle();
decision = draw();
assert.equal(options().open, true);
decision = draw({ task_id: 'T-2' });
assert.equal(options().open, false);
decision = draw();
options().open = false;
options().listeners.toggle();
decision = draw();
assert.equal(options().open, false);
""",
        )

    def test_target_groups_follow_the_step_and_keep_the_selected_profile(self):
        self.run_node(
            extract("function targetUnavailable(item)", "function renderComments(")
            + extract("function syncSelectTitle", "$('repo').addEventListener"),
            r"""
const create = document.createElement;
document.createElement = (tag) => {
  const node = create(tag);
  if (['select', 'textarea'].includes(tag)) node.value = '';
  return node;
};
const drafts = new Map(), selections = new Map();
const read = () => '', write = () => {};
const suggestedFor = { 'claude-ops': ['verifier'], 'codex-sol': ['implementer'], 'pool:antigravity': ['implementer'] };
const targets = [
  { adapter: 'orca-terminal', session_ref: 'term_1', label: 'Terminal', agent: 'codex', worktree_label: 'repo' },
  ...['claude-ops', 'codex-sol', 'pool:antigravity', 'other'].map((name) =>
    ({ kind: 'profile', session_ref: name, label: name, suggested_for: suggestedFor[name] })),
];
const data = { task: { task_id: 'T-1', repo_id: 'R-1', repo_name: 'repo' }, steps: [
  { step_id: 'S-1', position: 1, role: 'implementer' },
  { step_id: 'S-2', position: 2, role: 'verifier' },
  { step_id: 'S-3', position: 3, role: 'researcher' },
] };
let shortcut;
const draw = () => renderDecision(data, { available: true }, (select) => { shortcut = select; });
let view = draw();
const field = (name) => find(view, (node) => node.attrs?.id === 'decision-' + name);
const groupOptions = () => field('target').children.filter((node) => node.tagName === 'optgroup')
  .map((group) => [group.attrs.label, group.children.map((option) => [option.attrs.value, option.textContent])]);
const terminals = [['Open terminals', [['0', 'Terminal · codex · repo']]]];
const allProfiles = [['Agent profiles', [['1', 'claude-ops'], ['2', 'codex-sol'], ['3', 'pool:antigravity'], ['4', 'other']]], ...terminals];
assert.deepEqual(groupOptions(), allProfiles);
assert.deepEqual(field('isolation').children.map((option) => [option.attrs.value, option.textContent]), [
  ['head', 'Own copy of the last commit'],
  ['working_tree', 'Own copy including uncommitted edits'],
  ['head_with_diffs', 'Own copy of the last commit plus the checked diffs'],
  ['none', 'Edit my folder directly'],
]);
const choose = (name, value) => {
  const node = field(name);
  node.value = value;
  node.listeners.change();
};
choose('step', 'S-1');
assert.deepEqual(groupOptions(), [
  ['Suggested for this step', [['3', 'pool:antigravity'], ['2', 'codex-sol']]],
  ['Agent profiles', [['1', 'claude-ops'], ['4', 'other']]],
  ...terminals,
]);
choose('target', '2');
shortcut('S-2');
assert.deepEqual(groupOptions(), [
  ['Suggested for this step', [['1', 'claude-ops']]],
  ['Agent profiles', [['2', 'codex-sol'], ['3', 'pool:antigravity'], ['4', 'other']]],
  ...terminals,
]);
assert.equal(field('target').value, '2');
targets.unshift(targets.pop());
view = draw();
assert.equal(field('target').value, '3');
assert.equal(field('target').title, 'codex-sol');
choose('step', 'S-3');
assert.deepEqual(groupOptions(), [['Agent profiles', [['0', 'other'], ['2', 'claude-ops'], ['3', 'codex-sol'], ['4', 'pool:antigravity']]],
  ['Open terminals', [['1', 'Terminal · codex · repo']]]]);
// A terminal that names another repository is left out; one that names this repository stays.
targets[1].repo_id = 'R-2';
view = draw();
assert.equal(find(field('target'), (node) => node.textContent === 'Terminal · codex · repo'), undefined);
targets[1].repo_id = 'R-1';
view = draw();
assert.ok(find(field('target'), (node) => node.textContent === 'Terminal · codex · repo'));
// A chosen terminal stays chosen when the step changes and when the form is drawn again.
choose('target', '1');
choose('step', 'S-1');
assert.equal(field('target').value, '1');
view = draw();
assert.equal(field('target').value, '1');
""",
        )

    def test_the_next_line_gives_the_reason_of_its_step_once_and_lists_the_others(self):
        self.run_node(
            extract("const statusIcons =", "const liveTimers =") + extract("function reasonStatus(", "async function openDetail")
            + extract("function renderNextAction", "function reviewVerdicts"),
            r"""
const steps = [{ step_id: 'S-1', position: 1 }, { step_id: 'S-2', position: 2 }];
const line = (action, reasons) => renderNextAction({ stepId: 'S-1', messageId: null, ...action }, steps, () => {}, reasons);
let node = line({ kind: 'show', text: 'Step 1: the agent stopped' },
  ['step 1: the agent hit a usage limit', 'step 2: check failed: tests']);
assert.match(node.textContent, /Step 1: the agent hit a usage limit/);
assert.doesNotMatch(node.textContent, /the agent stopped/);
assert.match(node.textContent, /Step 2: check failed: tests/);
assert.equal(node.textContent.split('usage limit').length, 2);
node = line({ kind: 'done', text: 'Step 1 is yours: Choose' }, ['step 1: a decision is needed']);
assert.match(node.textContent, /Step 1 is yours: Choose/);
assert.doesNotMatch(node.textContent, /a decision is needed/);
node = line({ kind: 'send', text: 'Next: step 1, Build' }, ['artifact x v1 is missing']);
assert.match(node.textContent, /Next: step 1, Build.*artifact x v1 is missing/);
assert.equal(byClass(line({ kind: 'send', text: 'x' }, []), 'attention-summary'), false);
""",
        )

    def test_step_results_use_attempt_links_and_finished_steps_remember_open_state_per_card(self):
        self.run_node(
            extract("// The host sends this subject", "function statusIcon") + extract("function drawerDisclosure", "function renderStalled")
            + extract("function renderArtifact", "// A target is a live terminal"),
            r"""
const create = document.createElement;
document.createElement = (tag) => {
  const node = create(tag);
  if (tag === 'details') node.open = false;
  return node;
};
const panel = $('detail-content');
panel.contains = () => false;
document.activeElement = $('detail-close');
const renderDecision = () => null, renderComments = () => null, renderAddStep = () => null;
const reasonList = () => null, taskStatus = () => ['done', 'Done'], repoChip = () => null;
const statusIcon = () => null, statusLabel = (status) => status[1];
const attemptStatus = (attempt) => attempt?.state === 'succeeded' ? ['done', 'Done'] : ['waiting', 'Waiting'];
const renderWorktree = () => null, renderMessages = () => null, modelChoiceText = () => null;
const step = (position, state, extra = {}) => ({ step_id: 'S-' + position, position, title: 'Step ' + position,
  role: 'implementer', intent: { attempts: state ? [{ attempt_id: 'AT-' + position, state, ...extra }] : [] } });
const steps = [
  step(1, 'succeeded'), step(2, 'running'), step(3, 'failed'), step(4),
  step(5, 'succeeded', { messages: [{ type: 'question', message_id: 'M-1' }] }),
  step(6, 'succeeded', { checks: [{ status: 'pending' }] }),
  { step_id: 'S-7', position: 7, title: 'User decision', role: 'user' },
];
steps[0].earlier_attempts = [{ attempt_id: 'AT-9', state: 'succeeded', label: 'Done' }];
steps[0].intent.attempts.unshift({ attempt_id: 'AT-0', state: 'failed', worktree: { diff_artifact_id: 'A-1' } });
steps[1].intent.attempts[0].worktree = { diff_artifact_id: 'A-2' };
const artifact = (id, name, created_by) => ({ artifact_id: id, name, created_by, kind: 'diff',
  latest_version: 1, actions: ['open_text', 'download'] });
const artifacts = [artifact('A-1', 'saved.diff', 'board'), artifact('A-2', 'running.diff', 'board'),
  artifact('A-3', 'notes.md', 'user'), artifact('A-4', 'unlinked.diff', 'AT-1'),
  { ...artifact('A-5', 'report.md', 'agent'), attempt_id: 'AT-3' },
  { ...artifact('A-6', 'first.md', 'agent'), attempt_id: 'AT-9' }];
const draw = (id = 'T-1') => renderDetail({ task: { task_id: id }, steps, artifacts, comments: [] }, {}, '');
const block = (n) => find(panel, (node) => node.attrs?.id === 'step-S-' + n);
const disclosure = (n) => find(block(n), (node) => node.tagName === 'details');
const displayedFiles = (node) => {
  const files = [];
  find(node, (item) => { if (byClass(item, 'artifact')) files.push(item.children[0].textContent); return false; });
  return files;
};
draw();
assert.equal(disclosure(1).open, false);
assert.match(disclosure(1).children[0].textContent, /1\..*Step 1.*Done/);
for (const n of [2, 3, 4, 5, 6, 7]) assert.equal(disclosure(n), undefined, 'open step ' + n);
assert.deepEqual(displayedFiles(block(1)), ['saved.diff', 'first.md']);
assert.deepEqual(displayedFiles(disclosure(1)), [], 'files stay in view while the finished step is folded');
assert.deepEqual(displayedFiles(block(3)), ['report.md']);
assert.deepEqual(displayedFiles(block(2)), ['running.diff']);
for (const text of ['Preview', 'Download']) {
  assert.ok(find(block(1), (node) => node.tagName === 'button' && node.textContent === text));
}
const globalArtifacts = find(panel, (node) => node.tagName === 'section' && node.children[0].textContent === 'Other files');
assert.deepEqual(displayedFiles(globalArtifacts), ['notes.md', 'unlinked.diff']);
disclosure(1).open = true;
disclosure(1).listeners.toggle();
draw();
assert.equal(disclosure(1).open, true);
draw('T-2');
assert.equal(disclosure(1).open, false);
draw();
assert.equal(disclosure(1).open, true);
disclosure(1).open = false;
disclosure(1).listeners.toggle();
draw();
assert.equal(disclosure(1).open, false);
""",
        )

    def test_board_refresh_reloads_changed_drawer_and_defers_while_busy(self):
        source = (
            extract("async function api", "function savedFilters")
            + extract("function columnContents", "function findCard")
            + extract("// Open drawer refresh", "function closeDetail")
        )
        self.run_node(source, r"""
let currentId = null, openerId = null, signedOut = false, boardSequence = 0, detailSequence = 0;
let targets = [];
const token = 'test-token';
const live = (message) => { throw new Error(message); };
const filters = { repo: '', needs: false, q: '' };
const columns = [['ready', 'Ready', 'waiting']];
const expandedColumns = new Set(), hiddenCardToggles = new Map();
const syncSelectTitle = () => {};
const findCard = () => null;
const cardButton = () => h('button');
const dialog = $('detail');
dialog.showModal = () => { dialog.open = true; };
const panel = $('detail-content');
panel.contains = (node) => Boolean(find(panel, (item) => item === node));
document.activeElement = $('detail-close');
const originalCreate = document.createElement;
document.createElement = (tag) => {
  const element = originalCreate(tag);
  if (tag === 'input') element.type = 'text';
  return element;
};
let detailLoads = 0, rendered = 0;
const renderDetail = () => { rendered++; };
let card = {
  task_id: 'T-1', status: 'ready', reasons: [], step_states: ['waiting'], active_label: null,
  revision: 1, updated_at: '2026-12-01T00:00:00Z',
};
let pause = null;
let needsCount = 0;
let hiddenByFilter = false;
let onDetailStart;
const response = (result) => ({ ok: true, json: async () => ({ ok: true, result }) });
const fetch = async (path) => {
  if (path.startsWith('/api/board')) {
    const visible = !hiddenByFilter || path === '/api/board';
    return response({ counts: { ready: Number(visible), needs_user: 0 }, needs_user_total: needsCount, repos: [],
      columns: { ready: visible ? [card] : [] } });
  }
  if (path === '/api/targets') return response({ targets: [] });
  if (path === '/api/tasks/T-1') {
    detailLoads++;
    onDetailStart?.();
    if (pause) await pause;
    return response({});
  }
  if (path === '/api/attempts/AT-1/reply') {
    await pause;
    return response({});
  }
  throw new Error('Unexpected request ' + path);
};
async function test() {
  await openDetail('T-1', 'Task');
  await refreshBoard();
  assert.equal(document.title, 'agent-handoff');
  needsCount = 3;
  await refreshBoard();
  assert.equal(document.title, '(3) agent-handoff');
  needsCount = 0;
  await refreshBoard();
  assert.equal(document.title, 'agent-handoff');
  assert.equal(detailLoads, 1);
  for (const patch of [
    { active_label: 'Sending' }, { reasons: ['agent question'] }, { step_states: ['attention'] },
    { status: 'needs_user' }, { updated_at: '2026-12-01T00:00:05Z' }, { revision: 2 },
  ]) {
    const before = detailLoads;
    card = { ...card, ...patch };
    await refreshBoard();
    await refreshBoard();
    assert.equal(detailLoads, before + 1);
  }
  for (const field of [h('textarea'), h('input', { type: 'text' }), h('select')]) {
    panel.append(field);
    field.focus();
    card = { ...card, revision: card.revision + 1 };
    const before = detailLoads;
    await refreshBoard();
    await refreshBoard();
    assert.equal(detailLoads, before);
    $('detail-close').focus();
    await refreshBoard();
    assert.equal(detailLoads, before + 1);
  }

  // A board change while a drawer request is pending is kept until that request settles.
  let release;
  pause = new Promise((resolve) => { release = resolve; });
  const loading = api('/api/attempts/AT-1/reply', { method: 'POST' });
  const before = detailLoads;
  card = { ...card, revision: card.revision + 1 };
  await refreshBoard();
  assert.equal(detailLoads, before);
  release();
  await loading;
  pause = null;
  await refreshBoard();
  assert.equal(detailLoads, before + 1);

  // If editing begins after a refresh starts, its response must wait for the next poll too.
  const editing = h('textarea');
  panel.append(editing);
  pause = new Promise((resolve) => { release = resolve; });
  const started = new Promise((resolve) => { onDetailStart = resolve; });
  card = { ...card, revision: card.revision + 1 };
  const updating = refreshBoard();
  await started;
  assert.equal(detailLoads, before + 2);
  editing.focus();
  const previousRender = rendered;
  release();
  await updating;
  assert.equal(rendered, previousRender);
  pause = null;
  $('detail-close').focus();
  await refreshBoard();
  assert.equal(rendered, previousRender + 1);

  filters.needs = true;
  hiddenByFilter = true;
  card = { ...card, revision: card.revision + 1 };
  await refreshBoard();
  assert.equal(rendered, previousRender + 2);
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""")
