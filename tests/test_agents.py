import json
import os
import subprocess
import sys
from datetime import date

from support import SRC, TempDirTestCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.errors import InvalidInput, NotFound, TransportError


def codex(**overrides) -> AgentProfile:
    fields = dict(name="codex-main", agent_cli="codex", model="gpt-6-luna", effort="low")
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
        self.assertEqual(again.agent_cli, "codex")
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
            codex(agent_cli=" "),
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
        self.registry.add(AgentProfile(name="agy2", agent_cli="antigravity", launch="terminal",
                                       terminal_title="agy2", account="second"))
        self.registry.add(AgentProfile(name="agy", agent_cli="antigravity", model="gemini-3.8-flash-medium"))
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

    def test_old_orca_agent_key_loads_as_agent_cli_and_saving_writes_only_new_keys(self):
        self.path.write_text(
            json.dumps({"agents": [{"name": "codex-old", "orca_agent": "codex", "model": "gpt-6-luna"}]}),
            encoding="utf-8",
        )
        loaded = AgentRegistry(self.path).get("codex-old")
        self.assertEqual(loaded.agent_cli, "codex")
        self.assertEqual(loaded.host, "orca")
        self.assertEqual(loaded.launch_args, [])
        self.registry.set_enabled("codex-old", False)
        saved = json.loads(self.path.read_text(encoding="utf-8"))["agents"][0]
        self.assertEqual(saved["agent_cli"], "codex")
        self.assertEqual(saved["host"], "orca")
        self.assertEqual(saved["launch_args"], [])
        self.assertNotIn("orca_agent", saved)

    def test_both_agent_cli_and_orca_agent_matching_is_accepted_and_conflicting_is_rejected(self):
        same = AgentProfile.from_json({
            "name": "same", "agent_cli": "codex", "orca_agent": "codex", "model": "gpt-6-luna",
        })
        self.assertEqual(same.agent_cli, "codex")
        with self.assertRaises(InvalidInput):
            AgentProfile.from_json({
                "name": "conflict", "agent_cli": "claude", "orca_agent": "codex", "model": "m1",
            })
        self.path.write_text(
            json.dumps({"agents": [{"name": "conflict", "agent_cli": "claude", "orca_agent": "codex", "model": "m1"}]}),
            encoding="utf-8",
        )
        with self.assertRaises(InvalidInput):
            AgentRegistry(self.path).list()

    def test_subprocess_host_validation_and_launch_args(self):
        twelve = [f"--arg-{i}" for i in range(12)]
        for cli_name in ("claude", "codex", "antigravity"):
            profile = AgentProfile(
                name=f"{cli_name}-sub", agent_cli=cli_name, host="subprocess", model="m1",
                launch_args=twelve, hold_for_quota=(cli_name == "codex"),
            )
            self.registry.add(profile)
            reloaded = AgentRegistry(self.path).get(profile.name)
            self.assertEqual(reloaded.host, "subprocess")
            self.assertEqual(reloaded.launch_args, twelve)

        # Tiered subprocess profiles (e.g. antigravity preset) need no fixed model.
        from agent_handoff.agents import ANTIGRAVITY_PRESET
        tiered = AgentProfile(
            name="agy-sub-tiered", agent_cli="antigravity", host="subprocess",
            quota_command="agy2", launch_args=["--mode=auto", "--sandbox"], **ANTIGRAVITY_PRESET,
        )
        self.registry.add(tiered)
        self.assertIsNone(AgentRegistry(self.path).get("agy-sub-tiered").model)

        bad = [
            AgentProfile(name="bad-host", agent_cli="codex", host="docker", model="m1"),
            AgentProfile(name="bad-cli", agent_cli="gemini", host="subprocess", model="m1"),
            AgentProfile(name="bad-launch", agent_cli="claude", host="subprocess", launch="terminal", terminal_title="t"),
            AgentProfile(name="bad-hold", agent_cli="claude", host="subprocess", model="m1", hold_for_quota=True),
            AgentProfile(name="orca-args", agent_cli="codex", host="orca", model="m1", launch_args=["--foo"]),
            AgentProfile(name="too-many", agent_cli="codex", host="subprocess", model="m1", launch_args=[*twelve, "--extra"]),
            AgentProfile(name="bad-word-edge", agent_cli="codex", host="subprocess", model="m1", launch_args=[" --a"]),
            AgentProfile(name="bad-word-semi", agent_cli="codex", host="subprocess", model="m1", launch_args=["foo;rm"]),
            AgentProfile(name="bad-word-empty", agent_cli="codex", host="subprocess", model="m1", launch_args=[""]),
            AgentProfile(name="bad-type", agent_cli="codex", host="subprocess", model="m1", launch_args="--foo"),  # type: ignore[arg-type]
        ]
        for profile in bad:
            with self.subTest(name=profile.name):
                with self.assertRaises(InvalidInput):
                    self.registry.add(profile)

    def test_launch_args_allow_narrow_tool_permissions_but_no_shell_characters(self):
        # launch_args become argv directly (no shell), so a narrow permission pattern must fit in one word.
        good = ["--allowedTools=Bash(git *)", "--allowedTools", "Bash(git diff:*),Read", "--model=x"]
        self.registry.add(AgentProfile(name="narrow", agent_cli="claude", host="subprocess", model="m1",
                                       launch_args=good))
        self.assertEqual(AgentRegistry(self.path).get("narrow").launch_args, good)
        for index, arg in enumerate(["a|b", "a&b", "$(x)", "`x`", "a'b", 'a"b', "a<b", "a>b", "a\\b",
                                     "a\nb", "a\tb", "trailing ", "x" * 201, "a!b", "~/x", "a#b"]):
            with self.subTest(arg=arg):
                with self.assertRaises(InvalidInput):
                    self.registry.add(AgentProfile(name=f"shell-{index}", agent_cli="claude", host="subprocess",
                                                   model="m1", launch_args=[arg]))

    def test_pool_cannot_mix_hosts_on_add_or_load(self):
        self.registry.add(AgentProfile(name="orca-a", agent_cli="codex", host="orca", model="m1", pool="shared"))
        with self.assertRaises(InvalidInput):
            self.registry.add(AgentProfile(name="sub-a", agent_cli="codex", host="subprocess", model="m1", pool="shared"))
        # A pool with homogeneous subprocess members is allowed.
        self.registry.add(AgentProfile(name="sub-1", agent_cli="codex", host="subprocess", model="m1", pool="subpool"))
        self.registry.add(AgentProfile(name="sub-2", agent_cli="codex", host="subprocess", model="m1", pool="subpool"))
        with self.assertRaises(InvalidInput):
            self.registry.add(AgentProfile(name="orca-b", agent_cli="codex", host="orca", model="m1", pool="subpool"))
        # Replacing one of two members with a different host is refused; replacing a sole member succeeds.
        with self.assertRaises(InvalidInput):
            self.registry.add(
                AgentProfile(name="sub-2", agent_cli="codex", host="orca", model="m1", pool="subpool"), replace=True
            )
        self.registry.add(
            AgentProfile(name="orca-a", agent_cli="codex", host="subprocess", model="m1", pool="shared"), replace=True
        )
        # Hand-edited agents.json with mixed hosts in one pool is rejected on load.
        bad_path = self.tmp / "mixed.json"
        bad_path.write_text(json.dumps({"agents": [
            {"name": "p1", "agent_cli": "codex", "host": "orca", "model": "m1", "pool": "mix"},
            {"name": "p2", "agent_cli": "codex", "host": "subprocess", "model": "m1", "pool": "mix"},
        ]}), encoding="utf-8")
        with self.assertRaises(InvalidInput):
            AgentRegistry(bad_path).list()


