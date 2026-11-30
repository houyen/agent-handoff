import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support import TempDirTestCase, git, make_git_repo
from test_worktree_manager import ManagerBase

from agent_handoff.worktree_git import snapshot_tree
from agent_handoff.copy_guard import secret_reason

APP_JS = Path(__file__).resolve().parents[1] / "src" / "agent_handoff" / "web" / "app.js"

# Fake credentials are assembled at run time so this file never holds a string a scanner would flag.
AWS_LIKE = "AKIA" + "ABCDEFGHIJKLMNOP"
PRIVATE_KEY_HEADER = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"


def listed(repo, tree):
    return set(git(repo, "ls-tree", "-r", "--name-only", tree).splitlines())


class SecretReasonTest(unittest.TestCase):
    def reason(self, rel, text=""):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return secret_reason(Path(folder), rel)

    def test_secret_looking_names_are_caught(self):
        for rel in (".env", ".env.local", "prod.pem", "deploy.key", "id_rsa", "sub/id_ed25519",
                    "service-account-prod.json", "credentials.json", "api_token.txt", "client_secret.yaml",
                    ".aws/config", ".ssh/known_hosts", ".npmrc", ".netrc", "store.p12"):
            self.assertEqual(self.reason(rel, "x"), "name", rel)

    def test_templates_and_plain_source_files_are_kept(self):
        for rel in (".env.example", ".env.sample", "notes.txt", "README.md", "tokenizer.py", "secrets_helper.py",
                    "src/credential_store.ts", "keyboard.txt"):
            self.assertIsNone(self.reason(rel, "plain text"), rel)

    def test_secret_content_is_caught_whatever_the_name(self):
        self.assertEqual(self.reason("notes.txt", f"key = {AWS_LIKE}"), "content")
        self.assertEqual(self.reason("deploy.sh", PRIVATE_KEY_HEADER + "\nabc"), "content")
        self.assertEqual(self.reason("a.py", "t = 'ghp_" + "a" * 36 + "'"), "content")

    def test_binary_and_huge_files_are_not_content_scanned(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "blob.bin").write_bytes(b"\x00\x01" + AWS_LIKE.encode())
            self.assertIsNone(secret_reason(Path(folder), "blob.bin"))


class SnapshotLeavesSecretsOutTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {"LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = make_git_repo(self.tmp, "main checkout")
        (self.repo / "draft.txt").write_text("not tracked yet\n", encoding="utf-8")
        (self.repo / "tokenizer.py").write_text("print(1)\n", encoding="utf-8")
        (self.repo / ".env").write_text("A=1\n", encoding="utf-8")
        (self.repo / ".env.example").write_text("A=\n", encoding="utf-8")
        (self.repo / "notes.txt").write_text(f"aws {AWS_LIKE}\n", encoding="utf-8")
        (self.repo / "keys").mkdir()
        (self.repo / "keys" / "deploy.pem").write_text("x\n", encoding="utf-8")

    def test_untracked_secrets_are_left_out_and_reported_by_path_only(self):
        left_out = []
        tree = snapshot_tree(self.repo, left_out=left_out)
        names = listed(self.repo, tree)
        self.assertTrue({"draft.txt", "tokenizer.py", ".env.example"} <= names)
        self.assertFalse({".env", "notes.txt", "keys/deploy.pem"} & names)
        self.assertEqual(sorted(left_out), [".env", "keys/deploy.pem", "notes.txt"])

    def test_without_the_report_argument_nothing_is_filtered(self):
        # The agent's own worktree is captured unfiltered: a file it created must never vanish from its diff.
        self.assertIn(".env", listed(self.repo, snapshot_tree(self.repo)))

    def test_tracked_files_are_not_touched_even_when_they_look_secret(self):
        (self.repo / "seed.pem").write_text("committed\n", encoding="utf-8")
        git(self.repo, "add", "seed.pem")
        git(self.repo, "commit", "-q", "-m", "tracked")
        left_out = []
        self.assertIn("seed.pem", listed(self.repo, snapshot_tree(self.repo, left_out=left_out)))
        self.assertNotIn("seed.pem", left_out)

    def test_the_repository_itself_is_left_exactly_as_it_was(self):
        before = git(self.repo, "status", "--porcelain=v2")
        snapshot_tree(self.repo, left_out=[])
        self.assertEqual(git(self.repo, "status", "--porcelain=v2"), before)
        self.assertTrue((self.repo / ".env").exists())


class AgentWorktreeLeavesSecretsOutTest(ManagerBase):
    def setUp(self):
        # The developer's own global ignore file would hide these names before the filter ever sees them.
        environment = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        super().setUp()
        (self.repo / "draft.txt").write_text("not tracked yet\n", encoding="utf-8")
        (self.repo / ".env").write_text("A=1\n", encoding="utf-8")

    def test_the_agents_copy_has_no_secret_files_and_the_card_says_which_were_left_out(self):
        attempt = self.new_attempt()
        row = self.manager.prepare(attempt, str(self.repo), "working_tree")
        path = Path(row["path"])
        self.assertTrue((path / "draft.txt").exists())
        self.assertFalse((path / ".env").exists())
        shown = self.board.get_attempt(attempt)["worktree"]
        self.assertEqual(shown["left_out"], [".env"])
        self.assertTrue((self.repo / ".env").exists())

    def test_the_head_mode_reports_nothing_because_it_copies_nothing_uncommitted(self):
        attempt = self.new_attempt()
        self.manager.prepare(attempt, str(self.repo), "head")
        self.assertEqual(self.board.get_attempt(attempt)["worktree"]["left_out"], [])

    def test_a_file_the_agent_creates_with_a_secret_looking_name_still_reaches_its_diff(self):
        attempt = self.new_attempt()
        self.manager.prepare(attempt, str(self.repo), "working_tree")
        self.edit(attempt, name="token_utils.txt", text="made by the agent\n")
        self.edit(attempt, name=".env.test", text="B=2\n")
        self.finish(attempt)
        row = self.manager.capture(attempt)
        names = listed(Path(row["path"]), row["tree_sha"])
        self.assertTrue({"token_utils.txt", ".env.test"} <= names)


class LeftOutShownTest(unittest.TestCase):
    def test_the_card_text_names_files_never_contents(self):
        source = APP_JS.read_text(encoding="utf-8")
        self.assertIn("left_out", source)
        self.assertIn("look like secrets", source)
        self.assertNotRegex(source, r"innerHTML")
