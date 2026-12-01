import json
import os
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_handoff.agent_quota import (
    ModelCatalog,
    QuotaReader,
    group_headroom,
    parse_usage,
    resolve_quota_command,
    subprocess_run,
)

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)

USAGE = json.dumps({
    "status": "SUCCESS", "num_turns": 0,
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models",
         "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen, Orchestrator (Carbon), Gemini 3.8 Flash",
         "buckets": [
             {"window": "weekly", "remaining_fraction": 0.971, "reset_time": "2026-12-06T14:44:58Z"},
             {"window": "5h", "remaining_fraction": 0.9899, "reset_time": "2026-11-30T13:46:28Z"}]},
        {"name": "Claude and GPT models",
         "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
         "buckets": [
             {"window": "weekly", "remaining_fraction": 0.4828, "reset_time": "2026-12-07T03:22:31Z"},
             {"window": "5h", "remaining_fraction": 0.9657, "reset_time": "1970-01-01T00:00:00Z"}]}]}},
})

MODELS = "\n".join([
    "Fetching available models...",
    "gemini-4-neon-high\tGemini 4 Neon (High)", "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)",
    "gemini-pro-orchestrator\tOrchestrator (Carbon)", "gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)",
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)", "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)",
    "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)",
])


class ParseUsageTest(unittest.TestCase):
    def test_groups_windows_and_models_are_read(self):
        snapshot = parse_usage(USAGE)
        self.assertEqual([g.name for g in snapshot.groups], ["Gemini Models", "Claude and GPT models"])
        gemini = snapshot.groups[0]
        self.assertEqual(gemini.models, ["Gemini 4 Neon", "Gemini 4 Hydrogen", "Orchestrator (Carbon)", "Gemini 3.8 Flash"])
        self.assertAlmostEqual(gemini.weekly.remaining, 0.971)
        self.assertAlmostEqual(gemini.five_hour.remaining, 0.9899)
        self.assertEqual(gemini.weekly.resets_at, datetime(2026, 12, 6, 14, 44, 58, tzinfo=timezone.utc))

    def test_an_epoch_reset_time_means_the_window_has_not_started(self):
        self.assertIsNone(parse_usage(USAGE).groups[1].five_hour.resets_at)

    def test_unreadable_output_is_none_never_an_exception(self):
        for bad in ("", "not json", "{}", json.dumps({"command": {"data": {"groups": "x"}}}),
                    json.dumps({"command": {"data": {"groups": [{"name": "g", "buckets": [{"window": "5h"}]}]}}})):
            self.assertIsNone(parse_usage(bad), bad)


class HeadroomTest(unittest.TestCase):
    def test_the_scarcer_window_decides(self):
        group = parse_usage(USAGE).groups[1]
        self.assertAlmostEqual(group_headroom(group, NOW), 0.4828)

    def test_a_window_that_already_reset_counts_as_full(self):
        group = parse_usage(USAGE).groups[0]
        later = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)  # past the 5h reset, week still running
        self.assertAlmostEqual(group_headroom(group, later), 0.971)
        self.assertEqual(group_headroom(group, datetime(2026, 12, 7, tzinfo=timezone.utc)), 1.0)


class CatalogTest(unittest.TestCase):
    def test_a_model_id_maps_to_its_quota_group_through_its_display_name(self):
        catalog = ModelCatalog.parse(MODELS)
        snapshot = parse_usage(USAGE)
        self.assertEqual(snapshot.group_of(catalog, "gemini-4-neon-high").name, "Gemini Models")
        self.assertEqual(snapshot.group_of(catalog, "gemini-pro-orchestrator").name, "Gemini Models")
        self.assertEqual(snapshot.group_of(catalog, "claude-sonnet-5-5-low").name, "Claude and GPT models")
        self.assertEqual(snapshot.group_of(catalog, "gpt-oss-120b-medium").name, "Claude and GPT models")

    def test_an_unknown_model_has_no_group(self):
        self.assertIsNone(parse_usage(USAGE).group_of(ModelCatalog.parse(MODELS), "mystery-1"))


class FakeRun:
    def __init__(self, outputs):
        self.outputs, self.calls = outputs, []

    def __call__(self, argv, timeout_s):
        self.calls.append(argv)
        out = self.outputs.get("usage" if "/usage" in argv else "models")
        if isinstance(out, Exception):
            raise out
        return 0, out


