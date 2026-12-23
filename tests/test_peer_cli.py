"""Pairing steps from the command line, and what a paired agent is told."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

import support
from test_board_actions import ServiceCase
from test_peer_steps import PeerBase

from agent_handoff.prompts import ContextPrompt

URL = "http://127.0.0.1:8765"


class PeerPromptTest(PeerBase):
    def prompt(self, attempt, url=URL) -> str:
        return ContextPrompt(self.board, remote_url=url)(self.board.get_attempt(attempt))

    def test_only_a_paired_step_is_told_about_the_other_and_nothing_else_changes(self):
        attempt = self.start(self.step)
        alone = self.prompt(attempt)
        self.assertNotIn("peer send", alone)
        with self.board.store.transaction() as conn:
            conn.execute("UPDATE steps SET peer_group = 'g' WHERE step_id IN (?, ?)", (self.step, self.other))
        paired = self.prompt(attempt)
        self.assertIn(f"peer send --attempt {attempt} --body", paired)
        self.assertIn("You can send 5 messages", paired)
        self.assertIn("end your turn without reporting a result", paired)
        start, end = paired.index("\n\nStep 2 ("), paired.index("\nWhen you finish:")
        self.assertEqual(paired[:start] + paired[end:], alone)

    def test_without_a_running_service_there_is_nothing_to_send_through(self):
        self.pair()
        self.assertNotIn("peer send", self.prompt(self.start(self.step), url=None))

    def test_a_second_attempt_is_told_how_many_messages_are_left(self):
        self.pair()
        attempt = self.start(self.step)
        self.board.add_peer_message(attempt, "one")
        self.assertIn("You can send 4 messages", self.prompt(attempt))


class PeerCommandTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.task, (self.one, self.two) = self.make_card(steps=2)
        (self.home / "service.json").write_text(json.dumps({"user_token": self.token}), encoding="utf-8")

    def board(self, *args, code=0) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_HANDOFF_")}
        env.update(PYTHONPATH=str(support.SRC), AGENT_HANDOFF_URL=self.service.origin, AGENT_HANDOFF_HOME=str(self.home))
        done = subprocess.run([sys.executable, "-m", "agent_handoff", "board", "step", "peer", "--task", self.task,
                               "--step", self.one, *args], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode != 0, code != 0, done.stdout + done.stderr)
        return json.loads(done.stdout or done.stderr)

    def peer_ids(self) -> list:
        return [step["peer_step_id"] for step in self.result("GET", f"/api/tasks/{self.task}")["steps"]]

    def test_pair_clear_and_pair_again(self):
        for _ in range(2):
            self.board("--with", self.two)
            self.assertEqual(self.peer_ids(), [self.two, self.one])
            self.board("--clear")
            self.assertEqual(self.peer_ids(), [None, None])

    def test_allowing_more_twice_adds_up_and_the_card_shows_the_limit(self):
        self.board("--with", self.two)
        self.board("--allow-more", "2")
        self.assertEqual(self.board("--allow-more", "2")["result"]["limit"], 9)
        steps = self.result("GET", f"/api/tasks/{self.task}")["steps"]
        self.assertEqual(steps[0]["peer_usage"], {"used": 0, "limit": 9, "wants_more": False})

    def test_messages_are_listed_for_the_user(self):
        self.board("--with", self.two)
        self.seed.submit_intent(self.task, self.one, {"adapter": "fake", "session_ref": "agent-1"})
        self.result("POST", "/api/dispatch/run", {})
        attempt = self.seed.latest_step_attempt(self.one)["attempt_id"]
        self.seed.add_peer_message(attempt, "fields: id")
        self.assertEqual([m["body"] for m in self.board("--messages")["result"]["messages"]], ["fields: id"])
        self.assertEqual([m["body"] for m in self.result("GET", f"/api/tasks/{self.task}")["peer_messages"]], ["fields: id"])
        cards = [c for column in self.result("GET", "/api/board")["columns"].values() for c in column]
        self.assertEqual([c["peer_activity"] for c in cards], ["waiting"])
        token = self.seed.write_capability(self.task, attempt, "implementer")
        self.assertEqual(self.error_code("POST", f"/api/tasks/{self.task}/steps/{self.one}/peer-allow",
                                         {"extra": 5, "event_id": "e"}, token=token, status=403), "forbidden")

    def test_bad_requests_are_refused(self):
        path = f"/api/tasks/{self.task}/steps/{self.one}/peer"
        self.assertEqual(self.error_code("POST", path, {"event_id": "e"}, status=400), "invalid_input")
        self.assertEqual(self.error_code("POST", path, {"with": self.two}, status=400), "invalid_input")
        self.assertIn("own peer", json.dumps(self.board("--with", self.one, code=1)))


if __name__ == "__main__":
    unittest.main()
