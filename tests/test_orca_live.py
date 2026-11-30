"""Opt-in live check against a real Orca and a real (light, read-only) Codex worker.

Run with AGENT_HANDOFF_LIVE_ORCA=1. It starts one worker, waits for worker_done, then waits for the
host to release the finished worker's terminal (about 2 minutes), so the whole test takes ~3 minutes.
"""

import os
import time
import unittest

from support import SRC  # noqa: F401

from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_orchestration import OrcaOrchestration, WorkerRequest

LIVE = os.environ.get("AGENT_HANDOFF_LIVE_ORCA") == "1"


@unittest.skipUnless(LIVE, "set AGENT_HANDOFF_LIVE_ORCA=1 to run against a real Orca")
class OrcaLiveTest(unittest.TestCase):
    def test_worker_reports_done_and_the_host_releases_its_terminal(self):
        adapter = OrcaOrchestration(OrcaCli())
        run_id = adapter.create_run("agent_handoff live adapter check (read-only)")
        started = adapter.start_worker(
            WorkerRequest(
                run_id=run_id,
                spec="Read-only probe. Run `echo adapter-live-check` and report its output as your evidence. "
                "Do not modify, create or delete any file. Finish by reporting worker_done.",
                agent="codex",
                model=os.environ.get("AGENT_HANDOFF_LIVE_MODEL", "gpt-6-luna"),
                effort="low",
                request_key="live-check-1",
                task_title="live adapter check",
            )
        )

        done = None
        deadline = time.monotonic() + 180
        while done is None and time.monotonic() < deadline:
            for event in adapter.poll_events(run_id, timeout_ms=30000):
                if event.is_completion and event.dispatch_id == started.dispatch_id:
                    done = event
        self.assertIsNotNone(done, "no worker_done within 180 seconds")
        self.assertEqual(done.task_id, started.task_id)
        self.assertIn("adapter-live-check", done.body)

        released = False
        deadline = time.monotonic() + 240
        while not released and time.monotonic() < deadline:
            released = adapter.worker_status(started.dispatch_id).terminal_state == "released"
            if not released:
                time.sleep(10)
        self.assertTrue(released, "the host did not release the finished worker within 240 seconds")


if __name__ == "__main__":
    unittest.main()
