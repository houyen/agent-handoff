from __future__ import annotations

import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, extract

PRELUDE = r"""
const findAll = (node, predicate) => [
  ...(predicate(node) ? [node] : []),
  ...(node.children || []).flatMap((child) => findAll(child, predicate)),
];
const calls = [];
const messages = [];
let signedOut = false;
let currentId = null;
let apiHandler = async () => ({ available: true, checked_at: '2026-11-30T09:00:00+00:00', accounts: [] });
const api = (...args) => apiHandler(...args);
const live = (text) => messages.push(text);
const onBackdrop = () => false;
const loadDetail = async (id) => calls.push(['loadDetail', id]);
const refreshBoard = async () => calls.push(['refreshBoard']);
$('quota').showModal = function () { this.open = true; };
$('quota').close = function () { this.open = false; };
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class QuotaUiTest(unittest.TestCase):
    def run_node(self, assertions: str) -> None:
        source = (
            extract("function h(tag", "// Reading window.localStorage")
            + extract("const statusIcons =", "const liveTimers =")
            + extract("function statusIcon(", "function reasonList(")
            + extract("// Relative time", "// End relative time")
            + extract("// Quota drawer and standalone page", "// End Quota drawer and standalone page")
        )
        script = (
            DOM
            + PRELUDE
            + source
            + "(async () => {\n"
            + assertions
            + "\n})().catch((error) => { console.error(error); process.exitCode = 1; });"
        )
        result = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_quota_path_tones_and_countdowns(self) -> None:
        self.run_node(r"""
assert.equal(isQuotaPath('/quota'), true);
assert.equal(isQuotaPath('/quota/'), true);
assert.equal(isQuotaPath('/'), false);
assert.equal(isQuotaPath('/quota/extra'), false);

assert.equal(quotaTone(86, 10), 'done');
assert.equal(quotaTone(20, 10), 'attention');
assert.equal(quotaTone(10, 10), 'failed');
assert.equal(quotaTone(4, 10), 'failed');

const nowMs = Date.parse('2026-11-30T09:00:00Z');
assert.equal(resetCountdown(null, nowMs, false), 'Window not started');
assert.equal(resetCountdown('2026-11-30T09:42:00Z', nowMs, true), 'Resets in 42m');
assert.equal(resetCountdown('2026-11-30T12:15:00Z', nowMs, true), 'Resets in 3h 15m');
assert.equal(resetCountdown('2026-12-05T14:00:00Z', nowMs, true), 'Resets in 5d 5h');
assert.equal(resetCountdown('2026-11-30T08:59:00Z', nowMs, true), 'Resetting soon');
""")

    def test_renders_multi_account_cards_progress_bars_and_lifts_model_pause(self) -> None:
        self.run_node(r"""
const sample = {
  available: true,
  checked_at: '2026-11-30T09:00:00+00:00',
  accounts: [
    {
      name: 'agy',
      account: 'primary',
      pool: 'antigravity',
      command: 'agy',
      enabled: true,
      usable: true,
      status_note: '',
      paused: [],
      reserve_five_hour: 10,
      reserve_weekly: 10,
      read_at: '2026-11-30T08:57:00+00:00',
      error: null,
      groups: [
        {
          name: 'Gemini Models',
          models: ['Gemini 4 Neon', 'Gemini 4 Hydrogen'],
          headroom: 74,
          five_hour: { remaining: 86, resets_at: '2026-11-30T13:00:00+00:00', started: true },
          weekly: { remaining: 74, resets_at: '2026-12-06T09:00:00+00:00', started: true },
        },
      ],
    },
    {
      name: 'agy2',
      account: 'secondary',
      pool: 'antigravity',
      command: 'agy2',
      enabled: true,
      usable: true,
      status_note: 'paused: claude-opus-5-5-high; fallback gemini-4-neon-high',
      paused: [
        { target: 'claude-opus-5-5-high', label: 'claude-opus-5-5-high', cause: 'quota', until: '2026-11-30T10:30:00+00:00' },
      ],
      reserve_five_hour: 10,
      reserve_weekly: 10,
      read_at: '2026-11-30T09:00:00+00:00',
      error: null,
      groups: [
        {
          name: 'Claude and GPT models',
          models: ['Claude Opus 5.5', 'Claude Sonnet 5.5'],
          headroom: 8,
          five_hour: { remaining: 8, resets_at: '2026-11-30T10:30:00+00:00', started: true },
          weekly: { remaining: 100, resets_at: null, started: false },
        },
      ],
    },
  ],
};

let refreshed = 0;
apiHandler = async (path, options) => {
  calls.push([path, options?.method || 'GET', options?.body ? JSON.parse(options.body) : null]);
  return { agent: 'agy2', unblocked: true };
};

