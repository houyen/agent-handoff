import re
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, WEB, extract


class InboxSourceTest(unittest.TestCase):
    def test_messages_block_is_wired_into_step_and_uses_safe_dom(self):
        source = (WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn("if (latest.messages?.length) children.push(renderMessages(latest, replies));", source)
        self.assertIn("/reply", source)
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\("):
            self.assertIsNone(re.search(pattern, source), pattern)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class InboxBehaviourTest(unittest.TestCase):
    def run_node(self, assertions):
        source = (WEB / "app.js").read_text(encoding="utf-8")

        def slice_of(start, end):
            begin = source.index(start)
            return source[begin:source.index(end, begin)]

        code = (
            slice_of("function h(tag", "// Reading window.localStorage")
            + slice_of("function eventId()", "async function api(")
            + slice_of("function reasonStatus(", "function statusIcon(")
            + slice_of("// Mailbox messages", "// End Mailbox messages")
        )
        prelude = r"""
const origCreate = document.createElement;
document.createElement = (tag) => {
  const el = origCreate(tag);
  if (tag === 'textarea' || tag === 'input') el.value = '';
  if (tag === 'button' || tag === 'textarea') el.disabled = false;
  el.hidden = false;
  return el;
};
const pending = new Map();
let currentId = 'T-12';
const calls = [];
let nextError = null;
async function api(path, options) {
  calls.push({ kind: 'api', path, method: options.method, body: JSON.parse(options.body) });
  if (nextError) throw nextError;
  return { replied: true, messages: [] };
}
const live = (message) => calls.push({ kind: 'live', message });
async function loadDetail(id, banner) { calls.push({ kind: 'loadDetail', id, banner: banner ?? null }); }
function refreshBoard() { calls.push({ kind: 'refreshBoard' }); }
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

    def test_reason_status_recognizes_question_and_escalation(self):
        self.run_node(r"""
assert.deepEqual(reasonStatus('step 2: agent question: Which branch?'), ['attention', 'Question']);
assert.deepEqual(reasonStatus('step 2: agent escalation: Worker lost without reporting'), ['attention', 'Escalation']);
assert.deepEqual(reasonStatus('step 2: the agent paused, no result yet'), ['attention', 'Agent paused']);
assert.deepEqual(attemptStatus({ state: 'running', label: 'Running', messages: [{ type: 'escalation', subject: 'Worker stopped without reporting' }] }), ['attention', 'Agent paused']);
assert.deepEqual(attemptStatus({ state: 'running', label: 'Running', messages: [{ type: 'question' }] }), ['attention', 'Question']);
assert.deepEqual(attemptStatus({ state: 'running', label: 'Running', messages: [{ type: 'escalation' }] }), ['attention', 'Escalation']);
""")

    def test_a_screen_before_the_start_is_answered_in_the_terminal_not_here(self):
        self.run_node(r"""
const message = { message_id: 'm1', type: 'escalation', subject: 'Worker needs a person before it can start', body: 'Trust this repository?' };
const waiting = { attempt_id: 'AT-1', state: 'unknown_sent', label: 'Needs you in its terminal', messages: [message] };
assert.deepEqual(attemptStatus(waiting), ['attention', 'Needs you in its terminal']);
const node = renderMessages(waiting);
assert.match(node.textContent, /Needs you in its terminal/);
assert.match(node.textContent, /Trust this repository/);
assert.doesNotMatch(node.textContent, /Escalation|Send reply/);
assert.equal(find(node, (n) => n.tagName === 'textarea'), undefined);
assert.deepEqual(reasonStatus('step 1: the agent has not started: answer the question in its Orca terminal'), ['attention', 'Agent not started']);
// Once the agent works, the same notice can only be cleared by a reply.
assert.ok(find(renderMessages({ ...waiting, state: 'running' }), (n) => n.tagName === 'textarea'));
""")

    def test_render_messages_escapes_html_submits_reply_and_handles_errors(self):
        self.run_node(r"""
(async () => {
  const hostile = '<script>alert(1)</script><img src=x onerror=alert(2)>';
  const node = renderMessages({
    attempt_id: 'AT/38',
    messages: [
      { message_id: 'msg_q1', type: 'question', subject: hostile, body: `Answer ${hostile}`, created_at: '2026-12-01T10:00:00Z' },
      { message_id: 'msg_e1', type: 'escalation', subject: 'Worker stopped without reporting', body: 'Dispatch still open.' },
    ],
  });
  assert.equal(find(node, (n) => n.tagName === 'script'), undefined);
  assert.equal(find(node, (n) => n.tagName === 'img'), undefined);
  assert.ok(node.textContent.includes(hostile));

  const cards = findAll(node, (n) => byClass(n, 'message-card'));
  assert.equal(cards.length, 2);
  assert.match(cards[0].textContent, /Question/);
  assert.match(cards[1].textContent, /Agent paused/);
  assert.doesNotMatch(cards[1].textContent, /Escalation|without reporting/);

  // Question reply flow: disabled until text is entered, disables during send, reloads detail & board.
  const qInput = find(cards[0], (n) => n.tagName === 'textarea');
  const qButton = find(cards[0], (n) => n.tagName === 'button');
  assert.equal(qButton.disabled, true);
  qInput.value = '   ';
  qInput.listeners.input();
  assert.equal(qButton.disabled, true);
  qInput.value = 'Use main branch';
  qInput.listeners.input();
  assert.equal(qButton.disabled, false);

  await qButton.listeners.click();
  assert.equal(calls.length, 4);
  assert.equal(calls[0].path, '/api/attempts/AT%2F38/reply');
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].body.message_id, 'msg_q1');
  assert.equal(calls[0].body.body, 'Use main branch');
  assert.ok(calls[0].body.event_id);
  assert.deepEqual(calls.slice(1), [
    { kind: 'live', message: 'Reply sent' },
    { kind: 'loadDetail', id: 'T-12', banner: null },
    { kind: 'refreshBoard' },
  ]);

  // Escalation reply flow: transient failure re-enables button and preserves event_id on retry.
  calls.splice(0);
  const eInput = find(cards[1], (n) => n.tagName === 'textarea');
  const eButton = find(cards[1], (n) => n.tagName === 'button');
  eInput.value = 'Please continue';
  eInput.listeners.input();
  nextError = Object.assign(new Error('temporary'), { code: 'internal_error' });
  await eButton.listeners.click();
  assert.equal(eButton.disabled, false);
  const firstEventId = calls[0].body.event_id;
  nextError = null;
  await eButton.listeners.click();
  assert.equal(calls[1].body.event_id, firstEventId);
  assert.equal(calls[1].body.message_id, 'msg_e1');

  // already_replied reloads detail with the server's message and refreshes board.
  calls.splice(0);
  nextError = Object.assign(new Error('this message was already answered'), { code: 'already_replied' });
  const fresh = renderMessages({
    attempt_id: 'AT-39',
    messages: [{ message_id: 'msg_q2', type: 'question', subject: 'Q', body: 'Body' }],
  });
  const fInput = find(fresh, (n) => n.tagName === 'textarea');
  const fButton = find(fresh, (n) => n.tagName === 'button');
  fInput.value = 'Reply';
  fInput.listeners.input();
  await fButton.listeners.click();
  assert.deepEqual(calls.slice(1), [
    { kind: 'loadDetail', id: 'T-12', banner: 'this message was already answered' },
    { kind: 'refreshBoard' },
  ]);
})().catch((err) => { console.error(err); process.exit(1); });
""")


if __name__ == "__main__":
    unittest.main()
