import shutil
import subprocess
import unittest
from pathlib import Path

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class FiltersReviewUiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        result = subprocess.run(
            ["node", "-"],
            input=DOM + extract("function h(tag", "// Reading window.localStorage") + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_long_verdict_leaves_the_accept_button_in_view(self):
        css = (Path(__file__).resolve().parents[1] / "src/agent_handoff/web/style.css").read_text(encoding="utf-8")
        self.assertIn(".review-verdict .artifact-text-preview { max-height: 38vh; }", css)
        self.assertIn(".review-verdict textarea { min-height: 44px; }", css)

    def test_filtered_empty_state_and_clear_keep_one_button_through_refresh(self):
        self.run_node(
            """
const saved = new Map([['agent-handoff-repo', 'R-1'], ['agent-handoff-needs', 'true'],
  ['agent-handoff-search', '<draft>']]);
const read = (store, key, fallback = '') => saved.get(key) ?? fallback;
const write = (store, key, value) => saved.set(key, value);
"""
            + extract("function savedFilters", "// Kanban drag and drop"),
            r"""
let signedOut = false, currentId = null, boardSequence = 0, empty = false;
const columns = [['ready', 'Ready', 'waiting']];
const expandedColumns = new Set(), hiddenCardToggles = new Map();
const deferBoardDuringDrag = () => false, columnDropHandlers = () => ({});
const refreshOpenDetail = () => {}, boardEntry = () => null, cardButton = () => h('button');
const dropNote = null;
const calls = [];
const api = async (path) => {
  calls.push(path);
  const visible = path === '/api/board?' || path === '/api/board';
  return { counts: { ready: Number(visible && !empty), needs_user: 0 }, needs_user_total: 2,
    repos: [{ repo_id: 'R-1', display_name: 'Current repo' }], columns: { ready: visible && !empty ? [{}] : [] } };
};
async function test() {
  await refreshBoard();
  const notice = $('filter-notice'), clear = $('clear-filters');
  assert.equal(notice.hidden, false);
  for (const text of ['Current repo', 'Needs me', '<draft>']) {
    assert.ok($('active-filters').textContent.includes(text));
  }
  assert.equal($('no-filter-matches').hidden, false);
  assert.equal($('needs-count').textContent, '2');
  assert.equal(document.title, '(2) agent-handoff');
  assert.equal($('board').children.length, 0);
  clear.focus();
  await refreshBoard();
  assert.equal(document.activeElement, clear);
  const beforeClear = calls.length;
  await clear.listeners.click();
  assert.equal(calls.length, beforeClear + 1);
  assert.deepEqual(filters, { repo: '', needs: false, q: '' });
  assert.deepEqual([...saved.values()], ['', 'false', '']);
  assert.equal($('repo').value, '');
  assert.equal($('search').value, '');
  assert.equal($('all').attrs['aria-pressed'], 'true');
  assert.equal(notice.hidden, true);
  assert.equal(document.activeElement, $('board'));

  empty = true;
  filters.repo = 'R-1';
  await refreshBoard();
  assert.equal($('no-filter-matches').hidden, true);
  assert.match($('board').textContent, /No cards yet/);
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )

    def test_review_shows_both_verdicts_and_reuses_preview_and_note_after_redraw(self):
        self.run_node(
            extract("function drawerDisclosure", "function renderStalled")
            + extract("function renderArtifact", "// A target is a live terminal"),
            r"""
const create = document.createElement;
document.createElement = (tag) => {
  const element = create(tag);
  element.hidden = element.disabled = false;
  if (tag === 'textarea') element.value = '';
  return element;
};
const panel = $('detail-content');
panel.contains = () => false;
const renderDecision = (data, targetData, register) => register((id) => selected = id);
const renderComments = () => null, renderAddStep = () => null;
const reasonList = (reasons) => reasons.join(', '), taskStatus = () => ['ready', 'Ready'];
const statusIcon = () => null, statusLabel = () => null, repoChip = () => null;
const attemptStatus = () => ['waiting', 'Waiting'];
const currentId = 'T-1', pending = new Map(), actionId = () => 'same-event';
const live = () => {}, refreshBoard = () => {};
let selected, reloaded, opened;
const loadDetail = (...args) => { reloaded = args; };
const openDetail = (...args) => { opened = args; };
$('decision').scrollIntoView = () => {};
const literal = '<strong>Needs a check</strong>';
const calls = [];
let failAccept = true;
const api = async (path, options) => {
  calls.push([path, options]);
  if (path.endsWith('/accept')) {
    if (failAccept) throw new Error('Try again');
    return;
  }
  if (path.includes('A-2')) throw new Error('Preview unavailable');
  return { text: literal, truncated: true, shown_bytes: 256 * 1024, size_bytes: 512 * 1024 };
};
const reason = 'verdict: 1 of 2 criteria failed';
const artifact = (n) => ({ artifact_id: 'A-' + n, kind: 'verdict', name: 'Review ' + n,
  verdict_reason: reason, latest_version: 1, actions: ['open_text', 'download'] });
const artifacts = [artifact(1), artifact(2)];
const task = { task_id: currentId, reasons: [reason, reason, 'step 3: a decision is needed'] };
const step = (position, role) => ({ position, role, step_id: 'S-' + position, title: role });
const steps = [step(1, 'implementer'), step(2, 'implementer'), step(3, 'user')];
const state = { entries: new Map() };
const draw = (remaining = artifacts, liveSteps = steps) =>
  renderDetail({ task, steps: liveSteps, artifacts: remaining, comments: [] }, {}, '', liveSteps, state);
const findTag = (node, tag) => find(node, (item) => item.tagName === tag);
const button = (node, text) => find(node, (item) => item.tagName === 'button' && item.textContent === text);
const review = () => panel.children[0];
const row = (n) => find(review(), (item) => item.attrs?.id === 'review-A-' + n);
const tick = () => new Promise(setImmediate);
async function test() {
  draw();
  assert.ok(row(1));
  assert.ok(row(2));
  assert.ok(review().textContent.includes('Review 1'));
  assert.ok(review().textContent.includes('Review 2'));
  assert.match(review().textContent, /Loading preview/);
  assert.equal(button(row(1), 'Accept').disabled, true);
  assert.ok(panel.textContent.includes('step 3: a decision is needed'));
  assert.ok(!panel.textContent.includes('needs your review'));
  assert.ok(button(panel, 'Accept verdict'));
  assert.ok(button(panel, 'Preview'));
  await tick();
  assert.equal(findTag(row(1), 'pre').textContent, literal);
  assert.match(row(1).textContent, /Showing the first 256 KB of 512 KB/);
  assert.equal(button(row(1), 'Accept').disabled, false);
  assert.match(row(2).textContent, /Preview unavailable/);
  assert.equal(button(row(2), 'Accept').disabled, true);
  assert.equal(button(row(2), 'Download').hidden, false);
  button(row(1), 'Send back').listeners.click();
  assert.equal(selected, 'S-2');
  assert.equal(document.activeElement, $('decision-text'));
  assert.equal(calls.length, 2);
  const note = findTag(row(1), 'textarea');
  note.value = '  Checked  ';
  note.listeners.input();
  draw();
  assert.equal(findTag(row(1), 'textarea').value, '  Checked  ');
  assert.equal(findTag(row(1), 'pre').textContent, literal);
  assert.equal(calls.length, 2);
  const form = findTag(row(1), 'form');
  const submit = () => form.listeners.submit({ preventDefault() {} });
  await Promise.all([submit(), submit()]);
  assert.equal(button(row(1), 'Accept').disabled, false);
  failAccept = false;
  await submit();
  assert.deepEqual(calls.slice(2).map(([path, options]) => [path, JSON.parse(options.body)]), [
    ['/api/artifacts/A-1/versions/1/accept', { note: 'Checked', event_id: 'same-event' }],
    ['/api/artifacts/A-1/versions/1/accept', { note: 'Checked', event_id: 'same-event' }],
  ]);
  assert.equal(reloaded[0], currentId);
  task.reasons = [reason, reason];
  draw(artifacts, [steps[2]]);
  assert.equal(button(review(), 'Send back'), undefined);
  assert.equal(find(panel, (item) => byClass(item, 'drawer-next')), undefined);
  assert.equal(panel.children.filter((item) => byClass(item, 'attention-summary')).length, 1);
  state.next = { task_id: 'T-2', title: 'Next task' };
  draw([]);
  button(panel, 'Next card to review: T-2').listeners.click();
  assert.deepEqual(opened, ['T-2', 'Next task']);
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )

    def test_next_review_card_uses_only_repo_filter_after_last_acceptance(self):
        self.run_node(
            extract("// Open drawer refresh", "function closeDetail")
            + extract("function reviewVerdicts", "function renderReviewBlock"), r"""
let currentId, openerId, detailSequence = 0, targets;
const filters = { repo: 'R-2', q: 'only this task', needs: true };
const calls = [];
const next = { task_id: 'T-3', title: 'Another review' };
const artifact = { kind: 'verdict', verdict_reason: 'verdict has no per-criterion lines' };
let artifacts = [artifact];
let offered;
const findCard = () => null;
const renderDetail = (data, targetData, banner, steps, reviewState) => { offered = reviewState.next; };
$('detail').showModal = () => { $('detail').open = true; };
const api = async (path) => {
  calls.push(path);
  if (path === '/api/board?repo=R-2') {
    return { columns: { needs_user: [{ task_id: 'T-2', title: 'Current review' }, next] } };
  }
  if (path === '/api/tasks/T-2') return { artifacts };
  if (path === '/api/targets') return { targets: [] };
  assert.fail('Unexpected request: ' + path);
};
async function test() {
  await openDetail('T-2', 'Current review');
  assert.equal(offered, undefined);
  calls.length = 0;
  await loadDetail('T-2', '', null, true);
  assert.deepEqual(calls, ['/api/tasks/T-2', '/api/targets']);
  assert.equal(offered, undefined);
  artifacts = [{ ...artifact, accepted: { by: 'user' } }];
  calls.length = 0;
  await loadDetail('T-2', '', null, true);
  assert.deepEqual(calls, ['/api/tasks/T-2', '/api/targets', '/api/board?repo=R-2']);
  assert.deepEqual(offered, next);
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )
