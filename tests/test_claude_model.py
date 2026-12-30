import json
import re

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base
from support import TempDirTestCase

from agent_handoff.agents import AgentProfile
from agent_handoff.claude_model import config_dir_of, model_used
from agent_handoff.model_report import model_report


def write_transcript(config, copy, rows, name="s1.jsonl"):
    folder = config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(copy))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows), encoding="utf-8")


def said(model, **extra):
    return {"type": "assistant", "message": {"model": model, "content": "private words"}, **extra}


class ModelUsedTest(TempDirTestCase):
    def test_the_last_real_model_of_the_session_is_reported(self):
        copy = self.tmp / "ah-at-1"
        write_transcript(self.tmp, copy, [{"type": "user"}, said("claude-sonnet-5-5"), "not json", said("claude-sonnet-5-6"),
                                          said("claude-haiku-5-5", isSidechain=True), said("<synthetic>")])
        self.assertEqual(model_used(copy, self.tmp), "claude-sonnet-5-6")

    def test_no_transcript_means_unknown(self):
        self.assertIsNone(model_used(self.tmp / "nothing", self.tmp))

    def test_a_profile_may_keep_its_own_config_folder(self):
        work = AgentProfile(name="w", agent_cli="claude", launch="terminal", terminal_title="w",
                            launch_command=f"CLAUDE_CONFIG_DIR={self.tmp}/work claude --model opus")
        self.assertEqual(config_dir_of(work, {}), self.tmp / "work")
        plain = AgentProfile(name="p", agent_cli="claude", model="opus")
        self.assertEqual(config_dir_of(plain, {"CLAUDE_CONFIG_DIR": "/cfg"}).as_posix(), "/cfg")


class RecordModelsTest(base.DispatchBase):
    def finished(self, profile, copy):
        key = self.submit()["intent_key"]
        self.dispatcher.run_once()
        attempt = self.board.get_intent(key)["attempts"][-1]["attempt_id"]
        self.board.store.execute_write(
            "INSERT INTO attempt_worktrees (attempt_id, name, path, repo_path, base_commit, state, created_at, updated_at)"
            " VALUES (?, 'ah', ?, '/r', 'c', 'created', 'now', 'now')", (attempt, str(copy)))
        self.board.complete_attempt(attempt, "succeeded", {"via": "test", "ref": {"profile": profile}})
        return attempt

    def setUp(self):
        super().setUp()
        self.board.agent_registry.add(AgentProfile(
            name="ops", agent_cli="claude", launch="terminal", terminal_title="ops",
            launch_command=f"CLAUDE_CONFIG_DIR={self.tmp}/cfg claude --model sonnet"))

    def test_an_alias_run_shows_and_reports_the_version_that_answered(self):
        copy = self.tmp / "ah-at-9"
        write_transcript(self.tmp / "cfg", copy, [said("claude-sonnet-5-6")])
        attempt = self.finished("ops", copy)
        self.assertEqual(self.dispatcher.record_models(), [attempt])
        self.assertEqual(self.board.get_attempt(attempt)["actual_model"], "claude-sonnet-5-6")
        self.assertEqual([(m["model"], m["succeeded"]) for m in model_report(self.board)["models"]], [("claude-sonnet-5-6", 1)])
        self.assertEqual(self.dispatcher.record_models(), [])

    def test_an_attempt_without_an_answer_is_looked_up_once(self):
        attempt = self.finished("ops", self.tmp / "gone")
        self.assertEqual(self.dispatcher.record_models(), [])
        self.assertIsNone(self.board.get_attempt(attempt)["actual_model"])
        self.assertEqual(self.board.attempts_without_model(), [])
