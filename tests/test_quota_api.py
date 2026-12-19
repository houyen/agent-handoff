from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from support import SRC, TempDirTestCase, make_git_repo
from test_board_actions import ServiceCase

from agent_handoff import board_signin
from agent_handoff.agent_quota import CodexQuotaReader, QuotaReader, parse_codex_limits
from agent_handoff.agents import ANTIGRAVITY_PRESET, AgentProfile, AgentRegistry
from agent_handoff.board import Board
from agent_handoff.service import HTML_CSP, AgentHandoffService

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)


def _usage_payload(gemini_5h: float, gemini_wk: float, claude_5h: float, claude_wk: float, *, claude_5h_started: bool = True) -> str:
    return json.dumps({
        "status": "SUCCESS",
        "num_turns": 0,
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen, Gemini 3.8 Flash",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": gemini_wk, "reset_time": "2026-12-06T14:44:58Z"},
                            {"window": "5h", "remaining_fraction": gemini_5h, "reset_time": "2026-11-30T13:46:28Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": claude_wk, "reset_time": "2026-12-07T03:22:31Z"},
                            {
                                "window": "5h",
                                "remaining_fraction": claude_5h,
                                "reset_time": "2026-11-30T11:30:00Z" if claude_5h_started else "1970-01-01T00:00:00Z",
                            },
                        ],
                    },
                ],
            },
        },
    })


class FakeQuotaRun:
    def __init__(self, responses: dict[str, str | Exception]):
        self.responses = dict(responses)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list, _timeout_s: float) -> tuple[int, str]:
        self.calls.append(list(argv))
        cmd = str(argv[0])
        value = self.responses.get(cmd, "")
        if isinstance(value, Exception):
            raise value
        return 0, value


