import re
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, WEB, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class KanbanRound3UiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        helper = extract("function h(tag", "// Reading window.localStorage")
        result = subprocess.run(
            ["node", "-"], input=DOM + helper + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_attempt_controls_post_to_the_right_endpoints_and_reload(self):
        self.run_node(
            extract("function renderSession", "async function resend")
            + r"""
let currentId = 'T-1';
let errorCode;
const calls = [];
const live = (message) => calls.push(['live', message]);
const loadDetail = async (...args) => calls.push(['detail', ...args]);
const api = async (...args) => {
  calls.push(['api', ...args]);
  if (errorCode) throw Object.assign(new Error('No longer supervised'), { code: errorCode });
};
const session = { keep_open_requested: true, released: false, reusable: false, can_keep_open: false };
const button = (node, text) => find(node, (item) => item.tagName === 'button' && item.textContent === text);
async function test() {
  const view = renderSession({ attempt_id: 'AT/1', state: 'succeeded', session });
  const undo = button(view, 'Let it close again');
  await undo.listeners.click();
  assert.deepEqual(calls.splice(0), [
    ['api', '/api/attempts/AT%2F1/keep-open/undo', { method: 'POST', body: '{}' }],
    ['live', 'Keep-open request undone'], ['detail', 'T-1'],
  ]);
  for (const [code, message] of [['not_supervised', 'No longer supervised'],
    ['session_released', 'That session was already closed.']]) {
    errorCode = code;
    await undo.listeners.click();
    assert.deepEqual(calls.splice(0).at(-1), ['detail', 'T-1', message]);
    assert.equal(undo.disabled, false);
  }
  errorCode = undefined;
  const close = button(view, 'Close session');
  const yes = button(view, 'Yes');
  const no = button(view, 'No');
  const confirm = find(view, (item) => item.attrs?.role === 'group');
  assert.equal(confirm.hidden, true);
  close.listeners.click();
  assert.equal(confirm.hidden, false);
  assert.equal(document.activeElement, no);
  no.listeners.click();
  assert.equal(confirm.hidden, true);
  assert.equal(document.activeElement, close);
  assert.deepEqual(calls, []);
  close.listeners.click();
  await yes.listeners.click();
  assert.equal(calls.shift()[1], '/api/attempts/AT%2F1/close-session');
  assert.deepEqual(calls.splice(0).at(-1), ['detail', 'T-1']);
  for (const overrides of [{ state: 'running' }, { session: { ...session, reusable: true } },
    { session: { ...session, released: true } }]) {
    assert.equal(button(renderSession({ attempt_id: 'AT-1', state: 'failed', session, ...overrides }), 'Close session'), undefined);
  }
  for (const [state, label, path] of [
    ['captured', 'Keep this working copy', 'keep'],
    ['needs_attention', 'Keep this working copy', 'keep'],
    ['kept', 'Stop keeping it', 'unkeep'],
  ]) {
    const worktree = renderWorktree({ attempt_id: 'AT-1', worktree: { state, name: 'wt', can_remove: state !== 'needs_attention' } });
    assert.equal(Boolean(button(worktree, 'Remove working copy')), state !== 'needs_attention');
    assert.equal(worktree.textContent.includes('Kept: the board will not remove it.'), state === 'kept');
    await button(worktree, label).listeners.click();
    assert.equal(calls.shift()[1], '/api/attempts/AT-1/worktree/' + path);
    assert.deepEqual(calls.splice(0).at(-1), ['detail', 'T-1']);
  }
}
""",
            "test().catch((error) => { console.error(error); process.exitCode = 1; });",
        )

    def test_only_failed_checks_with_a_tail_get_a_collapsed_disclosure(self):
        self.run_node(
            extract("function failedCheckOutput", "function closeSessionControls")
            + extract("function renderStep", "function renderStalled")
            + extract("function acceptanceLine", "function modelChoiceText"),
            r"""
const attemptStatus = () => ['done', 'Succeeded'];
const statusLabel = () => null;
const statusIcon = () => null;
const modelChoiceText = () => null;
const tail = '<script>alert(1)</script>\nline 2';
const checks = [
  { status: 'failed', exit: 2, tail }, { status: 'passed', tail }, { status: 'failed' },
];
const step = renderStep({ position: 1, title: 'Build', role: 'implementer',
  acceptance: checks.map(() => ({ text: 'Criterion' })),
  intent: { attempts: [{ state: 'succeeded', checks }] } });
const items = find(step, (item) => byClass(item, 'acceptance')).children;
const [details] = items[0].children.filter((item) => item.tagName === 'details');
assert.equal('open' in details.attrs, false);
assert.equal(details.children[0].textContent, 'Output');
assert.equal(details.children[1].tagName, 'pre');
assert.equal(details.children[1].textContent, tail);
assert.match(items[0].textContent, /exit 2/);
assert(items.slice(1).every((item) => !find(item, (child) => child.tagName === 'details')));
""",
        )

    def test_failed_and_unknown_attempts_render_fallback_reason_and_collapsed_terminal_output(self):
        self.run_node(
            extract("function failedCheckOutput", "function closeSessionControls")
            + extract("function renderStep", "function renderStalled")
            + extract("function acceptanceLine", "function modelChoiceText"),
            r"""
const attemptStatus = () => ['failed', 'Failed'];
const statusLabel = () => null;
const statusIcon = () => null;
const modelChoiceText = () => null;

// Empty code and reason falls back to non-empty message, with no Terminal output disclosure.
const emptyFailed = renderStep({
  position: 1, title: 'Build', role: 'implementer',
  intent: { attempts: [{ state: 'failed', events: [{ to: 'failed', evidence: { via: 'orca_worker_status' } }] }] },
});
const emptyP = find(emptyFailed, (node) => node.tagName === 'p');
assert.ok(emptyP && emptyP.textContent.trim().length > 0, 'expected non-empty fallback text');
assert.equal(emptyP.textContent, 'Failed without an agent report');
assert.equal(find(emptyFailed, (node) => node.tagName === 'details'), undefined);

// Note fallback when code and reason are empty.
const noteFailed = renderStep({
  position: 1, title: 'Build', role: 'implementer',
  intent: { attempts: [{ state: 'failed', events: [{ to: 'failed', evidence: { note: 'Exited with status 1' } }] }] },
});
assert.equal(find(noteFailed, (node) => node.tagName === 'p').textContent, 'Exited with status 1');

// Failed attempt with terminal_tail renders collapsed <details> "Terminal output" using textContent only.
const hostileTail = '<script>alert(1)</script><img src=x onerror=alert(2)>\nError: boom';
const withTail = renderStep({
  position: 1, title: 'Build', role: 'implementer',
  intent: { attempts: [{ state: 'failed', events: [{ to: 'failed', evidence: {
    via: 'orca_worker_status', reason: 'worker failed on host without reporting', terminal_tail: hostileTail,
  } }] }] },
});
assert.equal(find(withTail, (node) => node.tagName === 'p').textContent, 'worker failed on host without reporting');
const details = find(withTail, (node) => node.tagName === 'details');
assert.ok(details, 'expected Terminal output disclosure');
assert.equal('open' in details.attrs, false);
assert.equal(details.children[0].tagName, 'summary');
assert.equal(details.children[0].textContent, 'Terminal output');
assert.equal(details.children[1].tagName, 'pre');
assert.equal(details.children[1].textContent, hostileTail);
assert.equal(find(withTail, (node) => node.tagName === 'script'), undefined);
assert.equal(find(withTail, (node) => node.tagName === 'img'), undefined);

// unknown_sent attempt with terminal_tail also renders collapsed Terminal output disclosure.
const unknown = renderStep({
  position: 1, title: 'Build', role: 'implementer',
  intent: { intent_key: 'I-1', attempts: [{ state: 'unknown_sent', primary_action: 'reconcile', events: [{
    to: 'unknown_sent', evidence: { delivery: 'unknown', terminal_tail: 'esc to dismiss' },
  }] }] },
});
const unknownDetails = find(unknown, (node) => node.tagName === 'details');
assert.ok(unknownDetails, 'expected Terminal output disclosure on unknown_sent');
assert.equal('open' in unknownDetails.attrs, false);
assert.equal(unknownDetails.children[0].textContent, 'Terminal output');
assert.equal(unknownDetails.children[1].textContent, 'esc to dismiss');
""",
        )

    def test_sessions_drawer_groups_rows_creates_once_and_restores_focus(self):
        self.run_node(
            extract("function onBackdrop", "let backdropPress")
            + extract("// Sessions drawer", "// End Sessions drawer"),
            r"""
const dialog = $('sessions');
dialog.showModal = () => { dialog.open = true; };
dialog.close = () => { dialog.open = false; };
dialog.getBoundingClientRect = () => ({ left: 24, top: 0, right: 360, bottom: 800 });
const calls = [];
const pending = new Map();
const actionId = (key, payload) => {
  assert.equal(key, 'session-card:term-2');
  assert.deepEqual(payload, { handle: 'term-2' });
  return 'event';
};
const panel = $('sessions-content');
panel.contains = (item) => Boolean(find(panel, (node) => node === item));
panel.querySelectorAll = () => {
  const buttons = [];
  find(panel, (node) => { if (node.tagName === 'button') buttons.push(node); return false; });
  return buttons;
};
const bound = { handle: 'term-1', title: 'Build', agent: 'codex', task_id: 'T-1' };
const unbound = { handle: 'term-2', agent: 'claude', worktree_label: 'Worktree', branch: 'feature' };
let created = false;
const api = async (path, options) => {
  calls.push([path, options]);
  if (path === '/api/sessions/card') {
    created = true;
    return { task_id: 'T-2', created: true };
  }
  return { available: true, sessions: [bound, { ...unbound, task_id: created ? 'T-2' : null }] };
};
const refreshBoard = async () => calls.push(['board']);
const openDetail = (...args) => calls.push(['detail', ...args]);
async function test() {
  const opened = $('sessions-open').listeners.click();
  assert.equal(panel.textContent, 'Loading sessions…');
  await opened;
  assert.deepEqual(panel.children.map((group) => group.children[0].textContent), ['Without a card', 'With a card']);
  assert.match(panel.children[0].textContent, /claudeUntitled sessionWorktree · featureCreate card/);
  const create = find(panel, (node) => node.tagName === 'button' && node.textContent === 'Create card');
  create.focus();
  await Promise.all([create.listeners.click(), create.listeners.click()]);
  assert.deepEqual(calls.splice(0), [
    ['/api/sessions', undefined],
    ['/api/sessions/card', { method: 'POST', body: '{"handle":"term-2","event_id":"event"}' }],
    ['/api/sessions', undefined], ['board'],
  ]);
  assert.equal(document.activeElement.textContent, 'T-2');
  document.activeElement.listeners.click();
  assert.equal(dialog.open, false);
  assert.deepEqual(calls.pop(), ['detail', 'T-2', 'Untitled session', $('sessions-open')]);
  assert.equal(renderSessions({ available: false })[0].textContent, 'Orca is not reachable');
  assert.equal(renderSessions({ available: false, note: 'Offline' })[0].textContent, 'Offline');
  assert.equal(renderSessions({ available: true, sessions: [] })[0].textContent, 'No agent terminals are open.');
  await openSessions();
  let prevented = false;
  dialog.listeners.cancel({ preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(document.activeElement, $('sessions-open'));
  await openSessions();
  const pointer = (name, clientX) => dialog.listeners[name]({ currentTarget: dialog, target: dialog, clientX, clientY: 40 });
  pointer('pointerdown', 60);
  pointer('click', 10);
  assert.equal(dialog.open, true);
  pointer('pointerdown', 10);
  pointer('click', 10);
  assert.equal(dialog.open, false);
  assert.equal(document.activeElement, $('sessions-open'));
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )


class KanbanRound3ContrastTest(unittest.TestCase):
    def test_control_and_text_token_pairs_in_both_themes(self):
        css = (WEB / "style.css").read_text(encoding="utf-8")
        palettes = re.findall(r":root\s*\{([^}]+)\}", css)
        self.assertEqual(len(palettes), 2)

        def luminance(hex_color):
            if len(hex_color) == 3:
                hex_color = "".join(channel * 2 for channel in hex_color)
            channels = [int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4)]
            linear = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
                      for channel in channels]
            return sum(channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        for theme, palette in zip(("dark", "light"), palettes):
            colors = dict(re.findall(r"--([\w-]+):\s*#([0-9a-f]+)", palette))
            for fg, bg, minimum in [
                ("muted", "bg", 4.5), ("muted", "surface", 4.5), ("muted", "surface-2", 4.5),
                ("text", "surface", 4.5), ("text", "surface-hover", 4.5),
                ("failed", "danger-surface", 4.5), ("failed", "danger-hover", 4.5),
                ("control-border", "surface", 3), ("control-border", "bg", 3),
                ("accent", "surface", 3), ("accent", "bg", 3),
            ]:
                low, high = sorted(luminance(colors[key]) for key in (fg, bg))
                with self.subTest(theme=theme, fg=fg, bg=bg):
                    self.assertGreaterEqual((high + 0.05) / (low + 0.05), minimum)