class QuotaReaderTest(unittest.TestCase):
    def make(self, outputs, ttl=120.0):
        self.now = NOW
        self.run = FakeRun(outputs)
        return QuotaReader(self.run, ttl_seconds=ttl, clock=lambda: self.now)

    def test_one_read_serves_every_caller_inside_the_ttl(self):
        reader = self.make({"usage": USAGE, "models": MODELS})
        first, second = reader.read("agy"), reader.read("agy")
        self.assertIs(first, second)
        self.assertEqual(len([c for c in self.run.calls if "/usage" in c]), 1)
        self.now += timedelta(seconds=121)
        reader.read("agy")
        self.assertEqual(len([c for c in self.run.calls if "/usage" in c]), 2)

    def test_each_account_command_is_read_and_cached_on_its_own(self):
        reader = self.make({"usage": USAGE, "models": MODELS})
        reader.read("agy")
        reader.read("agy2")
        self.assertEqual([c[0] for c in self.run.calls if "/usage" in c], ["agy", "agy2"])

    def test_a_failed_read_is_unknown_and_not_retried_at_once(self):
        reader = self.make({"usage": OSError("no agy"), "models": MODELS})
        self.assertIsNone(reader.read("agy"))
        self.assertIsNone(reader.read("agy"))
        self.assertEqual(len([c for c in self.run.calls if "/usage" in c]), 1)

    def test_unparsable_output_is_unknown(self):
        self.assertIsNone(self.make({"usage": "garbage", "models": MODELS}).read("agy"))

    def test_the_command_is_a_plain_argv_never_a_shell_string(self):
        reader = self.make({"usage": USAGE, "models": MODELS})
        reader.read("agy")
        usage = next(c for c in self.run.calls if "/usage" in c)
        self.assertEqual(usage[:3], ["agy", "-p", "/usage"])
        for bad in ("agy; rm -rf /", "agy $(x)", ""):
            self.assertIsNone(reader.read(bad))


class SlowRun:
    """A reader command that takes as long as the test lets it."""

    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls = 0

    def __call__(self, argv, timeout_s):
        if "/usage" in argv:
            self.calls += 1
            self.started.set()
            assert self.release.wait(10)
            return 0, USAGE
        return 0, MODELS


class PeekTest(unittest.TestCase):
    """The target list must never wait for `agy`: it shows what is remembered and refreshes in the background."""

    def make(self):
        self.run = SlowRun()
        self.now = NOW
        return QuotaReader(self.run, ttl_seconds=120.0, clock=lambda: self.now)

    def settle(self, reader, command="agy"):
        self.run.started.wait(5)
        self.run.release.set()
        for _ in range(200):
            if reader.peek(command) is not None:
                return
            threading.Event().wait(0.01)

    def test_a_peek_returns_at_once_with_nothing_and_starts_one_refresh(self):
        reader = self.make()
        self.assertIsNone(reader.peek("agy"))
        self.assertIsNone(reader.peek("agy"))
        self.run.started.wait(5)
        self.assertEqual(self.run.calls, 1)  # a second peek does not start a second refresh
        self.settle(reader)

    def test_once_the_refresh_is_done_the_peek_has_the_reading(self):
        reader = self.make()
        reader.peek("agy")
        self.settle(reader)
        self.assertEqual([g.name for g in reader.peek("agy").groups], ["Gemini Models", "Claude and GPT models"])

    def test_a_stale_reading_is_still_shown_while_the_new_one_loads(self):
        reader = self.make()
        self.run.release.set()
        first = reader.read("agy")
        self.run.release.clear()
        self.run.started.clear()
        self.now += timedelta(seconds=300)
        self.assertIs(reader.peek("agy"), first)
        self.run.release.set()

    def test_unsafe_commands_are_never_run(self):
        self.assertIsNone(self.make().peek("agy; rm -rf /"))
        self.assertEqual(self.run.calls, 0)


class TtlDefaultTest(unittest.TestCase):
    """Each fresh read of an account can make macOS ask about a keychain, so readings are remembered for a long time."""

    def test_a_reading_is_remembered_for_ten_minutes_by_default_and_a_failed_one_for_two(self):
        reader = QuotaReader(FakeRun({"usage": USAGE, "models": MODELS}), clock=lambda: NOW)
        self.assertEqual(reader._ttl, 600.0)
        self.assertEqual(reader._failure_ttl, 120.0)

    def test_the_time_can_be_set_from_the_environment_and_a_bad_value_is_ignored(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"AGENT_HANDOFF_QUOTA_TTL_SECONDS": "1800"}):
            self.assertEqual(QuotaReader(FakeRun({}))._ttl, 1800.0)
        for bad in ("soon", "-5", "0"):
            with patch.dict(os.environ, {"AGENT_HANDOFF_QUOTA_TTL_SECONDS": bad}):
                self.assertEqual(QuotaReader(FakeRun({}))._ttl, 600.0, bad)

    def test_an_explicit_argument_still_wins(self):
        self.assertEqual(QuotaReader(FakeRun({}), ttl_seconds=5.0)._ttl, 5.0)


