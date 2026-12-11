import re
import shutil
import subprocess
import unittest
from pathlib import Path


WEB = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web"
SOURCE = (WEB / "app.js").read_text(encoding="utf-8")


def extract(start, end):
    begin = SOURCE.index(start)
    return SOURCE[begin:SOURCE.index(end, begin)]


DOM = r"""
const assert = require('node:assert/strict');
class Node {}
class Element extends Node {
  constructor(tag) {
    super();
    this.tagName = tag;
    this.children = [];
    this.attrs = {};
    this.dataset = {};
    this.listeners = {};
    this.className = '';
    this.classList = { toggle: (name, value) => {
      const names = new Set(this.className.split(' ').filter(Boolean));
      if (value) names.add(name); else names.delete(name);
      this.className = [...names].join(' ');
    } };
  }
  get textContent() { return this.children.map((node) => node.textContent).join(''); }
  set textContent(text) { this.children = [{ textContent: String(text) }]; }
  get selectedOptions() {
    const options = this.children.flatMap((node) => node.tagName === 'optgroup' ? node.children : [node]);
    return options.filter((node) => node.tagName === 'option' && node.attrs.value === this.value);
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  focus(options) { document.activeElement = this; this.focusOptions = options; }
}
class Text extends Node {
  constructor(text) { super(); this.textContent = text; }
}
const elements = new Map();
const $ = (id) => {
  if (!elements.has(id)) elements.set(id, new Element(id));
  return elements.get(id);
};
const document = new Element('document');
document.createElement = (tag) => new Element(tag);
document.createTextNode = (text) => new Text(text);
document.visibilityState = 'visible';
const window = { scrollTo() {} };
const byClass = (node, name) => node.className?.split(' ').includes(name);
const find = (node, predicate) => predicate(node) ? node :
  (node.children || []).map((child) => find(child, predicate)).find(Boolean);
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class KanbanRound2BehaviourTest(unittest.TestCase):
    def run_node(self, source, assertions):
        helper = extract("function h(tag", "// Reading window.localStorage")
        result = subprocess.run(
            ["node", "-"], input=DOM + helper + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_relative_time_boundaries_future_and_invalid_input(self):
        self.run_node(extract("// Relative time", "// End relative time"), r"""
const now = Date.parse('2026-11-30T12:00:00Z');
for (const [iso, expected] of [
  ['2026-11-30T12:01:00Z', 'just now'],
  ['2026-11-30T11:59:01Z', 'just now'],
  ['2026-11-30T11:59:00+00:00', '1 min ago'],
  ['2026-11-30T11:47:59.999Z', '12 min ago'],
  ['2026-11-30T09:00:00Z', '3 h ago'],
  ['2026-11-29T12:00:00Z', '1 d ago'],
  ['2026-11-28T12:00:00Z', '2 d ago'],
  ['2026-11-23T12:00:01Z', '6 d ago'],
  ['2026-11-23T12:00:00Z', '2026-11-23'],
  ['2026-02-30T12:00:00Z', ''],
  ['2026-11-30T29:00:00Z', ''],
  ['yesterday', ''], ['', ''], [null, ''], [undefined, ''], [0, ''],
]) assert.equal(relativeTime(iso, now), expected, String(iso));
assert.equal(relativeTime('2026-11-30T12:00:00Z', NaN), '');
""")

    def test_card_uses_server_states_agent_time_and_one_reason(self):
        self.run_node(
            "let currentId = null;\n" + extract("const statusIcons", "const liveTimers")
            + extract("function reasonStatus", "async function openDetail"), r"""
const now = Date.parse('2026-11-30T12:00:00Z');
const states = ['done', 'running', 'waiting', 'stalled', 'attention', 'failed'];
const data = { task_id: 'T-1', title: 'A card', repo_name: 'Repo', steps_done: 1, steps_total: 6,
  reasons: ['step 4: the agent hit a usage limit', 'step 6: failed', 'step 5: a decision is needed'],
  step_states: states, agent: 'agy2 · gemini-4-neon-high', updated_at: '2026-11-30T11:48:00Z' };
