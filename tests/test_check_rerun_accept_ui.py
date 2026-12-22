import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CheckActionsUiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        helper = extract("function h(tag", "// Reading window.localStorage")
        result = subprocess.run(
            ["node", "-"], input=DOM + helper + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_machine_check_can_be_rerun_or_accepted_with_a_note(self):
        self.run_node(
            extract("function renderStep", "function renderStalled")
            + extract("function failedCheckOutput", "function closeSessionControls")
            + extract("function acceptanceLine", "function modelChoiceText"),
            r"""
const attemptStatus = () => ['done', 'Succeeded'];
const statusLabel = () => null, statusIcon = () => null, modelChoiceText = () => null;
const currentId = 'T-1', drawerRefresh = { id: currentId, due: false };
const pending = new Map(), calls = [];
const refreshBoard = () => {};
const actionId = () => 'event-1';
const accepted = { status: 'accepted', exit: 2, tail: '<script>failure</script>', accepted: { by: 'user' } };
const api = async (...args) => {
  calls.push(args);
  return args[0].endsWith('/accept') ? accepted : { status: 'pending', runs_in: 'checkout' };
};
const loadDetail = async () => {};
const live = () => {};
const failed = { status: 'failed', exit: 2, tail: accepted.tail };
const machine = { text: 'Tests', check: 'machine', run: ['tests'] };
const row = (check, item = machine, state = 'succeeded') => {
  const step = renderStep({ position: 1, title: 'Build', role: 'implementer', acceptance: [item],
    intent: { attempts: [{ state, attempt_id: 'AT/1', checks: [check] }] } });
  return find(step, (node) => byClass(node, 'acceptance-item'));
};
const button = (node, text) => find(node, (child) => child.tagName === 'button' && child.textContent === text);
const output = (node) => find(node, (child) => child.tagName === 'pre');
async function test() {
  for (const [check, item, state] of [
    [failed, { text: 'Review', check: 'human' }], [failed, { text: 'Check', check: 'machine' }],
    [failed, machine, 'running'], [accepted], [{ status: 'passed' }], [{ status: 'pending' }],
  ]) {
    const itemRow = row(check, item, state);
    assert.equal(button(itemRow, 'Run again'), undefined);
    assert.equal(button(itemRow, 'Accept'), undefined);
  }
  const rerun = row(failed);
  await button(rerun, 'Run again').listeners.click();
  assert.deepEqual(calls.shift(), ['/api/attempts/AT%2F1/checks/0/rerun',
    { method: 'POST', body: '{"event_id":"event-1"}' }]);
  assert.match(rerun.textContent, /… Checking/);
  assert.match(rerun.textContent, /Runs in your checkout/);
  assert.equal(output(rerun), undefined);
  const pendingRow = row({ status: 'pending', runs_in: 'checkout' });
  assert.match(pendingRow.textContent, /Runs in your checkout/);

  const review = row(failed);
  const accept = button(review, 'Accept');
  accept.listeners.click();
  const input = document.activeElement;
  assert.equal(input.tagName, 'input');
  button(review, 'Cancel').listeners.click();
  assert.equal(calls.length, 0);
  assert.equal(document.activeElement, accept);
  accept.listeners.click();
  document.activeElement.value = '  Reviewed locally  ';
  const form = find(review, (node) => node.tagName === 'form');
  await form.listeners.submit({ preventDefault() {} });
  const [path, options] = calls.shift();
  assert.equal(path, '/api/attempts/AT%2F1/checks/0/accept');
  assert.equal(options.method, 'POST');
  assert.deepEqual(JSON.parse(options.body), { event_id: 'event-1', note: 'Reviewed locally' });
  const finished = row(accepted);
  assert.match(finished.textContent, /✓ Accepted \(failed, exit 2\)/);
  assert.equal(output(finished).textContent, '<script>failure</script>');
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )

    def test_next_action_shows_the_step_with_the_failed_check(self):
        self.run_node(extract("function renderDetail", "function nullNode"), r"""
const step = { step_id: 'S-1', position: 1, role: 'implementer', intent: { attempts: [
  { state: 'succeeded', checks: [{ status: 'failed' }] },
] } };
const next = nextAction({ steps: [step] });
assert.equal(next.text, 'Step 1: check failed');
const target = $('step-S-1');
target.scrollIntoView = () => { target.scrolled = true; };
const line = renderNextAction(next, [step], () => assert.fail('Show must scroll'));
const show = find(line, (node) => node.tagName === 'button');
assert.equal(show.textContent, 'Show');
show.listeners.click();
assert.equal(target.scrolled, true);
assert.equal(renderStepSendLabel(step, stepProgress(step)), null);
step.intent.attempts[0].checks[0].status = 'accepted';
assert.equal(nextAction({ steps: [step] }).text, 'All steps done');
""")

    def test_a_hand_done_step_of_any_role_counts_as_done(self):
        self.run_node(extract("function renderDetail", "function nullNode"), r"""
const hand = { step_id: 'S-1', position: 1, role: 'implementer', done: { at: 't', note: 'did it by hand' },
  intent: null };
assert.equal(stepProgress(hand).done, true);
const open = { step_id: 'S-2', position: 2, role: 'implementer', done: null, intent: null };
assert.equal(stepProgress(open).done, false);
assert.equal(nextAction({ steps: [hand] }).text, 'All steps done');
""")

    def test_accept_result_is_a_drawer_action_with_a_note_and_confirmation(self):
        self.run_node(
            extract("function renderStep", "function renderStalled")
            + extract("function attemptStatus", "function holdLabel")
            + extract("function stepProgress", "function nextAction"),
            r"""
const currentId = 'T-1', drawerRefresh = { id: currentId, due: false }, pending = new Map();
const statusIcon = () => null;
const statusLabel = ([tone, label]) => h('span', { text: label });
const modelChoiceText = () => null, relativeTime = (at) => at;
const loadDetail = async () => {}, refreshBoard = () => {}, live = () => {};
const actionId = () => 'event-1', calls = [];
const api = async (...args) => { calls.push(args); };
const failed = { state: 'failed', label: 'Failed', attempt_id: 'AT/1', can_accept_result: true, can_resend: true };
const step = (...attempts) => ({ step_id: 'S-1', title: 'Build', role: 'implementer', intent: { attempts } });
const button = (node, text) => find(node, (child) => child.tagName === 'button' && child.textContent === text);
async function test() {
  const row = renderStep(step(failed));
  const opener = button(row, 'Accept result');
  assert.ok(button(row, 'Send again'));
  opener.listeners.click();
  assert.match(row.textContent, /count as done/);
  assert.match(row.textContent, /working copy will be removed after its changes are saved/);
  assert.equal(document.activeElement.attrs['aria-label'], 'Optional note');
  button(row, 'Cancel').listeners.click();
  assert.equal(document.activeElement, opener);
  opener.listeners.click();
  document.activeElement.value = '  Reviewed locally  ';
  const form = find(row, (node) => node.tagName === 'form');
  await form.listeners.submit({ preventDefault() {} });
  assert.deepEqual(calls, [['/api/attempts/AT%2F1/accept-result', {
    method: 'POST', body: '{"note":"Reviewed locally","event_id":"event-1"}',
  }]]);
  const accepted = { ...failed, can_accept_result: false,
    result_accepted: { at: '2026-12-14T00:00:00Z', note: 'Reviewed locally' } };
  assert.equal(stepProgress(step(accepted)).done, true);
  assert.equal(failedAttempt(accepted), false);
  const done = renderStep(step(accepted), null, null, [], new Set());
  assert.match(done.textContent, /Failed, result accepted/);
  assert.match(done.textContent, /Reviewed locally/);
  assert.equal(find(done, (node) => node.tagName === 'time').attrs.dateTime, accepted.result_accepted.at);
  assert.equal(button(done, 'Accept result'), undefined);
  assert.equal(button(renderStep(step(failed, { state: 'running' })), 'Accept result'), undefined);
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )
