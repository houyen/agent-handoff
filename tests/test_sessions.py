from pathlib import Path
from unittest.mock import Mock, patch

from support import TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff.board import Board
from agent_handoff.service import AgentHandoffService
from agent_handoff.errors import InvalidInput
from agent_handoff.sessions import create_card_from_session, list_sessions


def row(handle, title="Fix the export", agent="claude", path="/x", branch="refs/heads/main", **extra):
    return {"handle": handle, "title": title, "agentIdentity": agent, "worktreePath": path, "branch": branch,
            "connected": True, "writable": True, **extra}


class SessionListTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")

    def test_only_connected_agent_terminals_are_listed(self):
        rows = [row("a"), row("b", agent=None), row("c", agent="codex"), row("d", connected=False),
                row("e", agent="zsh")]
        self.assertEqual([s["handle"] for s in list_sessions(self.board, rows)], ["a", "c"])

    def test_a_session_with_a_card_says_which_and_one_without_says_none(self):
        task = self.board.create_task(self.repo, "BOOK-1")["task_id"]
        self.board.bind_session(task, "orca-terminal", "a")
        listed = {s["handle"]: s for s in list_sessions(self.board, [row("a"), row("b")])}
        self.assertEqual(listed["a"]["task_id"], task)
        self.assertIsNone(listed["b"]["task_id"])

    def test_the_worktree_is_shown_by_name_and_never_as_a_path(self):
        (entry,) = list_sessions(self.board, [row("a", path="/work/checkouts/book-17")])
        self.assertEqual(entry["worktree_label"], "book-17")
        self.assertNotIn("/work", str(entry))

    def test_terminals_the_board_started_itself_are_left_out(self):
        listed = list_sessions(self.board, [row("a"), row("b")], hide={"b"})
        self.assertEqual([s["handle"] for s in listed], ["a"])


class CardFromSessionTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)
        self.repo = make_git_repo(self.tmp, "book")

    def test_a_card_is_made_in_the_sessions_repo_with_the_session_as_its_binding(self):
        made = create_card_from_session(self.board, row("a", path=str(self.repo)), title=None)
        task = self.board.get_task(made["task_id"])
        self.assertEqual(task["title"], "Fix the export")
        self.assertEqual(task["sessions"], [{"adapter": "orca-terminal", "session_ref": "a"}])
        self.assertTrue(made["created"])

    def test_a_session_is_only_bound_through_an_adapter_with_live_sessions(self):
        for adapter in ("orca-orchestration", "made-up"):
            with self.subTest(adapter=adapter):
                with self.assertRaises(InvalidInput):
                    create_card_from_session(self.board, row("a", path=str(self.repo)), title=None, adapter=adapter)
                with self.assertRaises(InvalidInput):
                    create_card_from_session(self.board, dict(row("b", path=str(self.repo)), adapter=adapter), title=None)

    def test_a_session_that_already_has_a_card_is_not_given_a_second_one(self):
        first = create_card_from_session(self.board, row("a", path=str(self.repo)), title=None)
        second = create_card_from_session(self.board, row("a", path=str(self.repo)), title="another")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertFalse(second["created"])

    def test_a_title_the_user_gives_wins_and_a_blank_one_falls_back_to_the_session_name(self):
        self.assertEqual(self.board.get_task(create_card_from_session(self.board, row("a", path=str(self.repo)), title="My card")["task_id"])["title"], "My card")
        blank = create_card_from_session(self.board, row("b", title="", path=str(self.repo)), title="  ")
        self.assertTrue(self.board.get_task(blank["task_id"])["title"].startswith("claude session"))


class SessionApiTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.rows = [row("term_1", path=str(self.repo_a)), row("term_2", title="Other", path=str(self.repo_b), agent="codex")]
        self.service._sessions_provider = lambda: {"available": True, "note": "", "sessions": self.rows}

    def test_list_reuses_provider_result_until_four_seconds_have_elapsed(self):
        provider = Mock(side_effect=[
            {"available": True, "sessions": self.rows[:1]},
            {"available": True, "sessions": self.rows[1:]},
        ])
        self.service._sessions_provider = provider
        with patch("agent_handoff.service.time.monotonic", return_value=100.0) as clock:
            first = self.result("GET", "/api/sessions")
            clock.return_value = 103.9
            self.assertEqual(self.result("GET", "/api/sessions"), first)
            provider.assert_called_once_with()

            clock.return_value = 104.0
            refreshed = self.result("GET", "/api/sessions")
            self.assertEqual([s["handle"] for s in refreshed["sessions"]], ["term_2"])
            self.assertEqual(provider.call_count, 2)

    def test_card_creation_fetches_fresh_sessions_and_invalidates_list_cache(self):
        provider = Mock(side_effect=[
            {"available": True, "sessions": self.rows[:1]},
            {"available": True, "sessions": self.rows[1:]},
            {"available": True, "sessions": self.rows},
        ])
        self.service._sessions_provider = provider
        with patch("agent_handoff.service.time.monotonic", return_value=100.0):
            self.result("GET", "/api/sessions")
            card = self.result("POST", "/api/sessions/card", {"handle": "term_2", "event_id": "e1"})
            self.assertTrue(card["created"])
            self.assertEqual(provider.call_count, 2)

            listed = {s["handle"]: s for s in self.result("GET", "/api/sessions")["sessions"]}
            self.assertEqual(listed["term_2"]["task_id"], card["task_id"])
            self.assertEqual(provider.call_count, 3)

    def test_list_retries_after_provider_exception(self):
        provider = Mock(side_effect=[
            RuntimeError("provider failed"),
            {"available": True, "sessions": self.rows},
        ])
        self.service._sessions_provider = provider
        with patch("agent_handoff.service.time.monotonic", return_value=100.0):
            self.assertEqual(self.error_code("GET", "/api/sessions", status=500), "internal_error")
            recovered = self.result("GET", "/api/sessions")
            self.assertEqual([s["handle"] for s in recovered["sessions"]], ["term_1", "term_2"])
            self.assertEqual(self.result("GET", "/api/sessions"), recovered)
            self.assertEqual(provider.call_count, 2)

    def test_the_list_shows_every_session_and_which_have_cards(self):
        got = self.result("GET", "/api/sessions")
        self.assertEqual([s["handle"] for s in got["sessions"]], ["term_1", "term_2"])
        self.assertTrue(all(s["task_id"] is None for s in got["sessions"]))

    def test_making_a_card_from_a_session_binds_it_and_a_repeat_changes_nothing(self):
        body = {"handle": "term_1", "title": "Fix the export", "event_id": "e1"}
        first = self.result("POST", "/api/sessions/card", body)
        self.assertTrue(first["created"])
        again = self.result("POST", "/api/sessions/card", {**body, "event_id": "e2"})
        self.assertEqual(again["task_id"], first["task_id"])
        listed = {s["handle"]: s for s in self.result("GET", "/api/sessions")["sessions"]}
        self.assertEqual(listed["term_1"]["task_id"], first["task_id"])

    def test_an_unknown_session_is_not_found_and_only_the_user_may_do_this(self):
        self.assertEqual(self.error_code("POST", "/api/sessions/card", {"handle": "term_9", "event_id": "e"}, status=404), "not_found")
        token = self.seed.issue_capability(self.make_card()[0], "comment", label="x")
        self.assertEqual(self.error_code("GET", "/api/sessions", token=token, status=403), "forbidden")
        self.assertEqual(self.error_code("POST", "/api/sessions/card", {"handle": "term_1"}, token=token, status=403), "forbidden")

    def test_without_a_host_the_list_says_so_instead_of_failing(self):
        self.service._sessions_provider = lambda: {"available": False, "note": "Orca is not reachable", "sessions": []}
        got = self.result("GET", "/api/sessions")
        self.assertFalse(got["available"])
        self.assertEqual(got["sessions"], [])