const card = cardButton(data, 'needs_user', now);
const get = (name, node = card) => find(node, (item) => byClass(item, name));
const bar = get('step-bar');
assert.equal(bar.attrs.role, 'img');
assert.equal(bar.attrs['aria-label'], 'Steps: done, running, waiting, stalled, attention, failed');
assert.deepEqual(bar.children.map((segment) => segment.className), states.map((state) => 'step-segment tone-' + state));
assert.equal(get('step-count').textContent, '1/6 steps');
assert.equal(get('status-line').textContent, 'ⅡStep 4: the agent hit a usage limit');
assert.equal(get('more-reasons').children[0].textContent, '+2');
assert.equal(get('more-reasons').children[1].textContent, '2 more reasons');
assert.equal(get('reasons'), undefined);
assert.equal(reasonList(data.reasons).children.length, 3);
assert.equal(get('agent-chip').attrs.title, data.agent);
assert.equal(get('agent-chip').children[0].attrs['aria-hidden'], 'true');
assert.equal(get('card-time').textContent, '12 min ago');
assert.equal(get('card-time').attrs.dateTime, data.updated_at);
for (const step_states of [undefined, []]) {
  const old = cardButton({ ...data, step_states, agent: null, updated_at: '', reasons: [] }, 'ready', now);
  assert.equal(get('step-bar', old), undefined);
  assert.equal(get('step-count', old).textContent, '1/6 steps');
  assert.equal(get('agent-chip', old), undefined);
  assert.equal(get('card-time', old), undefined);
  assert.equal(get('status-line', old).textContent, '○Ready');
}
""")

    def test_stall_details_keep_summary_and_action_outside_disclosure(self):
        self.run_node(extract("function renderStalled", "async function abandonAttempt"), r"""
const alert = renderStalled({ stalled: { cause: 'quota', idle_seconds: 120, excerpt: '<quota>' } });
const [summary, disclosure, actions] = alert.children;
assert.equal(summary.tagName, 'p');
assert.equal(summary.children[0].tagName, 'strong');
assert.equal(summary.textContent, 'The agent hit a usage limit and has been idle for 2 min.');
assert.equal(disclosure.tagName, 'details');
assert.equal('open' in disclosure.attrs, false);
assert.deepEqual(disclosure.children.map((child) => child.tagName), ['summary', 'p', 'p']);
assert.equal(disclosure.children[0].textContent, 'Why and what to do');
assert.equal(disclosure.children[1].textContent, '<quota>');
assert.equal(actions.children[0].textContent, 'Stop waiting and cancel this attempt');
""")

    def test_drawer_loading_backdrop_escape_and_focus_return(self):
        self.run_node(
            extract("function focusBoardCard", "function reasonStatus")
            + extract("// Open drawer refresh", "async function loadDetail")
            + extract("function closeDetail", "function renderDetail"), r"""
let currentId = null, openerId = null;
const hiddenCardToggles = new Map();
const card = new Element('button');
let opener = card;
const findCard = (id) => id === 'T-1' ? opener : null;
const loadDetail = async () => {};
const detail = $('detail');
detail.showModal = () => { detail.open = true; };
detail.close = () => { detail.open = false; };
detail.getBoundingClientRect = () => ({ left: 24, top: 0, right: 360, bottom: 800 });
const pointer = (name, target, clientX) => detail.listeners[name]({ currentTarget: detail, target, clientX, clientY: 40 });
openDetail('T-1', 'Title');
const loading = $('detail-content').children[0];
assert.equal(loading.attrs.role, 'status');
assert.equal(loading.textContent, 'Loading task…');
assert.equal(loading.children.filter((line) => byClass(line, 'skeleton-line')).length, 3);
assert.equal(card.attrs['aria-expanded'], 'true');
pointer('pointerdown', detail, 50);
pointer('click', detail, 10);
assert.equal(detail.open, true);
pointer('pointerdown', detail, 10);
pointer('click', $('detail-content'), 50);
assert.equal(detail.open, true);
pointer('pointerdown', detail, 10);
pointer('click', detail, 10);
assert.equal(detail.open, false);
assert.equal(document.activeElement, card);
assert.deepEqual(card.focusOptions, { preventScroll: true });
assert.equal(card.attrs['aria-expanded'], 'false');
openDetail('T-1', 'Title');
opener = null;
let prevented = false;
detail.listeners.cancel({ preventDefault: () => { prevented = true; } });
assert.equal(prevented, true);
assert.equal(document.activeElement, $('board'));
assert.equal(detail.open, false);
""")

    def test_search_shortcut_and_true_empty_board_with_filters(self):
        self.run_node(
            extract("const columns =", "const statusIcons")
            + extract("function syncSelectTitle", "function findCard")
            + extract("// Open drawer refresh", "// End Open drawer refresh"), r"""
