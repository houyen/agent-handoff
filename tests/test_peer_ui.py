"""Peer steps on the page: waiting, pairing, the message thread, allowing more messages and shared-file warnings."""

import shutil
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_step_edit_ui as base


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PeerUiTest(unittest.TestCase):
    run_node = base.StepEditUiTest.run_node

    def test_a_waiting_agent_reads_as_waiting_and_not_as_a_problem(self):
        self.run_node(r"""
const waiting = { state: 'accepted', label: 'Accepted', peer: { status: 'waiting', position: 2 } };
const working = { state: 'running', label: 'Running', peer: { status: 'working', position: 1 }, target: { session_ref: 'agy@x' } };
assert.deepEqual(attemptStatus(waiting), ['waiting', 'Waiting for step 2']);
assert.deepEqual(attemptStatus(working), ['running', 'Running']);
assert.deepEqual(attemptStatus({ ...waiting, messages: [{ type: 'question' }] }), ['attention', 'Question']);
assert.deepEqual(reasonStatus('step 1: used all its 5 messages to the other step'), ['attention', 'More messages?']);
const row = (position, attempt, extras = {}) => ({ step_id: 'S' + position, position, role: 'implementer', title: 't',
  intent: { attempts: [attempt] }, ...extras });
assert.equal(nextAction({ steps: [row(1, waiting), row(2, working)] }).text, 'Step 2 is running (agy)');
assert.equal(nextAction({ steps: [row(1, waiting)] }).text, 'Step 1 is waiting for step 2');
const more = nextAction({ steps: [row(1, waiting), row(2, working, { peer_usage: { wants_more: true } })] });
assert.deepEqual([more.text, more.kind, more.stepId], ['Step 2 wants to send more messages', 'show', 'S2']);
""")

    def test_once_one_step_of_a_pair_runs_the_page_offers_to_send_the_other(self):
        self.run_node(r"""
const one = { step_id: 'S1', position: 1, role: 'implementer', title: 'a', peer_step_id: 'S2',
  intent: { attempts: [{ state: 'running', label: 'Running', target: { session_ref: 'agy@x' } }] } };
const two = { step_id: 'S2', position: 2, role: 'implementer', title: 'b', peer_step_id: 'S1' };
const action = nextAction({ steps: [one, two] });
assert.deepEqual([action.text, action.kind, action.stepId],
  ['Send step 2 too: the step it works with has started', 'send', 'S2']);
const progress = [one, two].map(stepProgress);
assert.equal(renderStepSendLabel(two, progress[0], peerToSend(progress)), 'Send step 2');
const alone = [{ ...one, peer_step_id: null }, { ...two, peer_step_id: null }].map(stepProgress);
assert.equal(peerToSend(alone), undefined);
one.intent.attempts[0].messages = [{ type: 'question', message_id: 'M' }];
assert.equal(nextAction({ steps: [one, two] }).kind, 'answer');
""")

    def test_two_unsent_steps_are_paired_and_the_pair_undone_from_the_step(self):
        self.run_node(r"""
(async () => {
  const one = step(full, { step_id: 'T-1.S1', position: 1, title: 'Write API' });
  const two = step(full, { step_id: 'T-1.S2', position: 2, title: 'Use API' });
  const check = step(full, { step_id: 'T-1.S3', position: 3, role: 'verifier' });
  const sent = step(titleOnly, { step_id: 'T-1.S4', position: 4 });
  const steps = [one, two, check, sent];
  assert.deepEqual(peerCandidates(one, steps).map((item) => item.position), [2]);
  assert.deepEqual(peerCandidates(check, steps), []);
  assert.deepEqual(peerCandidates(sent, steps), []);
  const open = (item, list) => { const node = renderStepEdit(item, 'T-1', list); click(node, 'Edit'); return node; };
  const node = open(one, steps);
  click(node, 'Pair with a step');
  await submit(node);
  assertPost('steps/T-1.S1/peer', { with: 'T-1.S2' });
  const paired = [{ ...one, peer_step_id: 'T-1.S2' }, { ...two, peer_step_id: 'T-1.S1' }];
  const undo = open(paired[0], paired);
  assert.equal(buttons(undo).some((item) => item.textContent === 'Pair with a step'), false);
  await click(undo, 'Undo pair');
  assertPost('steps/T-1.S1/peer', { with: null });
  const begun = [paired[0], { ...paired[1], edit: titleOnly }];
  assert.equal(buttons(open(begun[0], begun)).some((item) => item.textContent === 'Undo pair'), false);
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_the_thread_says_who_wrote_to_whom_and_whether_it_arrived_as_plain_text(self):
        self.run_node(r"""
const hostile = '<img src=x onerror=alert(1)>';
const steps = [{ step_id: 'S1', position: 1 }, { step_id: 'S2', position: 2 }];
const message = (state, reason = null) => ({ from_step_id: 'S1', to_step_id: 'S2', state, reason, body: hostile,
  created_at: '2026-12-23T13:36:28+00:00' });
const node = renderPeerMessages([message('sent')], steps);
assert.match(node.textContent, /Step 1 to step 2/);
assert.ok(node.textContent.includes(hostile));
assert.equal(all(node, (item) => item.tagName === 'img').length, 0);
const label = (...args) => peerMessageStatus(message(...args), 2)[1];
assert.deepEqual(['sent', 'waiting', 'sending', 'unknown_sent'].map((state) => label(state)),
  ['Sent', 'Waiting to be sent', 'Sending', 'Not sure it arrived']);
assert.equal(label('undeliverable', 'peer_finished'), 'Not sent: step 2 had already ended');
assert.equal(label('undeliverable', 'task_not_found'), 'Not sent: refused');
""")

    def test_allowing_more_messages_posts_once_per_click(self):
        self.run_node(r"""
(async () => {
  const node = renderPeerLimit(step(titleOnly, { peer_usage: { limit: 5 } }), { position: 1 }, 'T-1');
  assert.match(node.textContent, /used all 5 messages to step 1/);
  await click(node, 'Allow 5 more');
  assertPost('steps/T-1.S2/peer-allow', { extra: 5 });
  assert.equal(calls.length, 1);
  assert.equal(button(node, 'Allow 5 more').disabled, false);
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_shared_files_warning_shows_in_steps_section_and_caps_long_lists(self):
        self.run_node(r"""
const one = step(titleOnly, { step_id: 'T-1.S1', position: 1, title: 'Server', peer_step_id: 'T-1.S2' });
const two = step(titleOnly, { step_id: 'T-1.S2', position: 2, title: 'Page', peer_step_id: 'T-1.S1' });
const stepsSection = () => find($('detail-content'),
  (node) => node.tagName === 'section' && find(node, (child) => child.tagName === 'h3' && child.textContent === 'Steps'));

renderDetail({ ...dataFor([one, two]), peer_overlaps: [] }, { available: true });
assert.equal(find(stepsSection(), (node) => byClass(node, 'peer-overlap')), undefined);

renderDetail(dataFor([one, two]), { available: true });
assert.equal(find(stepsSection(), (node) => byClass(node, 'peer-overlap')), undefined);
assert.equal(renderPeerOverlaps([]), null);
assert.equal(renderPeerOverlaps(undefined), null);
assert.equal(renderPeerOverlaps([{ step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2], files: [], unreadable: false }]), null);

renderDetail({
  ...dataFor([one, two]),
  peer_overlaps: [{ step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2], files: ['src/app.py'], unreadable: false }],
}, { available: true });
const single = find(stepsSection(), (node) => byClass(node, 'peer-overlap'));
assert.ok(single);
assert.match(single.textContent, /Steps 1 and 2 changed the same file/);
assert.match(single.textContent, /Join the two diffs by hand/i);
assert.deepEqual(all(single, (node) => node.tagName === 'li').map((node) => node.textContent), ['src/app.py']);
assert.doesNotMatch(single.textContent, /more file/);

const five = renderPeerOverlaps([{
  step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2],
  files: ['a.py', 'b.py', 'c.py', 'd.py', 'e.py'], unreadable: false,
}]);
assert.deepEqual(all(five, (node) => node.tagName === 'li').map((node) => node.textContent),
  ['a.py', 'b.py', 'c.py', 'd.py', 'e.py']);
assert.doesNotMatch(five.textContent, /more file/);

const six = renderPeerOverlaps([{
  step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2],
  files: ['a.py', 'b.py', 'c.py', 'd.py', 'e.py', 'f.py'], unreadable: false,
}]);
assert.deepEqual(all(six, (node) => node.tagName === 'li').map((node) => node.textContent),
  ['a.py', 'b.py', 'c.py', 'd.py', 'e.py']);
assert.match(six.textContent, /And 1 more file\./);
assert.ok(!six.textContent.includes('f.py'));

const seven = renderPeerOverlaps([{
  step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2],
  files: ['f1.py', 'f2.py', 'f3.py', 'f4.py', 'f5.py', 'f6.py', 'f7.py'], unreadable: false,
}]);
assert.match(seven.textContent, /Steps 1 and 2 changed the same 7 files/);
assert.deepEqual(all(seven, (node) => node.tagName === 'li').map((node) => node.textContent),
  ['f1.py', 'f2.py', 'f3.py', 'f4.py', 'f5.py']);
assert.match(seven.textContent, /And 2 more files\./);
assert.ok(!seven.textContent.includes('f6.py'));
assert.ok(!seven.textContent.includes('f7.py'));

const pairs = renderPeerOverlaps([
  { step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2], files: ['a.py'], unreadable: false },
  { step_ids: ['T-1.S3', 'T-1.S4'], positions: [3, 4], files: ['b.py', 'c.py'], unreadable: false },
]);
assert.equal(all(pairs, (node) => byClass(node, 'peer-overlap')).length, 2);
assert.match(pairs.textContent, /Steps 1 and 2/);
assert.match(pairs.textContent, /Steps 3 and 4/);
""")

    def test_unreadable_overlap_and_hostile_filenames_render_as_plain_text(self):
        self.run_node(r"""
const hostile = '<img src=x onerror=alert(1)>';
const spaced = 'docs/my notes.md';
const safe = renderPeerOverlaps([{
  step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2],
  files: [hostile, spaced], unreadable: false,
}]);
assert.deepEqual(all(safe, (node) => node.tagName === 'li').map((node) => node.textContent), [hostile, spaced]);
assert.equal(all(safe, (node) => node.tagName === 'img').length, 0);

const one = step(titleOnly, { step_id: 'T-1.S1', position: 1, title: 'Server', peer_step_id: 'T-1.S2' });
const two = step(titleOnly, { step_id: 'T-1.S2', position: 2, title: 'Page', peer_step_id: 'T-1.S1' });
renderDetail({
  ...dataFor([one, two]),
  peer_overlaps: [{ step_ids: ['T-1.S1', 'T-1.S2'], positions: [1, 2], files: [], unreadable: true }],
}, { available: true });
const stepsSection = find($('detail-content'),
  (node) => node.tagName === 'section' && find(node, (child) => child.tagName === 'h3' && child.textContent === 'Steps'));
const warning = find(stepsSection, (node) => byClass(node, 'peer-overlap'));
assert.ok(warning);
assert.match(warning.textContent, /Could not compare the changes of steps 1 and 2/i);
assert.match(warning.textContent, /by hand/i);
assert.equal(all(warning, (node) => node.tagName === 'li').length, 0);
""")


if __name__ == "__main__":
    unittest.main()
