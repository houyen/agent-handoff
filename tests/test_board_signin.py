"""The board's user token survives restarts, so a bookmarked URL keeps working. Fake data only."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest

from support import SRC, TempDirTestCase

from agent_handoff import board_signin
from agent_handoff.service import AgentHandoffService


class ServiceTokenFileTest(TempDirTestCase):
    def test_token_is_created_once_and_reused(self):
        first = board_signin.load_or_create(self.home)
        second = board_signin.load_or_create(self.home)
        self.assertEqual(first, second)
        self.assertGreaterEqual(len(first), 32)
        stored = json.loads((self.home / "service.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["user_token"], first)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions only")
    def test_token_file_and_home_are_private(self):
        board_signin.load_or_create(self.home)
        self.assertEqual(stat.S_IMODE((self.home / "service.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)

    def test_unreadable_or_weak_token_is_replaced(self):
        self.home.mkdir(parents=True)
        for content in ("not json", "{}", json.dumps({"user_token": "short"}), json.dumps([1])):
            (self.home / "service.json").write_text(content, encoding="utf-8")
            token = board_signin.load_or_create(self.home)
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual(board_signin.load_or_create(self.home), token)

    def test_other_keys_in_the_file_are_kept(self):
        self.home.mkdir(parents=True)
        (self.home / "service.json").write_text(json.dumps({"note": "keep me"}), encoding="utf-8")
        board_signin.load_or_create(self.home)
        stored = json.loads((self.home / "service.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["note"], "keep me")


class ServicePersistentTokenTest(TempDirTestCase):
    def make_service(self, **kwargs) -> AgentHandoffService:
        service = AgentHandoffService(self.home, port=0, **kwargs)
        self.addCleanup(service.board.close)
        self.addCleanup(service._server.server_close)
        return service

    def test_persistent_token_is_the_same_after_a_restart(self):
        first = self.make_service(persistent_token=True)
        second = self.make_service(persistent_token=True)
        self.assertEqual(first.user_token, second.user_token)
        self.assertEqual(first.user_token, board_signin.load_or_create(self.home))

    def test_default_token_is_fresh_each_time(self):
        first = self.make_service()
        second = self.make_service()
        self.assertNotEqual(first.user_token, second.user_token)
        self.assertFalse((self.home / "service.json").exists())


class ServePrintUrlTest(TempDirTestCase):
    def test_print_url_shows_the_stored_url_without_starting_a_server(self):
        completed = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "serve", "--port", "9123", "--print-url"],
            capture_output=True, text=True, timeout=30, env=dict(os.environ, PYTHONPATH=str(SRC)),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)["result"]
        token = board_signin.load_or_create(self.home)
        self.assertEqual(result["url"], f"http://127.0.0.1:9123/#token={token}")


if __name__ == "__main__":
    unittest.main()
