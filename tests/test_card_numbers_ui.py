import shutil
import subprocess
import unittest

from support import TempDirTestCase, make_git_repo
from test_kanban_round2_ui import DOM
from test_session_ui import APP_JS, extract

from agent_handoff import views
from agent_handoff.board import Board


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CardNumbersUiTest(unittest.TestCase):
    def run_node(self, assertions):
        source = APP_JS.read_text(encoding="utf-8")
        helper = extract(source, "function h(tag", "// Reading window.localStorage")
        statuses = extract(source, "const statusIcons =", "const liveTimers =")
        card = extract(source, "function reasonStatus(", "async function openDetail(")
        detail = extract(source, "function drawerDisclosure(", "function nullNode(")
        result = subprocess.run(
            ["node", "-"], input=DOM + helper + statuses + card + detail + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_card_shows_its_task_id_before_the_repo_chip(self):
        self.run_node(r"""
const currentId = null;
const card = { task_id: 'T-8', title: 'Show IDs', repo_name: 'agent-handoff', steps_done: 0, steps_total: 1 };
for (const column of ['ready', 'in_progress', 'needs_user', 'done']) {
  const button = cardButton(card, column, Date.now());
  assert.equal(button.children[0].textContent, 'Show IDs');
  const meta = find(button, (node) => byClass(node, 'card-meta'));
  assert.equal(meta.children[0].className, 'id-chip');
  assert.equal(meta.children[0].textContent, 'T-8');
  assert.equal(meta.children[1].className, 'repo-chip');
}
""")

    def test_open_card_shows_its_task_id_before_the_status(self):
        self.run_node(r"""
const renderAddStep = () => null;
const renderDecision = () => null;
const renderComments = () => null;
$('detail-content').contains = () => false;
document.activeElement = $('detail-close');
renderDetail({ task: { task_id: 'T-8', title: 'Show IDs', status: 'ready' },
  steps: [], artifacts: [], comments: [] }, {}, '');
const [id, status] = $('detail-meta').children;
assert.equal(id.className, 'id-chip');
assert.equal(id.textContent, 'T-8');
assert.equal(byClass(status, 'status-badge'), true);
""")


    def test_closed_card_renders_its_note_and_done_status(self):
        self.run_node(r"""
const currentId = null;
const renderDecision = () => null;
const renderComments = () => null;
$('detail-content').contains = () => false;
document.activeElement = $('detail-close');
const task = { task_id: 'T-8', title: 'Closed elsewhere', status: 'done',
  closure: { note: 'Completed in production' }, steps_total: 0, steps_done: 0 };
const card = cardButton(task, 'done', Date.now());
assert.match(card.textContent, /Completed in production/);
assert.equal(card.draggable, false);
renderDetail({ task, steps: [], artifacts: [], comments: [] }, {}, '');
assert.match($('detail-content').textContent, /Closed: Completed in production/);
assert.doesNotMatch($('detail-content').textContent, /Add a step to start/);
assert.match($('detail-meta').textContent, /Done/);
""")


class CardNumbersSourceTest(unittest.TestCase):
    def test_attempt_history_includes_the_attempt_id(self):
        source = APP_JS.read_text(encoding="utf-8")
        detail = extract(source, "function drawerDisclosure(", "function nullNode(")
        history_row = extract(detail, "className: 'history-row'", "const history =")
        self.assertIn("Attempt ${attempt.number} · ${attempt.attempt_id}", history_row)


class CardNumbersSearchTest(TempDirTestCase):
    def test_board_search_matches_task_id_case_insensitively_and_still_matches_title(self):
        repo = make_git_repo(self.tmp, "example")
        board = Board(self.home)
        self.addCleanup(board.close)
        task_id = board.create_task(repo, "Show IDs")["task_id"]
        board.create_task(repo, "Other card")

        for query in (task_id.lower(), "show ids"):
            with self.subTest(query=query):
                columns = views.board_overview(board, query=query)["columns"]
                matches = [card["task_id"] for cards in columns.values() for card in cards]
                self.assertEqual(matches, [task_id])
