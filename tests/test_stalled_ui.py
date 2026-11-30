import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"

HARNESS = r"""
'use strict';
class Node {}
class Element extends Node {
  constructor(tag) { super(); this.tagName = tag; this.children = []; this.attributes = {}; this.listeners = {};
    this.className = ''; this.type = ''; this.disabled = false; this._text = ''; this.role = ''; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}
class Text extends Node { constructor(text) { super(); this.textContent = text; } }
const document = { createElement: (tag) => new Element(tag), createTextNode: (text) => new Text(text) };
const calls = [];
let currentId = 'T-9';
let nextError = null;
async function api(path, options) { calls.push(['api', path, options.method]);
  if (nextError) { const error = new Error(nextError.message); error.code = nextError.code; throw error; }
  return { state: 'cancelled' }; }
async function loadDetail(id, banner) { calls.push(['loadDetail', id, banner ?? null]); }
function refreshBoard() { calls.push(['refreshBoard']); }
const live = (message) => { calls.push(['live', message]); };
__H__
__FUNCS__
function find(node, tag) { if (node.tagName === tag) return node;
  for (const child of node.children || []) { const hit = find(child, tag); if (hit) return hit; } return null; }
function paragraphs(node, out = []) { if (node.tagName === 'p') out.push(node.textContent);
  for (const child of node.children || []) paragraphs(child, out); return out; }
(async () => {
  const result = {};
  const node = renderStalled({ attempt_id: 'AT-7', stalled: { idle_seconds: 540, host_state: 'ready' } });
  const button = find(node, 'button');
  result.render = { lines: paragraphs(node), button: button.textContent, role: node.role };
  const tiny = renderStalled({ attempt_id: 'AT-7', stalled: { idle_seconds: 5 } });
  result.tiny = paragraphs(tiny)[0];
  const quota = renderStalled({ attempt_id: 'AT-7', stalled: { idle_seconds: 540, cause: 'quota', excerpt: '<b>quota reached</b>' } });
  result.quota = paragraphs(quota).join(' | ');
  const auth = renderStalled({ attempt_id: 'AT-7', stalled: { idle_seconds: 120, cause: 'auth', excerpt: 'not logged in' } });
  result.auth = paragraphs(auth).join(' | ');
  const evil = renderStalled({ attempt_id: '<b>x</b>', stalled: { idle_seconds: 120, host_state: '<script>' } });
  result.evil = paragraphs(evil).join(' ');
  await button.listeners.click();
  result.ok = { calls: calls.splice(0), disabled: button.disabled };
  for (const code of ['not_stalled', 'boom']) {
    nextError = { code, message: `server says ${code}` };
    const target = new Element('button');
    await abandonAttempt('AT-8', target);
    result[code] = { calls: calls.splice(0), disabled: target.disabled };
  }
  process.stdout.write(JSON.stringify(result));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def extract(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


class StalledSourceTest(unittest.TestCase):
    def test_the_block_is_wired_into_the_step_and_uses_the_endpoint(self):
        source = APP_JS.read_text(encoding="utf-8")
        self.assertIn("/abandon", source)
        self.assertIn("if (latest.stalled) children.push(renderStalled(latest));", source)
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\("):
            self.assertIsNone(re.search(pattern, source), pattern)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class StalledBehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "// Reading window.localStorage")
        funcs = extract(source, "function renderStalled(attempt)", "function renderSession(attempt)")
        script = HARNESS.replace("__H__", helper).replace("__FUNCS__", funcs)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_the_warning_says_how_long_and_offers_one_button(self):
        got = self.out["render"]
        self.assertEqual(got["button"], "Stop waiting and cancel this attempt")
        self.assertEqual(got["role"], "alert")
        self.assertIn("idle for 9 min", got["lines"][0])

    def test_a_quota_stop_names_the_cause_quotes_the_line_and_says_how_to_resume(self):
        text = self.out["quota"]
        self.assertIn("usage limit", text)
        self.assertIn("<b>quota reached</b>", text)  # shown as plain text, never parsed
        self.assertIn("fallback", text)  # says that a listed fallback model is used by the next send
        self.assertIn("agent unblock", text)

    def test_a_sign_in_stop_says_so_and_how_to_resume(self):
        text = self.out["auth"]
        self.assertIn("sign in", text)
        self.assertIn("not logged in", text)
        self.assertIn("agent unblock", text)

    def test_a_short_idle_time_never_shows_zero_minutes(self):
        self.assertIn("idle for 1 min", self.out["tiny"])

    def test_server_strings_are_never_interpreted(self):
        self.assertNotIn("<b>", self.out["evil"])
        self.assertNotIn("<script>", self.out["evil"])

    def test_cancelling_reloads_the_card_and_the_board(self):
        got = self.out["ok"]
        self.assertEqual(got["calls"][0], ["api", "/api/attempts/AT-7/abandon", "POST"])
        names = [c[0] for c in got["calls"]]
        self.assertEqual(names, ["api", "live", "loadDetail", "refreshBoard"])

    def test_if_the_agent_came_back_the_real_state_is_shown_with_the_servers_reason(self):
        got = self.out["not_stalled"]
        self.assertIn(["loadDetail", "T-9", "server says not_stalled"], got["calls"])

    def test_any_other_error_re_enables_the_button(self):
        self.assertFalse(self.out["boom"]["disabled"])
