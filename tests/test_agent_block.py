import json
from datetime import datetime, timedelta, timezone

from support import TempDirTestCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.errors import InvalidInput, NotFound, TransportError

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=11)


class AgentBlockTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="agy", orca_agent="antigravity", model="gemini-3.8-flash-high",
                                       fallback_models=["gemini-4-neon-low"]))
        self.registry.add(AgentProfile(name="solo", orca_agent="codex", model="gpt-6-luna"))

    def model(self, name="agy", now=NOW):
        return self.registry.usable_model(name, now=now)[1]

    def test_the_primary_model_is_used_while_nothing_is_blocked(self):
        self.assertEqual(self.model(), "gemini-3.8-flash-high")

    def test_a_spent_model_hands_over_to_the_next_one_on_the_list(self):
        self.registry.block("agy", "quota", model="gemini-3.8-flash-high", when=NOW)
        self.assertEqual(self.model(), "gemini-4-neon-low")
        self.assertEqual(self.registry.require_usable("agy", now=NOW).name, "agy")

    def test_when_every_model_is_spent_the_profile_is_refused_with_the_earliest_reset(self):
        self.registry.block("agy", "quota", model="gemini-3.8-flash-high", until=LATER, when=NOW)
        self.registry.block("agy", "quota", model="gemini-4-neon-low", until=LATER + timedelta(hours=1), when=NOW)
        with self.assertRaises(TransportError) as raised:
            self.registry.usable_model("agy", now=NOW)
        self.assertEqual(raised.exception.code, "agent_quota_blocked")
        self.assertIn(LATER.isoformat(), str(raised.exception))
        self.assertIn("agent unblock", str(raised.exception))

    def test_a_block_with_a_reset_time_lifts_itself_and_one_without_waits_for_the_user(self):
        self.registry.block("agy", "quota", model="gemini-3.8-flash-high", until=LATER, when=NOW)
        self.assertEqual(self.model(now=LATER - timedelta(seconds=1)), "gemini-4-neon-low")
        self.assertEqual(self.model(now=LATER), "gemini-3.8-flash-high")
        self.registry.block("solo", "quota", model="gpt-6-luna", when=NOW)
        with self.assertRaises(TransportError):
            self.registry.usable_model("solo", now=NOW + timedelta(days=30))

    def test_a_sign_in_problem_pauses_the_whole_profile_whatever_models_it_lists(self):
        self.registry.block("agy", "auth", when=NOW)
        with self.assertRaises(TransportError) as raised:
            self.registry.usable_model("agy", now=NOW)
        self.assertEqual(raised.exception.code, "agent_auth_blocked")

    def test_a_profile_without_a_model_is_blocked_as_a_whole(self):
        self.registry.add(AgentProfile(name="agy2", orca_agent="antigravity", launch="terminal", terminal_title="agy2"))
        self.registry.block("agy2", "quota", when=NOW)
        with self.assertRaises(TransportError):
            self.registry.usable_model("agy2", now=NOW)

    def test_unblock_clears_everything_or_one_model(self):
        self.registry.block("agy", "quota", model="gemini-3.8-flash-high", when=NOW)
        self.registry.block("agy", "quota", model="gemini-4-neon-low", when=NOW)
        self.registry.clear_blocked("agy", model="gemini-3.8-flash-high")
        self.assertEqual(self.model(), "gemini-3.8-flash-high")
        self.registry.clear_blocked("agy")
        self.assertEqual(self.registry.get("agy").blocks, {})

    def test_the_block_survives_enable_and_disable(self):
        self.registry.block("solo", "quota", model="gpt-6-luna", when=NOW)
        self.registry.set_enabled("solo", False)
        self.registry.set_enabled("solo", True)
        self.assertIn("gpt-6-luna", self.registry.get("solo").blocks)

    def test_replacing_a_profile_clears_its_blocks(self):
        # The usual fix for a spent quota is a different model: re-adding the profile is that decision.
        self.registry.block("solo", "quota", model="gpt-6-luna", when=NOW)
        self.registry.add(AgentProfile(name="solo", orca_agent="codex", model="gpt-6.2-sol"), replace=True)
        self.assertEqual(self.model("solo"), "gpt-6.2-sol")

    def test_old_files_without_the_new_fields_still_load(self):
        path = self.tmp / "old.json"
        path.write_text(json.dumps({"agents": [{"name": "codex", "orca_agent": "codex", "model": "gpt-6-luna"}]}),
                        encoding="utf-8")
        got = AgentRegistry(path).get("codex")
        self.assertEqual((got.fallback_models, got.blocks), ([], {}))

    def test_unknown_names_are_not_found(self):
        with self.assertRaises(NotFound):
            self.registry.block("nope", "quota", when=NOW)
        with self.assertRaises(NotFound):
            self.registry.clear_blocked("nope")


class ProfileValidationTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")

    def test_a_new_session_profile_must_name_a_model_because_the_host_requires_one(self):
        with self.assertRaises(InvalidInput) as raised:
            self.registry.add(AgentProfile(name="codex", orca_agent="codex"))
        self.assertIn("model", str(raised.exception))

    def test_fallback_models_need_a_model_and_a_new_session_and_no_repeats(self):
        for bad in (
            AgentProfile(name="a", orca_agent="codex", model="m", fallback_models=["m"]),
            AgentProfile(name="a", orca_agent="codex", model="m", fallback_models=["x", "x"]),
            AgentProfile(name="a", orca_agent="antigravity", launch="terminal", terminal_title="t", fallback_models=["x"]),
            AgentProfile(name="a", orca_agent="codex", model="m", fallback_models=[""]),
        ):
            with self.assertRaises(InvalidInput):
                self.registry.add(bad)
