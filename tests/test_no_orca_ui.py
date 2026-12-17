import io
import os
import shutil
import subprocess
import unittest
from contextlib import closing, redirect_stdout
from unittest.mock import Mock, patch

from support import TempDirTestCase
from test_kanban_round2_ui import DOM, WEB, extract

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.cli import run
from agent_handoff.errors import TransportError
from agent_handoff.service import orca_targets_provider


class HeadlessServiceTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.home / "agents.json")
        self.registry.add(AgentProfile(name="local", agent_cli="claude", host="subprocess",
                                       model="sonnet", pool="local-pool", model_tiers={"strong": [["sonnet"]]}))
        self.registry.add(AgentProfile(name="remote", agent_cli="codex", model="gpt-6-luna"))

    def test_profiles_stay_listed_during_an_orca_outage_and_recover(self):
        cli = Mock()
        cli.call.side_effect = [TransportError("offline", code="orca_not_found"), {"terminals": []}]
        targets = orca_targets_provider(self.registry, cli=cli)

        offline = targets()
        self.assertTrue(offline["available"])
        self.assertEqual(offline["note"], "")
        by_ref = {item["session_ref"]: item for item in offline["targets"]}
        for name in ("local", "pool:local-pool"):
            self.assertTrue(by_ref[name]["usable"])
            self.assertTrue(by_ref[name]["label"].endswith(" · headless"))
        self.assertFalse(by_ref["remote"]["usable"])
        self.assertEqual(by_ref["remote"]["note"], "Orca is not running")

        recovered = {item["session_ref"]: item for item in targets()["targets"]}
        self.assertTrue(recovered["remote"]["usable"])
        self.assertEqual(recovered["remote"]["note"], "")
        self.assertTrue(recovered["local"]["label"].endswith(" · headless"))

    def test_serve_and_a_subprocess_send_leave_the_sender_lazy(self):
        binary_dir = self.tmp / "bin"
        binary_dir.mkdir()
        claude = binary_dir / "claude"
        claude.write_text("#!/bin/sh\ncat >/dev/null\n", encoding="utf-8")
        claude.chmod(0o700)
        with (
            closing(Board(self.home)) as board,
            patch("agent_handoff.service.AgentHandoffService") as service,
            patch("agent_handoff.sender_terminal.SenderTerminal") as sender,
            patch("agent_handoff.orca_cli.find_orca_binary") as find_orca,
            patch("agent_handoff.orca_cli.subprocess_runner") as orca_runner,
            patch("signal.signal", side_effect=lambda signum, handler: handler()),
            patch.dict(os.environ, {"PATH": f"{binary_dir}{os.pathsep}{os.environ['PATH']}"}),
            redirect_stdout(io.StringIO()),
        ):
            service.return_value.origin = "http://127.0.0.1:1"
            service.return_value.launch_url = service.return_value.quota_launch_url = ""
            service.return_value.port = 1
            find_orca.side_effect = TransportError("offline", code="orca_not_found")
            self.assertEqual(run(["--home", str(self.home), "serve"]), {"stopped": True})
            sender.assert_not_called()

            build_dispatcher = service.call_args.kwargs["dispatcher_factory"]
            dispatcher = build_dispatcher(board)
            transport = dispatcher.transports["subprocess"]
            receipt = transport.send(f"local@path:{self.tmp}", "Prompt", "headless-test")
            self.assertEqual(receipt.ref["profile"], "local")
            for runner in transport._pending_runners:
                runner.wait(timeout=5)
            sender.assert_not_called()
            find_orca.assert_not_called()

            find_orca.side_effect = None
            find_orca.return_value = "/fake/orca"
            sender.return_value.handle.return_value = "term_board"
            orca_runner.return_value.stdout = '{"ok": true, "result": {}}'
            cli = dispatcher.transports["orca-orchestration"]._cli
            cli.call("orchestration", "task-list")
            cli.call("orchestration", "task-list")
            sender.assert_called_once()
            self.assertEqual(orca_runner.call_args.args[0][-3:], ["--from", "term_board", "--json"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class HeadlessSessionsUiTest(unittest.TestCase):
    def test_sessions_stay_hidden_until_available_and_close_on_outage(self):
        html = (WEB / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'<button id="sessions-open"[^>]*\bhidden\b')
        scripts = (
            extract("function h(tag", "// Reading window.localStorage")
            + extract("// Sessions drawer", "// End Sessions drawer")
        )
        checks = r"""
const trigger = $('sessions-open');
trigger.hidden = true;
const dialog = $('sessions');
dialog.showModal = () => { dialog.open = true; };
dialog.close = () => { dialog.open = false; };
const pending = new Map();
let available = false;
let pendingPoll;
const api = async (path) => {
  assert.equal(path, '/api/sessions');
  if (pendingPoll) {
    const wait = pendingPoll;
    pendingPoll = null;
    return wait;
  }
  return { available, note: 'Orca is not reachable', sessions: [] };
};
async function test() {
  await refreshSessionsAvailability();
  assert.equal(trigger.hidden, true);
  available = true;
  await refreshSessionsAvailability();
  assert.equal(trigger.hidden, false);
  await openSessions();
  assert.equal(dialog.open, true);
  assert.equal($('sessions-content').textContent, 'No agent terminals are open.');
  available = false;
  await refreshSessionsAvailability();
  assert.equal(trigger.hidden, true);
  assert.equal(dialog.open, false);
  assert.equal($('sessions-content').textContent, '');
  available = true;
  await refreshSessionsAvailability();
  assert.equal(trigger.hidden, false);
  available = false;
  await openSessions();
  assert.equal(trigger.hidden, true);
  assert.equal(dialog.open, false);
  assert.equal($('sessions-content').textContent, '');
  available = true;
  await refreshSessionsAvailability();
  let finishPoll;
  pendingPoll = new Promise((resolve) => { finishPoll = resolve; });
  const poll = refreshSessionsAvailability();
  const opening = openSessions();
  assert.equal(pendingPoll, null);
  setImmediate(() => finishPoll({ available: false, sessions: [] }));
  await opening;
  assert.equal($('sessions-content').textContent, 'No agent terminals are open.');
  await poll;
  assert.equal(dialog.open, true);
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=DOM + scripts + checks,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
