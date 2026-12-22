import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, WEB, extract


PRELUDE = r"""
const originalCreate = document.createElement;
document.createElement = (tag) => Object.assign(originalCreate(tag), {
  value: '', checked: false, disabled: false, hidden: false,
});
const findAll = (node, predicate) => [
  ...(predicate(node) ? [node] : []),
  ...(node.children || []).flatMap((child) => findAll(child, predicate)),
];
const byId = (node, id) => find(node, (child) => child.attrs?.id === id);
const button = (node, text) => find(node, (child) => child.tagName === 'button' && child.textContent === text);
const submit = (form) => form.listeners.submit({ preventDefault() {} });
const pending = new Map(), drafts = new Map(), selections = new Map();
const read = () => '', write = () => {};
let currentId;
let targets = [];
const calls = [], messages = [];
const live = (text) => messages.push(text);
let apiHandler;
const api = (...args) => apiHandler(...args);
const onBackdrop = () => false;
const loadDetail = async () => {};
const refreshBoard = async () => {};
const findCard = () => null;
const openDetail = async (...args) => calls.push(['open', ...args.slice(0, 2)]);
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class BatchCUiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        result = subprocess.run(
            ["node", "-"],
            input=DOM + PRELUDE
            + extract("function h(tag", "// Reading window.localStorage")
            + extract("function eventId()", "async function api(")
            + source + "(async () => {\n" + assertions
            + "\n})().catch((error) => { console.error(error); process.exitCode = 1; });",
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_add_step_submits_only_selected_approved_checks(self):
        self.run_node(extract("// Card form helpers", "document.addEventListener('visibilitychange'"), r"""
async function capture(path, options) {
  const { event_id, ...payload } = JSON.parse(options.body);
  calls.push([path, payload]);
}
apiHandler = capture;
const checks = [{ key: 'check:unit', label: 'Unit tests' }, { key: 'check:lint', label: 'Lint' }];
const form = renderAddStep('T-1', checks);
assert.match(form.textContent, /Run: Unit tests/);
assert.match(form.textContent, /Run: Lint/);
assert.equal(findAll(renderAddStep('T-1', []), (node) => node.attrs?.type === 'checkbox').length, 0);
const boxes = findAll(form, (node) => node.attrs?.type === 'checkbox');
assert.equal(boxes.length, 2);
boxes[1].checked = true;
byId(form, 'add-step-title').value = 'Review';
byId(form, 'add-step-role').value = 'implementer';
byId(form, 'add-step-acceptance').value = 'Read the notes';
await submit(form);
assert.deepEqual(calls, [['/api/tasks/T-1/steps', { title: 'Review', role: 'implementer', acceptance: [
  { text: 'Read the notes', check: 'human' }, { text: 'Lint', check: 'machine', command: 'check:lint' },
] }]]);
""")

    def test_card_templates_add_ordered_steps_without_dispatch(self):
        self.run_node(extract("// Card form helpers", "document.addEventListener('visibilitychange'"), r"""
const form = $('new-card-form');
$('new-card').close = function () { this.open = false; };
const check = { text: 'Unit tests', check: 'machine', command: 'check:unit' };
const build = ['/api/tasks/T-1/steps', { title: 'Build', role: 'implementer', acceptance: [check] }];
const verify = ['/api/tasks/T-1/steps', { title: 'Verify', role: 'verifier',
  acceptance: [{ text: 'Verdict attached', check: 'human' }] }];
const research = ['/api/tasks/T-1/steps', { title: 'Research', role: 'researcher', acceptance: [] }];
apiHandler = async (path, options) => {
  const { event_id, ...body } = options?.body ? JSON.parse(options.body) : {};
  if (options?.body) assert.ok(event_id);
  calls.push([path, body]);
  if (path === '/api/tasks') return { task_id: 'T-1', title: 'Example' };
  if (path === '/api/tasks/T-1') return { checks: [{ key: 'check:unit', label: 'Unit tests' }] };
  assert.equal(path, '/api/tasks/T-1/steps');
  return {};
};
for (const [template, steps] of [['empty', []], ['build-verify', [build, verify]],
  ['research-build-verify', [research, build, verify]]]) {
  calls.length = 0;
  $('new-card-title').value = 'Example';
  $('new-card-repo').value = 'R-1';
  $('new-card-folder').value = '';
  $('new-card-template').value = template;
  $('new-card').open = true;
  await submit(form);
  const expected = [['/api/tasks', { title: 'Example', repo_id: 'R-1' }]];
  if (steps.length) expected.push(['/api/tasks/T-1', {}], ...steps);
  assert.deepEqual(calls, [...expected, ['open', 'T-1', 'Example']]);
}
""")

    def test_verifier_isolation_defaults_and_requires_a_checked_diff(self):
        self.run_node(
            extract("function syncSelectTitle", "$('repo').addEventListener")
            + extract("function targetUnavailable(item)", "function renderComments("), r"""
