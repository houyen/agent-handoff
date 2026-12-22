import json
import os
import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_stalled_ui import APP_JS, HARNESS, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class QuotaHoldUITest(unittest.TestCase):
    def test_queued_step_offers_withdraw_with_confirmation(self):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "// Reading window.localStorage")
        funcs = (
            extract(source, "function attemptStatus(", "function reasonList(")
            + extract(source, "function renderStep(", "async function postUserStepDone(")
            + extract(source, "function renderStalled(", "function renderSession(")
            + extract(source, "function confirmAttemptAction(", "function closeSessionControls(")
        )
        fixture = HARNESS.split("function find(", 1)[0]
        script = fixture.replace("__H__", helper).replace("__FUNCS__", funcs) + """
Element.prototype.focus = function () {};
const statusIcons = { waiting: "○", running: "●" };
const modelChoiceText = () => null;
function buttons(node) {
  return node.tagName === 'button' ? [node] : (node.children || []).flatMap(buttons);
}
(async () => {
  function step(state) {
    return renderStep({step_id: "S-1", position: 1, title: "Work", role: "implementer",
      intent: {attempts: [{attempt_id: "AT-7", state, label: "Queued"}]}});
  }
  const queued = buttons(step("queued"));
  const [withdraw, confirm, cancel] = queued;
  const labels = queued.map((button) => button.textContent);
  withdraw?.listeners.click();
  cancel?.listeners.click();
  const callsAfterCancel = calls.splice(0);
  withdraw?.listeners.click();
  await confirm?.listeners.click();
  console.log(JSON.stringify({labels, callsAfterCancel, send: calls[0], running: buttons(step("running")).length}));
})().catch((error) => { console.error(error); process.exit(1); });
"""
        result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(json.loads(result.stdout), {
            "labels": ["Withdraw", "Yes", "No"],
            "callsAfterCancel": [],
            "send": ["api", "/api/attempts/AT-7/abandon", "POST"],
            "running": 0,
        })

    def test_open_drawer_refreshes_when_a_hold_appears_or_its_reason_changes(self):
        source = APP_JS.read_text(encoding="utf-8")
        refresh = extract(source, "// Open drawer refresh", "// End Open drawer refresh")
        script = """
const currentId = 'T-1';
const document = { activeElement: null };
const reloads = [];
async function loadDetail(id) { reloads.push(id); }
""" + refresh + """
(async () => {
  drawerRefresh = { id: currentId, fingerprint: null, editors: new Set() };
  const card = { revision: 1, updated_at: "unchanged", held: null };
  for (const reason of [null, "busy", "paused", "paused"]) {
    card.held = reason ? { "AT-1": {reason, until: null} } : null;
    await refreshOpenDetail(card);
  }
  console.log(JSON.stringify(reloads));
})();
"""
        result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(json.loads(result.stdout), ["T-1", "T-1"])

    def test_status_shows_the_hold_reason_and_local_reset_time(self):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "function liveSteps(")
        funcs = extract(source, "function attemptStatus(", "function reasonList(")
        script = """
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = ""; }
  append(child) { this.children.push(child); }
  setAttribute() {}
}
const document = { createElement: (tag) => new Node(tag), createTextNode: () => new Node("#text") };
const statusIcons = { waiting: "○" };
""" + helper + funcs + """
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : ["2026-12-13T09:00:00Z"])); }
};
const cases = [
  ["quota_low", "2026-12-13T11:57:00Z"],
  ["quota_low", "2026-12-14T11:57:00Z"],
  ["busy", null], ["previous_failed", null], ["quota_unknown", null], ["paused", null],
];
console.log(JSON.stringify(cases.map(([reason, until]) => {
  const status = attemptStatus({state: "queued", label: "Queued", held: {reason, until}});
  const node = statusLabel(status);
  return [status[0], node.children[1].textContent];
})));
"""
        result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True,
                                timeout=10, env={**os.environ, "TZ": "Asia/Ho_Chi_Minh"})
        labels = json.loads(result.stdout)
        self.assertEqual(labels[0], ["waiting", "Waiting: Codex quota resets 18:57"])
        self.assertRegex(labels[1][1], r"Waiting: Codex quota resets .*14.*18:57")
        self.assertEqual(labels[2:], [["waiting", text] for text in (
            "Waiting: another Codex task is running",
            "Waiting: the last Codex task failed; lift the pause to continue",
            "Waiting: quota could not be read",
            "Waiting: Codex is paused",
        )])
