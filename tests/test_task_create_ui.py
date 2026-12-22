import re
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, WEB, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TaskCreateUiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        helper = extract("function h(tag", "// Reading window.localStorage")
        result = subprocess.run(
            ["node", "-"], input=DOM + helper + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_card_posts_only_one_repository_choice_and_opens_card(self):
        self.run_node(
            extract("function onBackdrop", "let backdropPress")
            + extract("// Card form helpers", "// End card form helpers")
            + extract("// New card drawer", "// End New card drawer"),
            r"""
const calls = [];
const pending = new Map();
const actionId = (key, payload) => {
  if (!pending.has(key)) pending.set(key, JSON.stringify(payload));
  return pending.get(key);
};
const refreshBoard = async () => calls.push(['refresh']);
const findCard = () => null;
const openDetail = async (...args) => calls.push(['open', ...args]);
const title = $('new-card-title');
const repo = $('new-card-repo');
const folder = $('new-card-folder');
const form = $('new-card-form');
const drawer = $('new-card');
const trigger = $('new-card-open');
trigger.id = 'new-card-open';
drawer.showModal = () => { drawer.open = true; };
drawer.close = () => { drawer.open = false; };
drawer.getBoundingClientRect = () => ({ left: 24, top: 0, right: 360, bottom: 800 });
$('repo').children = [{ value: '', textContent: 'All repos' }, { value: 'R-1', textContent: 'Project' }];
let error;
const api = async (path, { body, quiet, method }) => {
  const { event_id, ...fields } = JSON.parse(body);
  calls.push([path, method, quiet, event_id, fields]);
  if (error) throw error;
  return { task_id: 'T-8', title: 'Release notes' };
};
async function check() {
  trigger.listeners.click({ currentTarget: trigger });
  assert.equal(drawer.open, true);
  assert.equal(document.activeElement, title);
  assert.equal(repo.children.map((option) => option.textContent).at(-1), 'Project');
  let prevented = false;
  const cancel = { preventDefault: () => { prevented = true; } };
  drawer.listeners.cancel(cancel);
  assert.equal(prevented, true);
  assert.equal(document.activeElement, trigger);
  trigger.listeners.click({ currentTarget: trigger });
  const pointer = (name, clientX) => drawer.listeners[name]({
    currentTarget: drawer, target: drawer, clientX, clientY: 40,
  });
  pointer('pointerdown', 60);
  pointer('click', 10);
  assert.equal(drawer.open, true);
  pointer('pointerdown', 10);
  pointer('click', 10);
  assert.equal(drawer.open, false);
  assert.equal(document.activeElement, trigger);
  trigger.listeners.click({ currentTarget: trigger });
  title.value = '  Release notes  ';
  repo.value = 'R-1';
  folder.value = '';
  error = Object.assign(new Error('Repository has no checkout directory'), { code: 'invalid_input' });
  prevented = false;
  await form.listeners.submit(cancel);
  assert.equal(prevented, true);
  assert.deepEqual(calls.shift(), ['/api/tasks', 'POST', true,
    '{"title":"Release notes","repo_id":"R-1"}', { title: 'Release notes', repo_id: 'R-1' }]);
  assert.equal($('new-card-repo-error').textContent, error.message);
  assert.equal(document.activeElement, repo);
  assert.equal(drawer.open, true);
  pending.clear();
  error = null;
  folder.value = '  /tmp/example  ';
  await Promise.all([form.listeners.submit(cancel), form.listeners.submit(cancel)]);
  assert.deepEqual(calls, [
    ['/api/tasks', 'POST', true, '{"title":"Release notes","repo_path":"/tmp/example"}',
      { title: 'Release notes', repo_path: '/tmp/example' }],
    ['refresh'], ['open', 'T-8', 'Release notes', trigger],
  ]);
  assert.equal(drawer.open, false);
  assert.equal(pending.size, 0);
  assert.equal(title.value, '');
}
check().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )

    def test_add_step_shows_errors_and_retries_with_the_same_event_id(self):
        self.run_node(
            extract("// Card form helpers", "// End card form helpers")
            + extract("// Add step form", "// End Add step form"),
            r"""
const calls = [];
const pending = new Map();
let currentId = 'T/1';
let error;
const actionId = (key) => {
  if (!pending.has(key)) pending.set(key, 'E-' + calls.length);
  return pending.get(key);
};
const api = async (path, { method, body, quiet }) => {
  calls.push([path, method, JSON.parse(body), quiet]);
  if (error) throw error;
};
const loadDetail = async (id) => calls.push(['load', id]);
const refreshBoard = async () => calls.push(['refresh']);
async function check() {
  const form = renderAddStep(currentId);
  const get = (id) => find(form, (node) => node.attrs?.id === id);
  const title = get('add-step-title');
  const role = get('add-step-role');
  const criteria = get('add-step-acceptance');
  assert.deepEqual(role.children.map((option) => option.attrs.value),
    ['planner', 'researcher', 'implementer', 'verifier', 'recorder', 'user']);
  assert.match(form.textContent, /Adding a step does not start an agent\./);
  const submit = () => form.listeners.submit({ preventDefault() {} });
  title.value = ' Review ';
  role.value = 'user';
  criteria.value = Array.from({ length: 11 }, (_, index) => String(index)).join('\n');
  await submit();
  assert.equal(calls.length, 0);
  assert.equal(document.activeElement, criteria);
  criteria.value = ' Read the notes\r\n \r\nRecord the outcome ';
  error = Object.assign(new Error('Check the acceptance criteria'), { code: 'invalid_input' });
  await submit();
  assert.equal(get('add-step-acceptance-error').textContent, error.message);
  assert.equal(criteria.value, ' Read the notes\r\n \r\nRecord the outcome ');
  error = null;
  await Promise.all([submit(), submit()]);
  const post = ['/api/tasks/T%2F1/steps', 'POST', { title: 'Review', role: 'user', acceptance: [
    { text: 'Read the notes', check: 'human' }, { text: 'Record the outcome', check: 'human' },
  ], event_id: 'E-0' }, true];
  assert.deepEqual(calls, [post, post, ['load', 'T/1'], ['refresh']]);
  assert.equal(pending.size, 0);
  assert.equal(title.value, '');
}
check().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )

    def test_acceptance_lines_trim_blanks_and_keep_each_nonempty_line(self):
        self.run_node(extract("// Card form helpers", "// End card form helpers"), r"""
assert.deepEqual(acceptanceCriteria(' \r\n  '), []);
assert.deepEqual(acceptanceCriteria(' Recheck totals\r\n\n <done> \n'), [
  { text: 'Recheck totals', check: 'human' }, { text: '<done>', check: 'human' },
]);
""")

    def test_empty_board_offers_the_new_card_action(self):
        self.run_node(
            extract("const columns =", "const statusIcons")
            + extract("function syncSelectTitle", "function findCard"),
            r"""
const filters = { repo: '', needs: false, q: '' };
const signedOut = false;
let boardSequence = 0;
const api = async () => ({ repos: [], columns: {}, counts: { ready: 0, in_progress: 0, needs_user: 0, done: 0 } });
let opener;
const openNewCard = (event) => { opener = event.currentTarget; };
async function check() {
  await refreshBoard();
  const trigger = find($('board'), (node) => node.attrs?.id === 'new-card-empty');
  assert.equal(trigger.attrs.type, 'button');
  assert.equal(trigger.attrs.value, 'New card');
  assert.equal(trigger.attrs['aria-controls'], 'new-card');
  trigger.listeners.click({ currentTarget: trigger });
  assert.equal(opener, trigger);
}
check().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )


class TaskCreateMarkupTest(unittest.TestCase):
    def test_primary_new_card_trigger_is_next_to_sessions(self):
        markup = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertRegex(markup, r'id="sessions-open"[^\n]+\n\s*<button id="new-card-open" class="primary"')
        self.assertRegex(markup, r'<dialog id="new-card" class="detail" aria-labelledby="new-card-heading">')
        css = (WEB / "style.css").read_text(encoding="utf-8")
        self.assertIn("--control-height: 36px", css)
        self.assertIn(":focus-visible", css)

    def test_new_form_text_meets_aa_in_both_themes(self):
        css = (WEB / "style.css").read_text(encoding="utf-8")

        def luminance(hex_color):
            if len(hex_color) == 3:
                hex_color = "".join(channel * 2 for channel in hex_color)
            channels = [int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4)]
            linear = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in channels]
            return sum(color * weight for color, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        for palette in re.findall(r":root\s*\{([^}]+)\}", css):
            colors = dict(re.findall(r"--([\w-]+):\s*#([0-9a-f]+)", palette))
            for foreground, background in [("accent-text", "accent"), ("accent-text", "accent-hover"),
                                           ("failed", "surface"), ("muted", "surface")]:
                low, high = sorted(luminance(colors[key]) for key in (foreground, background))
                with self.subTest(theme=colors["surface"], foreground=foreground, background=background):
                    self.assertGreaterEqual((high + 0.05) / (low + 0.05), 4.5)
