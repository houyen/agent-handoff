import json
import os
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

from orchestration_fake import FakeOrchestration
from support import TempDirTestCase

from agent_handoff.agents import AgentProfile, AgentRegistry
from agent_handoff.json_map import JsonMap
from agent_handoff.orca_cli import OrcaCli
from agent_handoff.orca_orchestration import OrcaOrchestration
from agent_handoff.process_lock import DispatcherBusy, DispatcherLock
from agent_handoff.service import AgentHandoffService

SRC = Path(__file__).resolve().parents[1] / "src"
ENV = dict(os.environ, PYTHONPATH=str(SRC))


def run_python(code: str, *args: str, wait: bool = True):
    process = subprocess.Popen([sys.executable, "-c", textwrap.dedent(code), *args], env=ENV,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if not wait:
        return process
    out, err = process.communicate(timeout=120)
    assert process.returncode == 0, err
    return out


class ConcurrentFileWritesTest(TempDirTestCase):
    """The registry and the lane and run maps have more than one writing process: the service and the CLI."""

    def test_many_processes_pausing_models_lose_no_update(self):
        registry = AgentRegistry(self.tmp / "agents.json")
        registry.add(AgentProfile(name="agy", orca_agent="antigravity", model="m0"))
        code = """
            import sys
            from agent_handoff.agents import AgentRegistry
            registry = AgentRegistry(sys.argv[1])
            for i in range(12):
                registry.block("agy", "quota", model=f"m{sys.argv[2]}-{i}")
        """
        workers = [run_python(code, str(self.tmp / "agents.json"), str(n), wait=False) for n in range(6)]
        for worker in workers:
            _, err = worker.communicate(timeout=120)
            self.assertEqual(worker.returncode, 0, err)
        self.assertEqual(len(registry.get("agy").blocks), 72)

    def test_many_processes_remembering_terminals_lose_no_update(self):
        code = """
            import sys
            from agent_handoff.json_map import JsonMap
            lanes = JsonMap(sys.argv[1])
            for i in range(12):
                lanes.put(f"k{sys.argv[2]}-{i}", "term")
        """
        path = self.tmp / "lanes.json"
        workers = [run_python(code, str(path), str(n), wait=False) for n in range(6)]
        for worker in workers:
            _, err = worker.communicate(timeout=120)
            self.assertEqual(worker.returncode, 0, err)
        self.assertEqual(len(json.loads(path.read_text())), 72)

    def test_a_damaged_file_reads_as_empty_and_the_map_can_be_limited(self):
        path = self.tmp / "m.json"
        path.write_text("{oops", encoding="utf-8")
        mapping = JsonMap(path, limit=3)
        self.assertIsNone(mapping.get("a"))
        for i in range(5):
            mapping.put(f"k{i}", "v")
        self.assertEqual(sorted(json.loads(path.read_text())), ["k2", "k3", "k4"])  # the oldest are dropped


class DispatcherLockTest(TempDirTestCase):
    HOLDER = """
        import sys, time
        from agent_handoff.process_lock import DispatcherLock
        lock = DispatcherLock(sys.argv[1])
        lock.acquire()
        print("held", flush=True)
        time.sleep(float(sys.argv[2]))
    """

    def hold(self, seconds):
        process = run_python(self.HOLDER, str(self.tmp), str(seconds), wait=False)
        self.assertEqual(process.stdout.readline().strip(), "held")
        return process

    def test_a_second_process_is_refused_and_told_who_holds_it(self):
        holder = self.hold(30)
        self.addCleanup(holder.kill)
        with self.assertRaises(DispatcherBusy) as raised:
            DispatcherLock(self.tmp).acquire()
        self.assertIn(str(holder.pid), str(raised.exception))
        self.assertEqual(raised.exception.code, "dispatcher_busy")

    def test_the_lock_is_free_again_when_its_holder_exits_even_if_killed(self):
        holder = self.hold(30)
        holder.kill()
        holder.wait()
        lock = DispatcherLock(self.tmp)
        lock.acquire()  # a stale file with a dead pid does not block
        lock.release()

    def test_the_holder_itself_can_release_and_take_it_again(self):
        lock = DispatcherLock(self.tmp)
        lock.acquire()
        lock.release()
        lock.acquire()
        lock.release()


class ServiceHoldsTheLockTest(TempDirTestCase):
    def service(self, **kwargs):
        service = AgentHandoffService(self.home, dispatcher_factory=lambda board: None, **kwargs)
        service.start()
        self.addCleanup(service.stop)
        return service

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "agent_handoff", "--home", str(self.home), *args],
                              capture_output=True, text=True, env=ENV)

    def test_a_dispatching_service_is_the_only_process_that_runs_dispatch_passes(self):
        self.service(auto_dispatch=True)
        done = self.cli("dispatch", "collect", "--adapter", "orca-orchestration")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stderr)["error"]["code"], "dispatcher_busy")

    def test_a_service_that_only_records_leaves_dispatching_to_the_cli(self):
        self.service()  # auto_dispatch off, no collect loop
        lock = DispatcherLock(self.home)
        lock.acquire()
        lock.release()

    def test_a_second_dispatching_service_on_the_same_data_refuses_to_start(self):
        self.service(auto_dispatch=True)
        second = AgentHandoffService(self.home, dispatcher_factory=lambda board: None, auto_dispatch=True)
        with self.assertRaises(DispatcherBusy):
            second.start()
        second._server.server_close()

    def test_stopping_the_service_frees_the_lock(self):
        service = self.service(auto_dispatch=True)
        service.stop()
        lock = DispatcherLock(self.home)
        lock.acquire()
        lock.release()


class RunIndexTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeOrchestration()
        self.index = JsonMap(self.tmp / "runs.json", limit=5000)
        self.orchestration = OrcaOrchestration(OrcaCli(binary="/fake/orca", runner=self.fake), run_index=self.index)

    def start(self, key="ns.req-AT-1", spec="do it"):
        from agent_handoff.orca_orchestration import WorkerRequest, run_objective
        run_id = self.orchestration.create_run(run_objective(key))
        self.orchestration.start_worker(WorkerRequest(
            run_id=run_id, spec=spec, agent="codex", request_key=key, model="m", effort=None, terminal=None,
            worktree="current", task_title="t", keep_open=True))
        return run_id

    def run_lists(self):
        return [c for c in self.fake.calls if c[1:3] == ["orchestration", "run-list"]]

    def test_a_worker_is_found_through_the_index_without_listing_any_runs(self):
        run_id = self.start()
        found = self.orchestration.find_worker("ns.req-AT-1", "do it")
        self.assertEqual(found.run_id, run_id)
        self.assertEqual(self.run_lists(), [])

    def test_a_run_far_beyond_the_scan_window_is_still_found(self):
        self.start()
        self.fake.runs.extend({"id": f"run_old{i}", "objective": f"[board:other.{i}]"} for i in range(900))
        self.fake.runs.reverse()  # the board's run is now the oldest of 900+
        self.assertIsNotNone(self.orchestration.find_worker("ns.req-AT-1", "do it"))

    def test_without_an_index_entry_the_runs_are_scanned_and_the_answer_is_remembered(self):
        self.start()
        self.index.forget("[board:ns.req-AT-1]")
        self.assertIsNotNone(self.orchestration.find_worker("ns.req-AT-1", "do it"))
        self.assertEqual(len(self.run_lists()), 1)
        self.assertIsNotNone(self.index.get("[board:ns.req-AT-1]"))
        self.orchestration.find_worker("ns.req-AT-1", "do it")
        self.assertEqual(len(self.run_lists()), 1)

    def test_an_entry_for_a_run_the_host_no_longer_has_is_dropped_and_the_scan_decides(self):
        self.start()
        self.index.put("[board:ns.req-AT-1]", "run_gone")
        found = self.orchestration.find_worker("ns.req-AT-1", "do it")
        self.assertIsNotNone(found)
        self.assertNotEqual(self.index.get("[board:ns.req-AT-1]"), "run_gone")

    def test_a_request_that_was_never_sent_is_not_found(self):
        self.assertIsNone(self.orchestration.find_worker("ns.req-AT-9", "do it"))


if __name__ == "__main__":
    unittest.main()