class QuotaApiTest(ServiceCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        self.now = NOW
        self.registry = AgentRegistry(self.tmp / "agents.json")
        self.registry.add(AgentProfile.from_json({
            "name": "agy",
            "orca_agent": "antigravity",
            "launch": "terminal",
            "terminal_title": "agy",
            "launch_command": "agy",
            "account": "primary",
            "pool": "antigravity",
            **ANTIGRAVITY_PRESET,
        }))
        self.registry.add(AgentProfile.from_json({
            "name": "agy2",
            "orca_agent": "antigravity",
            "launch": "terminal",
            "terminal_title": "agy2",
            "launch_command": "agy2",
            "account": "secondary",
            "pool": "antigravity",
            **ANTIGRAVITY_PRESET,
        }))
        self.registry.add(AgentProfile(name="codex-main", agent_cli="codex", model="gpt-6-luna"))

        self.runner = FakeQuotaRun({
            "agy": _usage_payload(0.86, 0.74, 0.96, 0.48, claude_5h_started=False),
            "agy2": _usage_payload(0.92, 0.88, 0.08, 0.31, claude_5h_started=True),
        })
        self.quota = QuotaReader(run=self.runner, ttl_seconds=600.0, clock=lambda: self.now)
        self.logs: list[str] = []
        self.service = AgentHandoffService(
            self.home,
            agent_registry=self.registry,
            quota_reader=self.quota,
            log=self.logs.append,
        )
        self.service.start()
        self.addCleanup(self.service.stop)
        self.seed = Board(self.home)
        self.addCleanup(self.seed.close)
        self.repo_a = make_git_repo(self.tmp, "book-a")
        self.token = self.service.user_token

    def test_standalone_quota_route_serves_html_shell_with_csp(self):
        for path in ("/quota", "/quota/"):
            status, response, body = self.request("GET", path, token=None)
            self.assertEqual(status, 200, path)
            self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(response.getheader("Content-Security-Policy"), HTML_CSP)
            self.assertIn(b'id="quota-standalone-controls"', body)
            self.assertIn(b'id="quota"', body)
        self.assertEqual(self.service.quota_launch_url, f"{self.service.origin}/quota#token={self.token}")

    def test_quota_endpoint_requires_user_token_and_rejects_capability_token(self):
        status, _, _ = self.request("GET", "/api/quota", token=None)
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/api/quota", token="wrong-token")
        self.assertEqual(status, 401)

        task = self.seed.create_task(self.repo_a, "Card 1")["task_id"]
        cap = self.seed.issue_capability(task, scope="read")
        status, _, data = self.request("GET", "/api/quota", token=cap)
        self.assertEqual(status, 403, data)

    def test_codex_quota_reports_host_login_and_preserves_missing_windows(self):
        reset = self.now + timedelta(hours=4)
        snapshot = parse_codex_limits({"rateLimitsByLimitId": {"codex": {
            "limitId": "codex",
            "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": int(reset.timestamp())},
            "secondary": None,
        }}})
        reader = CodexQuotaReader()
        self.service._codex_quota_reader = reader
        with patch.object(reader, "_fetch", return_value=(snapshot, None)) as fetch:
            accounts = self.api("GET", "/api/quota")["result"]["accounts"]
            self.assertEqual([account["name"] for account in accounts], ["agy", "agy2", "Codex"])
            codex = accounts[-1]
            self.assertEqual(codex["account"], "Board host CLI")
            self.assertTrue(codex["observation_only"])
            self.assertTrue(codex["read_at"])
            self.assertEqual(codex["groups"][0]["five_hour"], {
                "remaining": 75, "resets_at": reset.isoformat(), "started": True,
            })
            self.assertIsNone(codex["groups"][0]["weekly"])
            self.api("GET", "/api/quota")
            fetch.assert_called_once_with("codex")
            self.api("GET", "/api/quota?fresh=1")
            self.assertEqual(fetch.call_count, 2)

    def test_quota_endpoint_returns_accounts_windows_and_reuses_cache_until_fresh(self):
        first = self.api("GET", "/api/quota")["result"]
        self.assertTrue(first["available"])
        self.assertEqual(first["checked_at"], NOW.isoformat())
        self.assertEqual([a["name"] for a in first["accounts"]], ["agy", "agy2"])
        self.assertEqual(len(self.runner.calls), 2)

        agy, agy2 = first["accounts"]
        self.assertEqual(agy["account"], "primary")
        self.assertEqual(agy["pool"], "antigravity")
        self.assertEqual(agy["command"], "agy")
        self.assertTrue(agy["usable"])
        self.assertEqual(agy["read_at"], NOW.isoformat())
        self.assertEqual(agy["groups"][0]["name"], "Gemini Models")
        self.assertEqual(agy["groups"][0]["five_hour"], {
            "remaining": 86,
            "resets_at": "2026-11-30T13:46:28+00:00",
            "started": True,
        })
        self.assertEqual(agy["groups"][0]["weekly"], {
            "remaining": 74,
            "resets_at": "2026-12-06T14:44:58+00:00",
            "started": True,
        })
        self.assertEqual(agy["groups"][0]["headroom"], 74)
        # Unstarted 5h window (epoch reset_time) reports 100% remaining and started=False.
        self.assertEqual(agy["groups"][1]["five_hour"], {
            "remaining": 100,
            "resets_at": None,
            "started": False,
        })

        self.assertEqual(agy2["groups"][1]["five_hour"]["remaining"], 8)
        self.assertEqual(agy2["groups"][1]["headroom"], 8)

        # Second plain read hits the 10-minute cache without running subprocesses again.
        self.runner.responses["agy"] = _usage_payload(0.50, 0.50, 0.50, 0.50)
        cached = self.api("GET", "/api/quota")["result"]
        self.assertEqual(len(self.runner.calls), 2)
        self.assertEqual(cached["accounts"][0]["groups"][0]["five_hour"]["remaining"], 86)

        # Explicit fresh=1 bypasses the cache and reads live usage.
        refreshed = self.api("GET", "/api/quota?fresh=1")["result"]
        self.assertEqual(len(self.runner.calls), 4)
        self.assertEqual(refreshed["accounts"][0]["groups"][0]["five_hour"]["remaining"], 50)

    def test_paused_models_and_failed_reads_are_reported_and_single_model_can_unblock(self):
        until = NOW + timedelta(hours=2)
        self.registry.block("agy2", "quota", model="claude-opus-5-5-high", until=until, when=NOW)
        self.registry.block("agy2", "quota", model="gemini-4-neon-high", until=until, when=NOW)
        self.runner.responses["agy"] = FileNotFoundError("agy missing")

        res = self.api("GET", "/api/quota?fresh=1")["result"]
        agy, agy2 = res["accounts"]
        self.assertEqual(agy["groups"], [])
        self.assertEqual(agy["error"], "command not found")

        self.assertEqual([p["target"] for p in agy2["paused"]], ["claude-opus-5-5-high", "gemini-4-neon-high"])

        # Lift only one model's pause; the other stays active.
        self.api("POST", "/api/agents/agy2/unblock", {"model": "claude-opus-5-5-high"})
        after_one = self.api("GET", "/api/quota")["result"]["accounts"][1]
        self.assertEqual([p["target"] for p in after_one["paused"]], ["gemini-4-neon-high"])

        # Lift remaining pauses on the profile.
        self.api("POST", "/api/agents/agy2/unblock", {})
        after_all = self.api("GET", "/api/quota")["result"]["accounts"][1]
        self.assertEqual(after_all["paused"], [])

    def test_profiles_sharing_an_account_are_grouped_into_one_quota_card_with_per_profile_pauses(self):
        self.registry.add(AgentProfile.from_json({
            "name": "agy-headless",
            "agent_cli": "antigravity",
            "host": "subprocess",
            "account": "primary",
            "pool": "antigravity-headless",
            "launch_args": ["--mode=auto", "--sandbox"],
            **ANTIGRAVITY_PRESET,
        }))
        self.registry.add(AgentProfile.from_json({
            "name": "agy2-headless",
            "agent_cli": "antigravity",
            "host": "subprocess",
            "account": "secondary",
            "quota_command": "agy2",
            "pool": "antigravity-headless",
            "launch_args": ["--mode=auto", "--sandbox"],
            **ANTIGRAVITY_PRESET,
        }))
        until = NOW + timedelta(hours=1)
        self.registry.block("agy2-headless", "quota", model="gemini-4-hydrogen-high", until=until, when=NOW)

        accounts = self.api("GET", "/api/quota")["result"]["accounts"]
        self.assertEqual([a["name"] for a in accounts], ["agy", "agy2"])
        self.assertEqual(accounts[0]["profiles"], ["agy", "agy-headless"])
        self.assertEqual(accounts[0]["pools"], ["antigravity", "antigravity-headless"])
        self.assertEqual(accounts[1]["profiles"], ["agy2", "agy2-headless"])
        self.assertEqual(accounts[1]["paused"], [{
            "profile": "agy2-headless",
            "target": "gemini-4-hydrogen-high",
            "label": "gemini-4-hydrogen-high",
            "cause": "quota",
            "at": NOW.isoformat(),
            "until": until.isoformat(),
        }])

    def test_print_url_includes_standalone_quota_url(self):
        completed = subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(self.home), "serve", "--port", "9123", "--print-url"],
            capture_output=True, text=True, timeout=30, env=dict(os.environ, PYTHONPATH=str(SRC)),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)["result"]
        stored = board_signin.load_or_create(self.home)
        self.assertEqual(result["quota_url"], f"http://127.0.0.1:9123/quota#token={stored}")
