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
    this.className = ''; this.type = ''; this.disabled = false; this._text = ''; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}
class Text extends Node { constructor(text) { super(); this.textContent = text; } }
const document = { createElement: (tag) => new Element(tag), createTextNode: (text) => new Text(text) };
__H__
__FUNCS__
function find(node, tag) { if (node.tagName === tag) return node;
  for (const child of node.children || []) { const hit = find(child, tag); if (hit) return hit; } return null; }
function texts(node, out = []) { if (node.tagName === 'p' || node.tagName === 'span') out.push(node.textContent);
  for (const child of node.children || []) texts(child, out); return out; }
const base = { can_keep_open: false, keep_open_requested: false, released: false, reusable: false, closes_after_result: true };
const cases = {
  closable: { ...base, can_keep_open: true },
  requested: { ...base, keep_open_requested: true },
  released: { ...base, released: true },
  writing: { ...base, closes_after_result: false },
  reusable: { ...base, reusable: true, closes_after_result: false },
  cancelled: { ...base, can_keep_open: false },
  // an old server that does not send the new field must not make the page claim a policy it cannot know
  legacy: { can_keep_open: true, keep_open_requested: false, released: false, reusable: false },
};
const result = {};
for (const [name, session] of Object.entries(cases)) {
  const node = renderSession({ attempt_id: 'AT-1', session });
  result[name] = { texts: node ? texts(node) : [], button: node ? Boolean(find(node, 'button')) : false };
}
process.stdout.write(JSON.stringify(result));
"""


def extract(source: str, start: str, end: str) -> str:
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SessionBlockTest(unittest.TestCase):
    """renderSession must only describe a policy that really applies to the attempt's role."""

    @classmethod
    def setUpClass(cls):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "// Reading window.localStorage")
        funcs = extract(source, "function renderSession(attempt)", "async function keepOpen(")
        script = HARNESS.replace("__H__", helper).replace("__FUNCS__", funcs)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_a_read_only_session_offers_the_button_and_says_it_will_close(self):
        got = self.out["closable"]
        self.assertTrue(got["button"])
        self.assertTrue(any("will be closed" in t for t in got["texts"]), got["texts"])

    def test_a_writing_session_offers_no_button_and_says_it_stays_open(self):
        got = self.out["writing"]
        self.assertFalse(got["button"])
        self.assertTrue(any("stays open" in t for t in got["texts"]), got["texts"])
        self.assertFalse(any("closed" in t or "close" in t for t in got["texts"]), got["texts"])

    def test_the_other_states_keep_their_messages_and_only_a_kept_open_session_offers_to_let_go(self):
        self.assertTrue(self.out["requested"]["button"])  # "Let it close again": the user may take the request back
        self.assertIn("This agent session will stay open.", self.out["requested"]["texts"])
        self.assertFalse(self.out["released"]["button"])
        self.assertIn("The agent session was closed after its result was stored.", self.out["released"]["texts"])
        self.assertFalse(self.out["reusable"]["button"])
        self.assertIn("This agent terminal is shared and stays open.", self.out["reusable"]["texts"])

    def test_a_session_that_can_no_longer_be_kept_shows_nothing(self):
        got = self.out["cancelled"]
        self.assertFalse(got["button"])
        self.assertEqual(got["texts"], [])

    def test_an_older_server_without_the_field_gets_the_button_but_no_policy_claim(self):
        got = self.out["legacy"]
        self.assertTrue(got["button"])
        self.assertFalse(any("closed" in t or "close" in t for t in got["texts"]), got["texts"])


class SessionSourceTest(unittest.TestCase):
    def test_no_markup_is_built_from_strings(self):
        source = APP_JS.read_text(encoding="utf-8")
        for pattern in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\s*\("):
            self.assertIsNone(re.search(pattern, source), pattern)
