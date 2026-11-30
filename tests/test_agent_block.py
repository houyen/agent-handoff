import json
from datetime import datetime, timezone

from support import TempDirTestCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.errors import TransportError

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


class AgentBlockTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile(name="agy", orca_agent="antigravity", model="gemini-3.8-flash-high"))

    def test_a_blocked_profile_is_refused_with_its_reason(self):
        self.registry.set_blocked("agy", "quota", when=NOW)
        with self.assertRaises(TransportError) as raised:
            self.registry.require_usable("agy")
        self.assertEqual(raised.exception.code, "agent_quota_blocked")
        self.assertIn("agent unblock", str(raised.exception))

    def test_unblocking_makes_it_usable_again(self):
        self.registry.set_blocked("agy", "quota", when=NOW)
        self.registry.clear_blocked("agy")
        self.assertEqual(self.registry.require_usable("agy").name, "agy")
        self.assertIsNone(self.registry.get("agy").blocked_at)

    def test_the_block_survives_enable_and_disable(self):
        self.registry.set_blocked("agy", "quota", when=NOW)
        self.registry.set_enabled("agy", False)
        self.registry.set_enabled("agy", True)
        self.assertEqual(self.registry.get("agy").blocked_reason, "quota")

    def test_replacing_a_profile_clears_the_block(self):
        # The usual fix for a spent quota is a different model: re-adding the profile is that decision.
        self.registry.set_blocked("agy", "quota", when=NOW)
        self.registry.add(AgentProfile(name="agy", orca_agent="antigravity", model="gemini-4-neon-low"), replace=True)
        self.assertEqual(self.registry.require_usable("agy").model, "gemini-4-neon-low")

    def test_old_files_without_the_new_fields_still_load(self):
        path = self.tmp / "old.json"
        path.write_text(json.dumps({"agents": [{"name": "codex", "orca_agent": "codex", "model": "gpt-6-luna"}]}), encoding="utf-8")
        self.assertIsNone(AgentRegistry(path).get("codex").blocked_at)

    def test_unknown_names_are_not_found(self):
        from agent_handoff.errors import NotFound
        with self.assertRaises(NotFound):
            self.registry.set_blocked("nope", "quota", when=NOW)
        with self.assertRaises(NotFound):
            self.registry.clear_blocked("nope")


class ProfileValidationTest(TempDirTestCase):
    def test_a_new_session_profile_must_name_a_model_because_the_host_requires_one(self):
        from agent_handoff.errors import InvalidInput
        registry = AgentRegistry(self.tmp / "agents.json")
        with self.assertRaises(InvalidInput) as raised:
            registry.add(AgentProfile(name="codex", orca_agent="codex"))
        self.assertIn("model", str(raised.exception))