const calls = [];
const filters = { repo: '', needs: false, q: 'match' };
const saveFilters = () => {};
const setNeedsFilter = () => {};
const signedOut = false;
let boardSequence = 0, currentId = null;
let hasCards = true;
async function api(path) {
  calls.push(path);
  return { repos: [], columns: {}, counts: { ready: path === '/api/board' && hasCards ? 1 : 0,
    in_progress: 0, needs_user: 0, done: 0 } };
}
async function check() {
  await refreshBoard();
  assert.deepEqual(calls, ['/api/board?q=match', '/api/board']);
  assert.equal($('board').children.length, 0);
  assert.equal($('no-filter-matches').hidden, false);
  hasCards = false;
  await refreshBoard();
  assert.equal($('board').textContent, 'No cards yet. Click New card to create one. Or open Sessions to make a card from a terminal.');
  assert.equal(byClass($('board'), 'board-empty'), true);

  const press = (props = {}) => {
    let prevented = false;
    document.activeElement = $('board');
    document.listeners.keydown({ key: '/', target: $('board'), preventDefault: () => { prevented = true; }, ...props });
    return prevented;
  };
  assert.equal(press(), true);
  assert.equal(document.activeElement, $('search'));
  assert.equal(press({ target: { closest: () => $('search') } }), false);
  assert.equal(press({ target: { isContentEditable: true } }), false);
  assert.equal(press({ ctrlKey: true }), false);
  $('detail').open = true;
  assert.equal(press(), false);
}
check().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    def test_action_toast_expires_and_a_following_action_resets_its_timer(self):
        self.run_node(extract("const liveTimers", "function eventId"), r"""
let currentId = 'T-1';
const timers = new Map();
let next = 0;
function setTimeout(fn, delay) {
  assert.equal(delay, 3000);
  timers.set(++next, fn);
  return next;
}
function clearTimeout(id) { timers.delete(id); }
live('Sent');
const region = $('detail-live');
assert.equal(region.textContent, 'Sent');
assert.equal(byClass(region, 'toast'), true);
live('Decision saved');
assert.equal(timers.has(1), false);
assert.equal(region.textContent, 'Decision saved');
timers.get(2)();
assert.equal(region.textContent, '');
live('Could not load', { persistent: true });
assert.equal(region.textContent, 'Could not load');
assert.equal(byClass(region, 'toast'), false);
currentId = null;
live('Attempt cancelled');
assert.equal($('live').textContent, 'Attempt cancelled');
""")


class KanbanRound2ContrastTest(unittest.TestCase):
    def test_round_two_color_pairs_in_both_themes(self):
        css = (WEB / "style.css").read_text(encoding="utf-8")
        palettes = re.findall(r":root\s*\{([^}]+)\}", css)
        self.assertEqual(len(palettes), 2)

        def rgba(value):
            if len(value) == 3:
                value = "".join(char * 2 for char in value)
            return tuple(int(value[i:i + 2], 16) / 255 for i in range(0, len(value), 2))

        def luminance(rgb):
            linear = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in rgb]
            return sum(x * weight for x, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        def ratio(one, two):
            low, high = sorted((luminance(one), luminance(two)))
            return (high + 0.05) / (low + 0.05)

        statuses = ("waiting", "running", "stalled", "attention", "done", "failed")
        board_text = [
            ("muted", "bg"), ("muted", "surface-2"), ("text", "surface"),
            ("muted", "surface"), ("text", "surface-hover"), ("muted", "surface-hover"),
            ("attention", "attention-surface"),
            *[(status, surface) for status in statuses for surface in ("surface", "surface-hover")],
        ]
        for theme, block in zip(("dark", "light"), palettes):
            colors = {key: rgba(value) for key, value in re.findall(r"--([\w-]+):\s*#([0-9a-f]+)", block)}
            for fg, bg in board_text + [("text", "stalled-surface"), ("muted", "stalled-surface")]:
                with self.subTest(theme=theme, fg=fg, bg=bg):
                    self.assertGreaterEqual(ratio(colors[fg], colors[bg]), 4.5)
            for fg in ("skeleton", "skeleton-shine"):
                with self.subTest(theme=theme, fg=fg, bg="surface"):
                    self.assertGreaterEqual(ratio(colors[fg], colors["surface"]), 3)
            self.assertGreater(colors["backdrop"][3], colors["backdrop-wide"][3])
            for backdrop in ("backdrop", "backdrop-wide"):
                *tint, alpha = colors[backdrop]

                def dim(color):
                    return tuple(t * alpha + c * (1 - alpha) for t, c in zip(tint, color))

                for fg, bg in board_text:
                    with self.subTest(theme=theme, backdrop=backdrop, fg=fg, bg=bg):
                        self.assertGreaterEqual(ratio(dim(colors[fg]), dim(colors[bg])), 4.5)