class ResolveQuotaCommandTest(unittest.TestCase):
    def _make_exec(self, path: Path, body: str = "#!/bin/sh\necho ok\n", mode: int = 0o755) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_finds_executable_in_local_bin_even_with_minimal_path(self):
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            agy2 = self._make_exec(home / ".local" / "bin" / "agy2")
            with patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin"}):
                self.assertEqual(resolve_quota_command("agy2"), str(agy2))

    def test_prefers_path_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            path_bin = root / "pathbin"
            self._make_exec(home / ".local" / "bin" / "agy")
            in_path = self._make_exec(path_bin / "agy")
            with patch.dict(os.environ, {"HOME": str(home), "PATH": f"{path_bin}:/usr/bin"}):
                self.assertEqual(resolve_quota_command("agy"), str(in_path))

    def test_rejects_non_executable_missing_and_invalid_commands(self):
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            non_exec = self._make_exec(home / ".local" / "bin" / "agy", mode=0o644)
            (home / ".local" / "bin" / "agy-dir").mkdir(parents=True, exist_ok=True)
            with patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin"}):
                self.assertIsNone(resolve_quota_command("agy"))
                self.assertIsNone(resolve_quota_command("agy-dir"))
                self.assertIsNone(resolve_quota_command("no-such-bin"))
                self.assertIsNone(resolve_quota_command(str(non_exec)))
                for bad in ("", "agy; rm -rf /", "agy $(x)", "a b"):
                    self.assertIsNone(resolve_quota_command(bad))

    def test_accepts_explicit_executable_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._make_exec(Path(tmp) / "custom-agy")
            self.assertEqual(resolve_quota_command(str(exe)), str(exe))


class SubprocessRunTest(unittest.TestCase):
    def test_resolves_fallback_binary_and_prepends_parent_dir_to_child_path(self):
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True, exist_ok=True)
            sibling = local_bin / "sibling-cli"
            sibling.write_text("#!/bin/sh\necho \"$PATH\"\n", encoding="utf-8")
            sibling.chmod(0o755)
            wrapper = local_bin / "agy2"
            wrapper.write_text("#!/bin/sh\nsibling-cli\n", encoding="utf-8")
            wrapper.chmod(0o755)

            with patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin"}):
                code, out = subprocess_run(["agy2"], 5.0)
            self.assertEqual(code, 0)
            self.assertEqual(out.strip().split(os.pathsep)[0], str(local_bin))

    def test_missing_command_raises_file_not_found(self):
        with tempfile.TemporaryDirectory() as home_dir:
            with patch.dict(os.environ, {"HOME": home_dir, "PATH": "/usr/bin:/bin"}):
                with self.assertRaises(FileNotFoundError):
                    subprocess_run(["definitely-not-installed-agy"], 5.0)


class QuotaDiagnosticsAndConcurrencyTest(unittest.TestCase):
    def test_records_last_error_and_clears_on_success(self):
        now = NOW
        logs: list[str] = []
        mode = {"state": "missing"}

        def fake_run(argv, timeout_s):
            if mode["state"] == "missing":
                raise FileNotFoundError(2, "No such file", argv[0])
            if mode["state"] == "exit":
                return 2, "secret token leaked in stdout"
            if mode["state"] == "bad_json":
                return 0, "not-json"
            if mode["state"] == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout_s)
            return 0, USAGE

        reader = QuotaReader(fake_run, ttl_seconds=60.0, failure_ttl_seconds=10.0, clock=lambda: now, log=logs.append)
        for state, expected in (
            ("missing", "command not found"),
            ("exit", "exit 2"),
            ("bad_json", "invalid output"),
            ("timeout", "timeout"),
        ):
            mode["state"] = state
            self.assertIsNone(reader.read("agy", fresh=True))
            self.assertEqual(reader.last_error("agy"), expected)
            self.assertIn(expected, logs[-1])
            self.assertNotIn("secret token", logs[-1])

        mode["state"] = "ok"
        snap = reader.read("agy", fresh=True)
        self.assertIsNotNone(snap)
        self.assertIsNone(reader.last_error("agy"))

    def test_concurrent_peek_and_read_do_not_race_or_hold_lock_across_run(self):
        in_run = threading.Barrier(2, timeout=5)
        calls = []

        def slow_run(argv, timeout_s):
            calls.append(argv)
            if "/usage" in argv and argv[0] == "agy2":
                in_run.wait()
            return 0, USAGE

        reader = QuotaReader(slow_run, ttl_seconds=120.0, clock=lambda: NOW)
        errors: list[Exception] = []

        def run_read():
            try:
                reader.read("agy2")
            except Exception as exc:  # pragma: no cover - surfaced by assertEqual below
                errors.append(exc)

        def run_peek():
            try:
                reader.peek("agy2")
                # Also read/write a second command while agy2 is blocked inside _run.
                self.assertIsNotNone(reader.read("agy"))
            except Exception as exc:  # pragma: no cover - surfaced by assertEqual below
                errors.append(exc)

        t1 = threading.Thread(target=run_read)
        t2 = threading.Thread(target=run_peek)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertIsNotNone(reader.peek("agy2"))
