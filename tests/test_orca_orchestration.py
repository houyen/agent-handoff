import json
import unittest
from pathlib import Path

from support import SRC  # noqa: F401

from agent_handoff.errors import TransportError
from agent_handoff.orca_cli import OrcaCli, RunResult
from agent_handoff.orca_orchestration import OrcaOrchestration, WorkerRequest
from agent_handoff.transport import AmbiguousSend, Tri

FIXTURES = Path(__file__).parent / "fixtures" / "orca"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeRunner:
    """Replays canned stdout by the first two command words and records every argv."""

    def __init__(self, replies: dict[str, str | Exception]):
        self.replies = replies
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout_s: float) -> RunResult:
        self.calls.append(argv)
        key = f"{argv[1]} {argv[2]}"
        reply = self.replies[key]
        if isinstance(reply, Exception):
            raise reply
        return RunResult(returncode=0, stdout=reply, stderr="")


def make(replies: dict[str, str | Exception]) -> tuple[OrcaOrchestration, FakeRunner]:
    runner = FakeRunner(replies)
    return OrcaOrchestration(OrcaCli(binary="/fake/orca", runner=runner)), runner


def request(**overrides) -> WorkerRequest:
    base = dict(
        run_id="run_fake0001",
        spec="read-only probe",
        agent="codex",
        model="gpt-6-luna",
        effort="low",
        request_key="attempt-7",
    )
    base.update(overrides)
    return WorkerRequest(**base)