class ReserveDefaultsTest(TempDirTestCase):
    def test_a_new_profile_keeps_a_quarter_of_the_five_hour_window_and_a_tenth_of_the_week(self):
        # P10 calibration (22/12): a p90 Gemini attempt spends 22.7 points of the 5-hour window, a median Claude-group
        # attempt 21.4; weekly sends at 7-10 % finished, and 5 % would have run the Claude group out.
        from agent_handoff.model_router import RouterConfig
        profile = AgentProfile(name="p", agent_cli="antigravity")
        self.assertEqual((profile.reserve_weekly, profile.reserve_five_hour), (0.10, 0.25))
        self.assertEqual((RouterConfig(tiers={}).reserve_weekly, RouterConfig(tiers={}).reserve_five_hour), (0.10, 0.25))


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

    def test_suggested_roles_are_set_kept_on_replace_and_cleared(self):
        add = ("agent", "add", "--name", "codex-main", "--agent-cli", "codex", "--model", "gpt-6-luna")
        self.assertNotIn("suggest_for", self.ok(*add))  # an older board must still read a file that does not use it
        self.ok("agent", "suggest", "--name", "codex-main", "--role", "implementer", "--role", "recorder")
        self.assertEqual(self.ok(*add, "--replace")["suggest_for"], ["implementer", "recorder"])
        self.assertNotEqual(self.run_cli("agent", "suggest", "--name", "codex-main", "--role", "boss").returncode, 0)
        self.assertNotIn("suggest_for", self.ok("agent", "suggest", "--name", "codex-main", "--clear"))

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

    def test_the_antigravity_preset_never_picks_claude_by_itself(self):
        from agent_handoff.agents import ANTIGRAVITY_PRESET

        for ranks in ANTIGRAVITY_PRESET["model_tiers"].values():
            self.assertTrue(ranks)
            self.assertTrue(all(model.startswith("gemini-") for rank in ranks for model in rank))

    def test_the_antigravity_preset_fills_the_tiers_and_route_is_refused_for_a_plain_profile(self):
        self.ok("agent", "add", "--name", "agy", "--orca-agent", "antigravity", "--model", "gemini-3.8-flash-medium",
                "--preset", "antigravity")
        agent = self.ok("agent", "list")["agents"][0]
        self.assertEqual(agent["role_tiers"]["verifier"], "strong")
        self.assertIn("balanced", agent["model_tiers"])
        self.ok("agent", "add", "--name", "plain", "--orca-agent", "codex", "--model", "gpt-6-luna")
        refused = self.run_cli("agent", "route", "--name", "plain")
        self.assertNotEqual(refused.returncode, 0)

    def test_agent_add_supports_agent_cli_host_launch_arg_and_hidden_orca_agent_alias(self):
        added = self.ok(
            "agent", "add", "--name", "claude-sub", "--agent-cli", "claude", "--host", "subprocess",
            "--model", "claude-sonnet-4-6", "--launch-arg=--verbose", "--launch-arg", "mode=fast",
        )
        self.assertEqual(added["agent_cli"], "claude")
        self.assertEqual(added["host"], "subprocess")
        self.assertEqual(added["launch_args"], ["--verbose", "mode=fast"])
        self.assertNotIn("orca_agent", added)

        # Hidden alias --orca-agent still works and writes agent_cli.
        legacy = self.ok("agent", "add", "--name", "legacy-codex", "--orca-agent", "codex", "--model", "gpt-6-luna")
        self.assertEqual(legacy["agent_cli"], "codex")
        self.assertEqual(legacy["host"], "orca")
        self.assertNotIn("orca_agent", legacy)

        # Conflicting --agent-cli and --orca-agent or missing both fail cleanly.
        conflict = self.run_cli("agent", "add", "--name", "bad", "--agent-cli", "claude", "--orca-agent", "codex", "--model", "m1")
        self.assertEqual(conflict.returncode, 2)
        self.assertEqual(json.loads(conflict.stderr)["error"]["code"], "invalid_input")
        missing = self.run_cli("agent", "add", "--name", "bad2", "--model", "m1")
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(json.loads(missing.stderr)["error"]["code"], "invalid_input")

        # --orca-agent is hidden from --help while --agent-cli, --host, --launch-arg are shown.
        help_out = self.run_cli("agent", "add", "--help")
        self.assertEqual(help_out.returncode, 0)
        self.assertIn("--agent-cli", help_out.stdout)
        self.assertIn("--host", help_out.stdout)
        self.assertIn("--launch-arg", help_out.stdout)
        self.assertNotIn("--orca-agent", help_out.stdout)