targets = [{ kind: 'profile', label: 'Claude', session_ref: 'claude-ops' }];
for (const boardDiff of [false, true]) {
  const data = { task: { task_id: 'T-' + boardDiff }, steps: [
    { step_id: 'verify', title: 'Verify changes', position: 1, role: 'verifier' },
  ], artifacts: [
    { artifact_id: 'A-1', kind: 'diff', created_by: boardDiff ? 'board' : 'user', latest_version: 1 },
    { artifact_id: 'A-2', kind: 'plan', created_by: 'user', latest_version: 1 },
  ] };
  const section = renderDecision(data, { available: true });
  const step = byId(section, 'decision-step');
  step.value = 'verify';
  step.listeners.change();
  const target = byId(section, 'decision-target');
  target.value = '0';
  target.listeners.change();
  const isolation = byId(section, 'decision-isolation');
  assert.equal(isolation.value, boardDiff ? 'head_with_diffs' : 'none');
  assert.ok(isolation.children.some((option) => option.textContent === 'Own copy of the last commit plus the checked diffs'));
  isolation.value = 'head_with_diffs';
  isolation.listeners.change();
  assert.match(section.textContent, /own copy plus diffs/);
  const send = button(section, 'Save and send');
  assert.equal(send.disabled, false);
  const [diff, plan] = findAll(section, (node) => node.attrs?.type === 'checkbox');
  assert.equal(plan.checked, true);
  diff.checked = false;
  diff.listeners.change();
  assert.equal(send.disabled, true);
  const hint = find(section, (node) => node.tagName === 'p' && node.textContent === 'Check at least one diff under Options');
  assert.equal(hint.hidden, false);
  assert.equal(button(section, 'Save only').disabled, false);
  diff.checked = true;
  diff.listeners.change();
  assert.equal(send.disabled, false);
  assert.equal(hint.hidden, true);
}
""")

    def test_instruction_templates_fill_empty_text_by_role_and_preserve_edits(self):
        self.run_node(
            extract("function syncSelectTitle", "$('repo').addEventListener")
            + extract("function targetUnavailable(item)", "function renderComments("), r"""
const roles = ['implementer', 'verifier', 'researcher', 'planner', 'recorder', 'user'];
const steps = roles.map((role, position) => ({ role, position, title: 'Check totals', step_id: role }));
const data = { task: { task_id: 'T-1' }, artifacts: [], steps };
const section = renderDecision(data, { available: true });
const step = byId(section, 'decision-step'), textarea = byId(section, 'decision-text');
const choose = (role) => { step.value = role; step.listeners.change(); };
const expected = [
  'Do: Check totals.\nOnly change: <files or folders>.\nCheck: run the tests before you finish.\nFinish this turn with a short note; do not ask questions.',
  'Verify: Check totals against the attached diff.\nCheck scope, behaviour and tests; do not edit files.\nWrite a verdict table (criterion | pass/fail/inconclusive | evidence) and attach it as kind verdict.',
  /^Research: Check totals\.[^\n]+$/,
  /^Plan: Check totals\.[^\n]+$/,
  /^Record: Check totals\.[^\n]+$/,
  '',
];
for (const [index, role] of roles.entries()) {
  textarea.value = '';
  textarea.listeners.input();
  choose(role);
  if (expected[index] instanceof RegExp) assert.match(textarea.value, expected[index]);
  else assert.equal(textarea.value, expected[index]);
  textarea.value = 'My own text';
  textarea.listeners.input();
  choose(roles[(index + 1) % roles.length]);
  assert.equal(textarea.value, 'My own text');
  choose('');
}
""")

    def test_quick_send_checks_repo_and_pool_before_ordered_dispatch(self):
        self.run_node(
            extract("function targetUnavailable(item)", "function renderComments(")
            + extract("// Card form helpers", "document.addEventListener('visibilitychange'"), r"""