class OrcaOrchestrationTest(unittest.TestCase):
    def test_create_run_returns_the_run_id(self):
        adapter, runner = make({"orchestration run-create": fixture_text("run_create.json")})
        self.assertEqual(adapter.create_run("objective"), "run_fake0001")
        self.assertEqual(runner.calls[0][-1], "--json")

    def test_start_worker_passes_model_effort_and_the_board_key_to_orca(self):
        adapter, runner = make({"orchestration worker-start": fixture_text("worker_start.json")})
        started = adapter.start_worker(request())
        argv = runner.calls[0]
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6-luna")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertIn("[board:attempt-7#", argv[argv.index("--task-title") + 1])
        self.assertNotIn("--keep-open", argv)
        self.assertEqual(started.dispatch_id, "ctx_fake0001")
        self.assertEqual(started.task_id, "task_fake0001")

    def test_a_started_worker_proves_acceptance_only_not_a_running_turn(self):
        adapter, _ = make({"orchestration worker-start": fixture_text("worker_start.json")})
        started = adapter.start_worker(request())
        self.assertEqual(started.accepted, Tri.YES)
        self.assertEqual(started.started, Tri.UNKNOWN)

    def test_keep_open_is_forwarded_when_requested(self):
        adapter, runner = make({"orchestration worker-start": fixture_text("worker_start.json")})
        adapter.start_worker(request(keep_open=True))
        self.assertIn("--keep-open", runner.calls[0])

    def test_a_missing_model_is_refused_before_anything_is_sent(self):
        adapter, runner = make({})
        with self.assertRaises(TransportError) as raised:
            adapter.start_worker(request(model=""))
        self.assertEqual(raised.exception.code, "model_required")
        self.assertEqual(runner.calls, [])

    def test_effort_is_optional_because_some_agents_carry_it_in_the_model_id(self):
        adapter, runner = make({"orchestration worker-start": fixture_text("worker_start.json")})
        adapter.start_worker(request(effort=None))
        self.assertNotIn("--effort", runner.calls[0])

    def test_a_reused_terminal_cannot_take_model_or_effort(self):
        adapter, runner = make({})
        with self.assertRaises(TransportError) as raised:
            adapter.start_worker(request(terminal="term_1"))
        self.assertEqual(raised.exception.code, "invalid_request")
        self.assertEqual(runner.calls, [])

    def test_a_timed_out_start_is_ambiguous_and_carries_the_board_key(self):
        timeout = TransportError("timed out", code="timeout")
        adapter, runner = make({"orchestration worker-start": timeout})
        with self.assertRaises(AmbiguousSend) as raised:
            adapter.start_worker(request())
        self.assertEqual(raised.exception.request_id, "attempt-7")
        self.assertEqual(len(runner.calls), 1)  # never retried by the adapter

    def test_a_definite_orca_error_is_not_reported_as_ambiguous(self):
        adapter, _ = make({"orchestration worker-start": fixture_text("error_run_required.json")})
        with self.assertRaises(TransportError) as raised:
            adapter.start_worker(request())
        self.assertNotIsInstance(raised.exception, AmbiguousSend)
        self.assertEqual(raised.exception.code, "run_required")

    def test_worker_done_is_parsed_into_a_completion_event_with_ids(self):
        adapter, runner = make({"orchestration check": fixture_text("check_worker_done.json")})
        events = adapter.poll_events("run_fake0001", timeout_ms=5000)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertTrue(event.is_completion)
        self.assertFalse(event.needs_attention)
        self.assertEqual((event.task_id, event.dispatch_id), ("task_fake0001", "ctx_fake0001"))
        self.assertIn("Evidence line", event.body)
        argv = runner.calls[0]
        self.assertEqual(argv[argv.index("--timeout-ms") + 1], "5000")
        self.assertIn("--wait", argv)

    def test_an_empty_wait_returns_no_events(self):
        adapter, _ = make({"orchestration check": fixture_text("check_timeout.json")})
        self.assertEqual(adapter.poll_events("run_fake0001"), [])

    def test_an_escalation_needs_attention_and_is_not_a_completion(self):
        adapter, _ = make({"orchestration check": fixture_text("check_escalation.json")})
        event = adapter.poll_events("run_fake0001")[0]
        self.assertTrue(event.needs_attention)
        self.assertFalse(event.is_completion)

    def test_worker_status_exposes_the_terminal_accounting_state(self):
        adapter, _ = make({"orchestration worker-show": fixture_text("worker_show_released.json")})
        status = adapter.worker_status("ctx_fake0001")
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(status.terminal_state, "released")
        self.assertEqual(status.liveness, "exited")

    def test_non_json_output_is_reported_not_guessed(self):
        adapter, _ = make({"orchestration worker-show": "not json at all"})
        with self.assertRaises(TransportError) as raised:
            adapter.worker_status("ctx_fake0001")
        self.assertEqual(raised.exception.code, "bad_output")

    def test_keep_open_and_release_call_the_matching_commands_for_one_dispatch(self):
        adapter, runner = make(
            {
                "orchestration worker-keep-open": json.dumps({"ok": True, "result": {}}),
                "orchestration worker-release": json.dumps({"ok": True, "result": {}}),
            }
        )
        adapter.keep_open("ctx_fake0001")
        adapter.release("ctx_fake0001")
        self.assertEqual(runner.calls[0][2], "worker-keep-open")
        self.assertEqual(runner.calls[1][2], "worker-release")
        for argv in runner.calls:
            self.assertEqual(argv[argv.index("--dispatch") + 1], "ctx_fake0001")

    def test_inbox_uses_read_only_inbox_full_and_parses_full_and_concise_payloads(self):
        reply = json.dumps({
            "ok": True,
            "result": {
                "messages": [
                    {
                        "id": "msg_full_1",
                        "type": "question",
                        "from_handle": "term_worker",
                        "to_handle": "run:run_fake0001",
                        "thread_id": "thr_1",
                        "sequence": 4,
                        "subject": "Need clarification",
                        "body": "Which port should the server bind?",
                        "payload": json.dumps({"taskId": "task_1", "dispatchId": "ctx_1"}),
                        "created_at": "2026-12-01T10:00:00Z",
                        "read": 0,
                    },
                    {
                        "id": "msg_concise_2",
                        "type": "escalation",
                        "from": "term_worker",
                        "to": "run:run_fake0001",
                        "subject": "Worker stopped without reporting",
                        "body": "Dispatch is still open.",
                        "handled": False,
                        "payload": {"taskId": "task_1", "dispatchId": "ctx_1"},
                    },
                ]
            },
        })
        adapter, runner = make({"orchestration inbox": reply})
        events = adapter.inbox("run_fake0001", limit=25)
        self.assertEqual(len(runner.calls), 1)
        argv = runner.calls[0]
        self.assertEqual(argv[1:3], ["orchestration", "inbox"])
        self.assertNotIn("check", argv)
        self.assertIn("--full", argv)
        self.assertEqual(argv[argv.index("--run") + 1], "run_fake0001")
        self.assertEqual(argv[argv.index("--limit") + 1], "25")
        self.assertEqual(len(events), 2)
        first, second = events
        self.assertEqual(first.message_id, "msg_full_1")
        self.assertEqual(first.sender, "term_worker")
        self.assertEqual(first.to, "run:run_fake0001")
        self.assertEqual(first.thread_id, "thr_1")
        self.assertEqual(first.sequence, 4)
        self.assertEqual(first.created_at, "2026-12-01T10:00:00Z")
        self.assertEqual((first.task_id, first.dispatch_id), ("task_1", "ctx_1"))
        self.assertFalse(first.handled)
        self.assertEqual(second.message_id, "msg_concise_2")
        self.assertEqual(second.to, "run:run_fake0001")
        self.assertEqual((second.task_id, second.dispatch_id), ("task_1", "ctx_1"))
        self.assertFalse(second.handled)

    def test_reply_and_send_message_call_the_matching_orchestration_commands(self):
        adapter, runner = make({
            "orchestration reply": json.dumps({"ok": True, "result": {"replied": True}}),
            "orchestration send": json.dumps({"ok": True, "result": {"sent": True}}),
        })
        adapter.reply("msg_q1", "Use port 8765", run_id="run_fake0001")
        reply_argv = runner.calls[0]
        self.assertEqual(reply_argv[1:3], ["orchestration", "reply"])
        self.assertEqual(reply_argv[reply_argv.index("--id") + 1], "msg_q1")
        self.assertEqual(reply_argv[reply_argv.index("--body") + 1], "Use port 8765")
        self.assertEqual(reply_argv[reply_argv.index("--run") + 1], "run_fake0001")

        adapter.send_message(
            "dispatch:ctx_fake0001", "Re: Worker stopped", "Please continue",
            run_id="run_fake0001", thread_id="thr_2",
        )
        send_argv = runner.calls[1]
        self.assertEqual(send_argv[1:3], ["orchestration", "send"])
        self.assertEqual(send_argv[send_argv.index("--to") + 1], "dispatch:ctx_fake0001")
        self.assertEqual(send_argv[send_argv.index("--subject") + 1], "Re: Worker stopped")
        self.assertEqual(send_argv[send_argv.index("--body") + 1], "Please continue")
        self.assertEqual(send_argv[send_argv.index("--run") + 1], "run_fake0001")
        self.assertEqual(send_argv[send_argv.index("--thread-id") + 1], "thr_2")


if __name__ == "__main__":
    unittest.main()


class OrcaHardeningTest(unittest.TestCase):
    """Cases found by the independent Codex review of the adapter (criterion C6 and three risks)."""

    def call_with(self, stdout: str):
        runner = FakeRunner({"orchestration worker-show": stdout})
        return OrcaCli(binary="/fake/orca", runner=runner).call("orchestration", "worker-show")

    def test_an_json_array_instead_of_an_envelope_is_a_bad_output_error(self):
        with self.assertRaises(TransportError) as raised:
            self.call_with("[1, 2]")
        self.assertEqual(raised.exception.code, "bad_output")

    def test_an_error_field_that_is_not_an_object_still_raises_a_transport_error(self):
        with self.assertRaises(TransportError) as raised:
            self.call_with(json.dumps({"ok": False, "error": "boom"}))
        self.assertEqual(raised.exception.code, "orca_error")

    def failure(self, reply: dict, stderr: str = "") -> TransportError:
        def runner(argv, timeout_s):
            return RunResult(7, json.dumps(reply), stderr)

        with self.assertRaises(TransportError) as raised:
            OrcaCli(binary="/fake/orca", runner=runner).call("orchestration", "worker-start", "--spec", "private prompt")
        return raised.exception

    def test_a_failure_without_a_message_names_the_command_and_exit_code(self):
        error = self.failure({"ok": False, "error": {}})
        self.assertEqual(error.code, "orca_error")
        self.assertIn("orchestration worker-start", error.message)
        self.assertIn("exit 7", error.message)
        self.assertNotIn("private prompt", error.message)

    def test_a_failure_without_a_message_keeps_the_last_error_line_without_paths_or_tokens(self):
        opaque = "word" * 8
        error = self.failure({"ok": False}, f"starting\nruntime refused {opaque} at /opt/example/work/x.sock\n")
        self.assertIn("runtime refused", error.message)
        self.assertNotIn(opaque, error.message)
        self.assertNotIn("/opt/example", error.message)
        self.assertNotIn("starting", error.message)

    def test_a_plain_text_error_is_reported_and_a_host_message_is_unchanged(self):
        self.assertIn("boom", self.failure({"ok": False, "error": "boom"}).message)
        self.assertEqual(self.failure({"ok": False, "error": {"message": "no such run"}}).message, "no such run")

    def test_a_result_that_is_not_an_object_is_a_bad_output_error(self):
        with self.assertRaises(TransportError) as raised:
            self.call_with(json.dumps({"ok": True, "result": ["x"]}))
        self.assertEqual(raised.exception.code, "bad_output")

    def test_host_error_codes_are_passed_through_only_when_they_look_like_identifiers(self):
        for code, expected in (("run_required", "run_required"), ("Weird Code!", "orca_error"), (42, "orca_error")):
            with self.assertRaises(TransportError) as raised:
                self.call_with(json.dumps({"ok": False, "error": {"code": code, "message": "m"}}))
            self.assertEqual(raised.exception.code, expected)

    def test_the_default_runner_turns_a_missing_binary_into_a_transport_error(self):
        from agent_handoff.orca_cli import subprocess_runner

        with self.assertRaises(TransportError) as raised:
            subprocess_runner(["/definitely/not/a/real/orca-binary"], 5.0)
        self.assertEqual(raised.exception.code, "spawn_failed")

    def test_a_mail_item_without_id_or_type_is_surfaced_as_malformed_not_as_a_real_event(self):
        reply = json.dumps({"ok": True, "result": {"messages": [{"body": "x"}, "not an object"]}})
        adapter, _ = make({"orchestration check": reply})
        events = adapter.poll_events("run_fake0001")
        self.assertEqual(len(events), 2)
        self.assertTrue(all(event.is_malformed for event in events))
        self.assertFalse(any(event.is_completion for event in events))

    def test_blank_request_fields_are_refused_before_anything_is_sent(self):
        adapter, runner = make({})
        for bad in (dict(run_id=" "), dict(spec=""), dict(agent=" "), dict(request_key="")):
            with self.assertRaises(TransportError) as raised:
                adapter.start_worker(request(**bad))
            self.assertEqual(raised.exception.code, "invalid_request")
        self.assertEqual(runner.calls, [])
