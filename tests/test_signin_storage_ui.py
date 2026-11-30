import shutil
import subprocess
import unittest
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"

HARNESS = """
'use strict';
const assert = require('node:assert/strict');
const key = 'agent-handoff-token';
function fakeStorage(value) {
  const items = new Map();
  if (value !== undefined) items.set(key, value);
  return {
    getItem: (name) => items.get(name) ?? null,
    setItem: (name, item) => items.set(name, item),
    removeItem: (name) => items.delete(name),
  };
}
const window = {};
__FUNCTIONS__
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TokenStorageTest(unittest.TestCase):
    def check_storage(self, script):
        source = APP_JS.read_text(encoding="utf-8")
        start = source.index("function storage(")
        functions = source[start:source.index("let token = ", start)]
        harness = HARNESS.replace("__FUNCTIONS__", functions)
        result = subprocess.run(
            ["node", "-"], input=harness + script, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_fragment_token_replaces_the_stored_token(self):
        self.check_storage("""
window.localStorage = fakeStorage('previous');
window.sessionStorage = fakeStorage('legacy');
assert.equal(loadToken('#token=new-token'), 'new-token');
assert.equal(window.localStorage.getItem(key), 'new-token');
assert.equal(window.sessionStorage.getItem(key), null);
""")

    def test_plain_url_prefers_the_local_token(self):
        self.check_storage("""
window.localStorage = fakeStorage('current');
window.sessionStorage = fakeStorage('legacy');
assert.equal(loadToken(''), 'current');
""")

    def test_plain_url_migrates_a_legacy_session_token(self):
        self.check_storage("""
window.localStorage = fakeStorage();
window.sessionStorage = fakeStorage('legacy');
assert.equal(loadToken(''), 'legacy');
assert.equal(window.localStorage.getItem(key), 'legacy');
""")

    def test_storage_errors_do_not_prevent_token_loading_or_removal(self):
        self.check_storage("""
function blocked() { throw new Error('Storage is blocked'); }
Object.defineProperty(window, 'localStorage', { get: blocked });
window.sessionStorage = { getItem: blocked, setItem: blocked, removeItem: blocked };
assert.equal(loadToken('#token=link-token'), 'link-token');
assert.equal(loadToken(''), '');
assert.doesNotThrow(forgetToken);
""")

    def test_forget_token_clears_both_storages(self):
        self.check_storage("""
window.localStorage = fakeStorage('current');
window.sessionStorage = fakeStorage('legacy');
forgetToken();
assert.equal(window.localStorage.getItem(key), null);
assert.equal(window.sessionStorage.getItem(key), null);
""")


class TokenStorageSourceTest(unittest.TestCase):
    def test_board_uses_the_token_loader_and_shows_the_new_sign_in_instructions(self):
        source = APP_JS.read_text(encoding="utf-8")
        self.assertIn("let token = loadToken(location.hash);", source)
        self.assertNotIn("read('sessionStorage', 'agent-handoff-token')", source)
        self.assertIn(
            'Signed out. Run "agent-handoff serve --print-url" and open the link it prints.',
            source,
        )