const root = h('div', {}, renderQuotaView(sample, { standalone: true, onRefresh: async () => { refreshed++; } }));
assert.match(root.textContent, /2 accounts/);
assert.match(root.textContent, /Read 3 min ago/);
assert.match(root.textContent, /Gemini 4 Neon · Gemini 4 Hydrogen/);
assert.match(root.textContent, /Window not started/);

const titleRows = findAll(root, (node) => node.className === 'quota-card-title-row');
assert.equal(titleRows.length, 2);
assert.equal(titleRows[0].children[0].tagName, 'h3');
assert.equal(titleRows[0].children[1].tagName, 'time');
assert.equal(titleRows[0].children[1].className, 'card-time');

const meters = findAll(root, (node) => node.tagName === 'progress');
assert.equal(meters.length, 4);
assert.equal(meters[0].attrs.value, '86');
assert.equal(meters[2].attrs.value, '8');
assert.match(meters[2].className, /tone-failed/);

const liftButton = find(root, (node) => node.tagName === 'button' && node.textContent === 'Lift pause');
assert.ok(liftButton);
await liftButton.listeners.click();
assert.deepEqual(calls, [['/api/agents/agy2/unblock', 'POST', { model: 'claude-opus-5-5-high' }]]);
assert.equal(refreshed, 1);

// Grouped profiles sharing one account show every pool and unblock the exact paused profile.
calls.length = 0;
const groupedCard = renderQuotaAccount({
  name: 'agy2',
  profiles: ['agy2', 'agy2-headless'],
  account: 'agy2',
  pool: 'antigravity',
  pools: ['antigravity', 'antigravity-headless'],
  command: 'agy2',
  enabled: true,
  usable: true,
  status_note: '',
  paused: [{
    profile: 'agy2-headless',
    target: 'gemini-4-hydrogen-high',
    label: 'gemini-4-hydrogen-high',
    cause: 'quota',
    until: '2026-11-30T10:30:00+00:00',
  }],
  reserve_five_hour: 10,
  reserve_weekly: 10,
  read_at: '2026-11-30T09:00:00+00:00',
  error: null,
  groups: [],
}, Date.parse('2026-11-30T09:00:00+00:00'), async () => {});
assert.match(groupedCard.textContent, /pool:antigravity/);
assert.match(groupedCard.textContent, /pool:antigravity-headless/);
assert.match(groupedCard.textContent, /agy2-headless: gemini-4-hydrogen-high/);
const groupedLift = find(groupedCard, (node) => node.tagName === 'button' && node.textContent === 'Lift pause');
await groupedLift.listeners.click();
assert.deepEqual(calls, [['/api/agents/agy2-headless/unblock', 'POST', { model: 'gemini-4-hydrogen-high' }]]);
""")

    def test_codex_card_displays_observed_quota_and_missing_window(self) -> None:
        self.run_node(r"""
const now = Date.parse('2026-11-30T09:00:00Z');
const card = renderQuotaAccount({
  name: 'Codex',
  account: 'Board host CLI',
  observation_only: true,
  read_at: '2026-11-30T08:57:00Z',
  groups: [{
    name: 'codex',
    five_hour: { remaining: 75, resets_at: '2026-11-30T13:00:00Z', started: true },
    weekly: null,
  }],
}, now);
assert.match(card.textContent, /Board host CLI/);
assert.match(card.textContent, /75%/);
assert.match(card.textContent, /Resets in 4h/);
assert.match(card.textContent, /Read 3 min ago/);
assert.match(card.textContent, /Weekly window · No data/);
assert.equal(findAll(card, (node) => node.tagName === 'progress').length, 1);
""")

    def test_drawer_and_standalone_page_fetch_cached_then_fresh_on_refresh(self) -> None:
        self.run_node(r"""
const seenPaths = [];
apiHandler = async (path) => {
  seenPaths.push(path);
  return { available: true, checked_at: '2026-11-30T09:00:00+00:00', accounts: [] };
};

await openQuota();
assert.equal($('quota').open, true);
assert.deepEqual(seenPaths, ['/api/quota']);

await $('quota-refresh').listeners.click();
assert.deepEqual(seenPaths, ['/api/quota', '/api/quota?fresh=1']);
assert.equal($('quota-refresh').disabled, false);
assert.equal($('quota-refresh').textContent, 'Refresh');

closeQuota();
assert.equal($('quota').open, false);

initStandaloneQuota();
await Promise.resolve();
assert.equal(document.title, 'Quota · agent-handoff');
assert.equal($('board-controls').hidden, true);
assert.equal($('quota-standalone-controls').hidden, false);
assert.equal($('board').className, 'quota-standalone-main');
assert.equal(seenPaths.includes('/api/quota'), true);

await $('quota-standalone-refresh').listeners.click();
assert.equal(seenPaths[seenPaths.length - 1], '/api/quota?fresh=1');
""")


if __name__ == "__main__":
    unittest.main()