const form = $('quick-send');
const input = $('quick-send-text');
const send = $('quick-send-submit');
const repo = $('repo');
let pool = null;
let available = true;
apiHandler = async (path, options) => {
  assert.equal(send.disabled, true);
  assert.equal(input.disabled, true);
  const { event_id, ...body } = options?.body ? JSON.parse(options.body) : {};
  if (options?.body) assert.ok(event_id);
  calls.push([path, body]);
  if (path === '/api/targets') return { available, note: 'Orca unavailable', targets: pool ? [pool] : [] };
  if (path === '/api/tasks') return { task_id: 'T-7' };
  if (path === '/api/tasks/T-7') return { checks: [{ key: 'check:unit', label: 'Unit tests' }] };
  if (path === '/api/tasks/T-7/steps') return { step_id: 'S-2' };
  assert.equal(path, '/api/tasks/T-7/dispatch');
  return {};
};
input.value = 'A'.repeat(80) + ' and the rest of the instructions';
repo.value = '';
await submit(form);
assert.equal(document.activeElement, repo);
assert.deepEqual(calls, []);
assert.equal(messages.at(-1), 'Pick a repository first');
repo.value = 'R-1';
await submit(form);
assert.deepEqual(calls.splice(0), [['/api/targets', {}]]);
assert.match(messages.at(-1), /antigravity.*unavailable/i);
pool = { kind: 'profile', session_ref: 'pool:antigravity', adapter: 'orca-orchestration',
  tiers: true, usable: false, note: 'All accounts paused' };
await submit(form);
assert.deepEqual(calls.splice(0), [['/api/targets', {}]]);
assert.match(messages.at(-1), /All accounts paused/);
pool.usable = true;
available = false;
await submit(form);
assert.deepEqual(calls.splice(0), [['/api/targets', {}]]);
assert.match(messages.at(-1), /Orca unavailable/);
available = true;
const text = input.value;
await Promise.all([submit(form), submit(form)]);
assert.deepEqual(calls, [
  ['/api/targets', {}],
  ['/api/tasks', { title: 'A'.repeat(80), repo_id: 'R-1' }],
  ['/api/tasks/T-7', {}],
  ['/api/tasks/T-7/steps', { title: 'Do it', role: 'implementer', acceptance: [
    { text: 'Unit tests', check: 'machine', command: 'check:unit' },
  ] }],
  ['/api/tasks/T-7/dispatch', { step_id: 'S-2', text, target: {
    adapter: 'orca-orchestration', session_ref: 'pool:antigravity', isolation: 'head', tier: 'auto',
  } }],
  ['open', 'T-7', 'A'.repeat(80)],
]);
assert.equal(messages.at(-1), 'Sent to T-7');
assert.equal(input.value, '');
assert.equal(send.disabled, false);
assert.equal(input.disabled, false);
""")

    def test_apply_requires_newer_verdict_and_reports_server_result(self):
        self.run_node(extract("function renderArtifact", "// A target is a live terminal"), r"""
const diff = { artifact_id: 'A/1', kind: 'diff', name: 'Changes', created_by: 'board', latest_version: 2,
  versions: [{ version: 1, created_at: '2026-12-01T00:00:00Z' },
    { version: 2, created_at: '2026-12-01T00:02:00Z' }], actions: [] };
const verdict = (created_at) => ({ kind: 'verdict', latest_version: 1, versions: [{ version: 1, created_at }] });
const newer = verdict('2026-12-01T00:03:00Z');
const apply = (artifact, artifacts, reasons = []) => button(renderArtifact(artifact, { artifacts, task: { reasons } }),
  'Apply to my checkout');
assert.equal(apply(diff, []), undefined);
assert.equal(apply(diff, [verdict('2026-12-01T00:01:00Z')]), undefined);
assert.equal(apply(diff, [verdict('2026-12-01T00:02:00Z')]), undefined);
assert.equal(apply({ ...diff, created_by: 'user' }, [newer]), undefined);
assert.equal(apply({ ...diff, kind: 'plan' }, [newer]), undefined);
assert.equal(apply(diff, [{ ...newer, verdict_reason_count: 1 }], ['verdict: 1 of 3 criteria failed']), undefined);
assert.ok(apply(diff, [{ ...newer, verdict_reason_count: 0 }], ['verdict has no per-criterion lines']));
assert.ok(apply(diff, [newer], ['A decision is needed']));

