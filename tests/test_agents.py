import json
import os
import subprocess
import sys
from datetime import date

from support import SRC, TempDirTestCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.errors import InvalidInput, NotFound, TransportError


def codex(**overrides) -> AgentProfile:
    fields = dict(name="codex-main", orca_agent="codex", model="gpt-6-luna", effort="low")
    fields.update(overrides)
    return AgentProfile(**fields)


class AgentRegistryTest(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.tmp / "agents.json"
        self.registry = AgentRegistry(self.path)

    def test_missing_file_is_an_empty_registry(self):
        self.assertEqual(self.registry.list(), [])

    def test_add_persists_and_reloads(self):
        self.registry.add(codex(expires_on=date(2026, 12, 25)))
        again = AgentRegistry(self.path).get("codex-main")
        self.assertEqual(again.orca_agent, "codex")
        self.assertEqual(again.expires_on, date(2026, 12, 25))

    def test_add_twice_is_rejected_and_replace_is_explicit(self):
        self.registry.add(codex())
        with self.assertRaises(InvalidInput):
            self.registry.add(codex())
        self.registry.add(codex(model="other-model"), replace=True)
        self.assertEqual(self.registry.get("codex-main").model, "other-model")

    def test_remove_and_unknown_name(self):
        self.registry.add(codex())
        self.registry.remove("codex-main")
        self.assertEqual(self.registry.list(), [])
        with self.assertRaises(NotFound):
            self.registry.remove("codex-main")
        with self.assertRaises(NotFound):
            self.registry.get("codex-main")

    def test_enable_and_disable(self):
        self.registry.add(codex())
        self.registry.set_enabled("codex-main", False)
        self.assertFalse(AgentRegistry(self.path).get("codex-main").enabled)

    def test_usable_before_expiry_and_refused_from_the_expiry_day(self):
        self.registry.add(codex(expires_on=date(2026, 12, 25)))
        self.assertEqual(self.registry.require_usable("codex-main", today=date(2026, 12, 24)).name, "codex-main")
        with self.assertRaises(TransportError) as raised:
            self.registry.require_usable("codex-main", today=date(2026, 12, 25))
        self.assertEqual(raised.exception.code, "agent_expired")

    def test_disabled_and_unknown_agents_are_refused_with_distinct_codes(self):
        self.registry.add(codex(enabled=False))
        with self.assertRaises(TransportError) as disabled:
            self.registry.require_usable("codex-main", today=date(2026, 1, 1))
        self.assertEqual(disabled.exception.code, "agent_disabled")
        with self.assertRaises(TransportError) as unknown:
            self.registry.require_usable("nope", today=date(2026, 1, 1))
        self.assertEqual(unknown.exception.code, "unknown_agent")

    def test_validation_rules(self):
        bad = [
            codex(name="Bad Name"),
            codex(name=""),
            codex(orca_agent=" "),
            codex(launch="sideways"),
            codex(model=None, effort="low"),  # effort needs a model
            codex(launch="terminal", model="m", effort=None),  # model/effort cannot go with --terminal
            codex(launch="terminal", model=None, effort=None, terminal_title=None),  # terminal needs a title
        ]
        for profile in bad:
            with self.subTest(profile=profile):
                with self.assertRaises(InvalidInput):
                    self.registry.add(profile)

    def test_terminal_launch_profile_is_valid_and_effort_is_optional_for_new_launches(self):
        self.registry.add(AgentProfile(name="agy2", orca_agent="antigravity", launch="terminal",
                                       terminal_title="agy2", account="second"))
        self.registry.add(AgentProfile(name="agy", orca_agent="antigravity", model="gemini-3.8-flash-medium"))
        self.assertEqual([p.name for p in self.registry.list()], ["agy", "agy2"])

    def test_corrupt_file_is_an_error_not_an_empty_registry(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(InvalidInput):
            AgentRegistry(self.path).list()

    def test_unknown_fields_in_the_file_are_rejected(self):
        self.path.write_text(json.dumps({"agents": [{"name": "x", "orca_agent": "codex", "surprise": 1}]}),
                             encoding="utf-8")
        with self.assertRaises(InvalidInput):
            AgentRegistry(self.path).list()


class AgentCliTest(TempDirTestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), *args],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC)),
        )

    def ok(self, *args: str) -> dict:
        completed = self.run_cli(*args)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)["result"]

    def test_add_list_disable_check_remove(self):
        self.ok("agent", "add", "--name", "codex-main", "--orca-agent", "codex", "--model", "gpt-6-luna",
                "--effort", "low", "--expires-on", "2026-12-25")
        listed = self.ok("agent", "list")["agents"]
        self.assertEqual([a["name"] for a in listed], ["codex-main"])
        self.assertEqual(listed[0]["expires_on"], "2026-12-25")
        self.ok("agent", "check", "--name", "codex-main", "--today", "2026-12-24")
        expired = self.run_cli("agent", "check", "--name", "codex-main", "--today", "2026-12-25")
        self.assertEqual(expired.returncode, 2)
        self.assertEqual(json.loads(expired.stderr)["error"]["code"], "agent_expired")
        self.ok("agent", "disable", "--name", "codex-main")
        self.assertEqual(self.run_cli("agent", "check", "--name", "codex-main").returncode, 2)
        self.ok("agent", "enable", "--name", "codex-main")
        self.ok("agent", "remove", "--name", "codex-main")
        self.assertEqual(self.ok("agent", "list")["agents"], [])
        self.assertFalse((self.home / "board.sqlite3").exists())  # no board database is created

    def test_fallback_models_are_listed_in_order_and_unblock_can_target_one_model(self):
        from agent_handoff.agents import AgentRegistry
        self.ok("agent", "add", "--name", "agy", "--orca-agent", "antigravity", "--model", "m1",
                "--fallback-model", "m2", "--fallback-model", "m3")
        self.assertEqual(self.ok("agent", "list")["agents"][0]["fallback_models"], ["m2", "m3"])
        registry = AgentRegistry(self.home / "agents.json")
        registry.block("agy", "quota", model="m1")
        registry.block("agy", "quota", model="m2")
        self.ok("agent", "unblock", "--name", "agy", "--model", "m1")
        self.assertEqual(list(registry.get("agy").blocks), ["m2"])
        self.ok("agent", "unblock", "--name", "agy")
        self.assertEqual(registry.get("agy").blocks, {})
        self.assertEqual(self.run_cli("agent", "add", "--name", "bad", "--orca-agent", "codex", "--model", "m1",
                                      "--fallback-model", "m1").returncode, 2)

    def test_the_antigravity_preset_fills_the_tiers_and_route_is_refused_for_a_plain_profile(self):
        self.ok("agent", "add", "--name", "agy", "--orca-agent", "antigravity", "--model", "gemini-3.8-flash-medium",
                "--preset", "antigravity")
        agent = self.ok("agent", "list")["agents"][0]
        self.assertEqual(agent["role_tiers"]["verifier"], "strong")
        self.assertIn("balanced", agent["model_tiers"])
        self.ok("agent", "add", "--name", "plain", "--orca-agent", "codex", "--model", "gpt-6-luna")
        refused = self.run_cli("agent", "route", "--name", "plain")
        self.assertNotEqual(refused.returncode, 0)