let error = Object.assign(new Error('1 checkout path(s) have overlapping uncommitted changes: app.js'), { code: 'checkout_not_clean' });
apiHandler = async (path, options) => {
  calls.push([path, options.method, JSON.parse(options.body).event_id]);
  if (error) throw error;
  return { applied: true, files: ['app.js', 'style.css'], message: 'Other uncommitted changes were left alone.' };
};
const control = apply(diff, [newer]);
await control.listeners.click();
assert.equal(messages.at(-1), '1 checkout path(s) have overlapping uncommitted changes: app.js');
assert.equal(control.disabled, false);
error = Object.assign(new Error('Patch conflicts with checkout'), { code: 'diff_does_not_apply' });
await control.listeners.click();
assert.equal(messages.at(-1), 'Patch conflicts with checkout');
error = null;
await Promise.all([control.listeners.click(), control.listeners.click()]);
assert.equal(messages.at(-1), 'Applied 2 file(s). Other uncommitted changes were left alone.');
assert.equal(calls.length, 3);
assert.deepEqual(calls[0].slice(0, 2), ['/api/artifacts/A%2F1/versions/2/apply', 'POST']);
assert.ok(calls[0][2]);
assert.deepEqual(calls[2], calls[0]);
""")

    def test_verdict_acceptance_renders_only_for_review_and_sends_optional_note(self):
        self.run_node(
            extract("// Relative time", "// End relative time")
            + extract("function renderArtifact", "// A target is a live terminal"), r"""
const textPreviewButton = () => h('button', { text: 'Preview' });
const verdict = { artifact_id: 'A-7', name: 'visual.md', kind: 'verdict', latest_version: 2,
  actions: ['open_text'], verdict_reason: 'verdict: 1 of 2 criteria failed', accepted: null };
const accepted = { ...verdict, accepted: { by: 'user', at: '2026-12-01T00:00:00Z', note: 'Reviewed' } };
assert.equal(button(renderArtifact({ ...verdict, verdict_reason: null }), 'Accept verdict'), undefined);
assert.equal(button(renderArtifact({ ...verdict, kind: 'plan' }), 'Accept verdict'), undefined);
const acceptedView = renderArtifact(accepted);
assert.equal(button(acceptedView, 'Accept verdict'), undefined);
assert.match(acceptedView.textContent, /Accepted by you · .+/);

const view = renderArtifact(verdict);
assert.ok(button(view, 'Preview'));
const control = button(view, 'Accept verdict');
control.listeners.click();
let form = find(view, (node) => node.tagName === 'form');
assert.ok(form);
button(form, 'Cancel').listeners.click();
assert.equal(find(view, (node) => node.tagName === 'form'), undefined);
control.listeners.click();
form = find(view, (node) => node.tagName === 'form');
find(form, (node) => node.tagName === 'textarea').value = ' Reviewed light and dark ';
currentId = 'T-1';
apiHandler = async (path, options) => { calls.push([path, options.method, JSON.parse(options.body)]); };
await Promise.all([submit(form), submit(form)]);
assert.equal(calls.length, 1);
assert.deepEqual(calls[0].slice(0, 2), ['/api/artifacts/A-7/versions/2/accept', 'POST']);
assert.equal(calls[0][2].note, 'Reviewed light and dark');
assert.ok(calls[0][2].event_id);
""")

    def test_verdict_acceptance_displays_labels_as_text_with_the_existing_time(self):
        self.run_node(
            extract("// Relative time", "// End relative time")
            + extract("function renderVerdictAcceptance", "const acceptingVerdicts"), r"""
const at = '2026-12-01T00:00:00Z';
Date.now = () => Date.parse('2026-12-01T00:05:00Z');
const labels = [
  'Accepted by you',
  'Accepted by the coordinator',
  'Superseded by A-9 v3',
  "Accepted by coordinator on your behalf: 'ok to ship'",
  'Accepted (source not recorded)',
  "Accepted by coordinator on your behalf: '<script>alert(1)</script>'",
];
for (const label of [...labels, undefined]) {
  const artifact = { accepted: { at } };
  if (label !== undefined) artifact.accepted_label = label;
  const actions = h('div');
  renderVerdictAcceptance(artifact, '', actions);

  const [meta] = actions.children;
  const [labelText, time] = meta.children;
  const expected = label ?? 'Accepted by you';
  assert.ok(labelText instanceof Text, expected);
  assert.equal(labelText.textContent, expected + ' · ');
  assert.equal(meta.textContent, expected + ' · 5 min ago');
  assert.equal(time.tagName, 'time');
  assert.equal(time.attrs.dateTime, at);
  assert.equal(time.attrs.title, at);
  assert.equal(time.textContent, '5 min ago');
}
""")

    def test_toolbar_and_card_markup_offer_the_requested_controls(self):
        markup = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertIn('aria-controls="quick-send">Quick send</button>', markup)
        self.assertIn('placeholder="Describe a small job"', markup)
        self.assertIn('for="new-card-template">Template</label>', markup)
        for label in ("Empty", "Build + verify", "Research → build → verify"):
            self.assertIn(f">{label}</option>", markup)
