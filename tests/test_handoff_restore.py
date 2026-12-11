import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

from support import SRC, TempDirTestCase, git, make_git_repo

from agent_handoff import backup
from agent_handoff.blobs import blob_path
from agent_handoff.board import Board
from agent_handoff.dispatch import Dispatcher
from agent_handoff.errors import InvalidInput, VerifierNotIndependent
from agent_handoff.prompts import ContextPrompt
from agent_handoff.transport import TargetKind
from agent_handoff.transport_fake import FakeTransport

REPO_ROLES = Path(__file__).resolve().parents[1] / "roles"
CSV = "item,count\nrice,10\nbeans,\n"


def fake_with(*refs) -> FakeTransport:
    fake = FakeTransport()
    for ref in refs:
        fake.add_target(ref, TargetKind.CODEX_AGENT)
    return fake


class HandoffCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.roles = self.tmp / "roles"
        self.roles.mkdir()
        for role in ("implementer", "verifier"):
            (self.roles / f"{role}.md").write_text(f"# role: {role}\nversion one of the {role} brief\n", encoding="utf-8")
        self.board = Board(self.home, roles_dir=self.roles)
        self.addCleanup(self.board.close)

    def card(self, repo, title="BOOK-17", roles=("implementer",)):
        task = self.board.create_task(repo, title)["task_id"]
        steps = [self.board.add_step(task, f"step {n}", role)["step_id"] for n, role in enumerate(roles, 1)]
        return task, steps

    def csv(self, name="table.csv", text=CSV) -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def write_doc(self, repo: Path, text: str, relpath="docs/CONVENTIONS.md") -> Path:
        doc = repo / relpath
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text(text, encoding="utf-8")
        return doc


class RoleBriefTest(HandoffCase):
    def target(self, ref="agent-1"):
        return {"adapter": "fake", "session_ref": ref}

    def attempt_of(self, intent):
        return self.board.get_intent(intent["intent_key"])["attempts"][0]

    def test_the_brief_is_pinned_by_hash_and_later_edits_do_not_change_what_an_attempt_was_given(self):
        repo = make_git_repo(self.tmp, "book")
        task, (step,) = self.card(repo)
        intent = self.board.submit_intent(task, step, self.target())
        pinned = self.attempt_of(intent)["role_brief_sha256"]
        self.assertTrue(pinned)
        (self.roles / "implementer.md").write_text("# role: implementer\nversion TWO\n", encoding="utf-8")
        self.assertIn("version one", self.board.get_role_brief(pinned))
        self.assertEqual(self.attempt_of(intent)["role_brief_sha256"], pinned)
    def test_a_changed_brief_makes_a_new_intent_and_an_unchanged_one_is_the_same_intent(self):
        repo = make_git_repo(self.tmp, "book")
        task, (step,) = self.card(repo)
        first = self.board.submit_intent(task, step, self.target())
        again = self.board.submit_intent(task, step, self.target())
        self.assertEqual(first["intent_key"], again["intent_key"])
        (self.roles / "implementer.md").write_text("# role: implementer\nversion TWO\n", encoding="utf-8")
        edited = self.board.submit_intent(task, step, self.target())
        self.assertNotEqual(first["intent_key"], edited["intent_key"])

    def test_a_role_without_a_brief_file_runs_without_one(self):
        repo = make_git_repo(self.tmp, "book")
        task, (step,) = self.card(repo, roles=("researcher",))
        intent = self.board.submit_intent(task, step, self.target())
        self.assertIsNone(self.attempt_of(intent)["role_brief_sha256"])

    def test_the_prompt_shows_the_pinned_brief_not_the_current_file(self):
        repo = make_git_repo(self.tmp, "book")
        task, (step,) = self.card(repo)
        fake = fake_with("agent-1")
        dispatcher = Dispatcher(self.board, {"fake": fake}, prompt_builder=ContextPrompt(self.board))
        self.board.submit_intent(task, step, self.target())
        (self.roles / "implementer.md").write_text("# role: implementer\nversion TWO\n", encoding="utf-8")
        dispatcher.run_once()
        prompt = fake.delivered["agent-1"][0]
        self.assertIn("Role brief (pinned for this step)", prompt)
        self.assertIn("version one of the implementer brief", prompt)
        self.assertNotIn("version TWO", prompt)

    def test_the_shipped_briefs_exist_for_every_role_and_stay_short(self):
        for role in ("planner", "researcher", "implementer", "verifier", "recorder"):
            lines = (REPO_ROLES / f"{role}.md").read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 35, role)
            self.assertTrue(re.match(r"^#\s.*:\s*" + role + r"\s*$", lines[0]), role)

    def test_a_verifier_may_not_run_in_a_session_that_worked_on_the_same_card(self):
        repo = make_git_repo(self.tmp, "book")
        task, (work, check) = self.card(repo, roles=("implementer", "verifier"))
        self.board.submit_intent(task, work, self.target("agent-1"))
        with self.assertRaises(VerifierNotIndependent):
            self.board.submit_intent(task, check, self.target("agent-1"))
        ok = self.board.submit_intent(task, check, self.target("agent-2"))
        self.assertEqual(ok["status"], "ready")


class RepoKnowledgeTest(HandoffCase):
    def setUp(self):
        super().setUp()
        self.repo_a = make_git_repo(self.tmp / "one", "book")
        self.repo_b = make_git_repo(self.tmp / "two", "book")  # same folder name, opposite convention
        self.write_doc(self.repo_a, "Blank cells stay blank.\n")
        self.write_doc(self.repo_b, "Blank cells are written as 0.\n")
        self.board.add_repo_note(self.repo_a, "convention", "blank-cells", "blank cells stay blank", doc_relpath="docs/CONVENTIONS.md")
        self.board.add_repo_note(self.repo_b, "convention", "blank-cells", "blank cells become 0", doc_relpath="docs/CONVENTIONS.md")

    def prompt_for(self, repo):
        task, (step,) = self.card(repo)
        fake = fake_with("agent-1")
        Dispatcher(self.board, {"fake": fake}, prompt_builder=ContextPrompt(self.board)).run_once() if False else None
        self.board.submit_intent(task, step, {"adapter": "fake", "session_ref": "agent-1"})
        dispatcher = Dispatcher(self.board, {"fake": fake}, prompt_builder=ContextPrompt(self.board))
        dispatcher.run_once()
        return fake.delivered["agent-1"][0], task

    def test_each_repo_hands_over_its_own_convention_even_when_the_folder_names_match(self):
        prompt_b, _ = self.prompt_for(self.repo_b)
        self.assertIn("blank cells become 0", prompt_b)
        self.assertNotIn("blank cells stay blank", prompt_b)
        prompt_a, _ = self.prompt_for(self.repo_a)
        self.assertIn("blank cells stay blank", prompt_a)
        self.assertNotIn("become 0", prompt_a)

    def test_the_prompt_names_the_repo_checkout_so_a_session_started_elsewhere_can_open_the_document(self):
        prompt, _ = self.prompt_for(self.repo_a)
        self.assertIn(f"Repo checkout on this machine: {self.repo_a.resolve()}", prompt)
        self.assertNotIn(str(self.repo_b.resolve()), prompt)

    def test_the_prompt_points_at_the_document_with_its_verified_hash_and_status(self):
        prompt, _ = self.prompt_for(self.repo_a)
        self.assertIn("-> read docs/CONVENTIONS.md (sha256 ", prompt)
        self.assertIn("status ok", prompt)

    def test_an_edited_document_is_reported_stale_and_a_deleted_one_missing(self):
        task, _ = self.card(self.repo_a)
        self.assertEqual(self.board.repo_knowledge(task)[0]["status"], "ok")
        self.write_doc(self.repo_a, "Blank cells are now filled with N/A.\n")
        note = self.board.repo_knowledge(task)[0]
        self.assertEqual(note["status"], "stale")
        (self.repo_a / "docs" / "CONVENTIONS.md").unlink()
        self.assertEqual(self.board.repo_knowledge(task)[0]["status"], "missing")

    def test_a_stale_convention_carries_a_warning_in_the_prompt(self):
        self.write_doc(self.repo_a, "Changed after it was verified.\n")
        prompt, _ = self.prompt_for(self.repo_a)
        self.assertIn("WARNING: the document is stale", prompt)

    def test_a_newer_note_replaces_the_active_one_and_keeps_history(self):
        self.board.add_repo_note(self.repo_a, "convention", "blank-cells", "blank cells are N/A", doc_relpath="docs/CONVENTIONS.md")
        task, _ = self.card(self.repo_a)
        self.assertEqual([n["summary"] for n in self.board.repo_knowledge(task)], ["blank cells are N/A"])
        total = self.board.store.conn.execute("SELECT COUNT(*) FROM repo_notes WHERE note_key = 'blank-cells'").fetchone()[0]
        self.assertEqual(total, 3)

    def test_card_decisions_stay_on_the_card_and_never_become_repo_knowledge(self):
        task, (step,) = self.card(self.repo_a)
        self.board.record_decision(task, "for this table only: keep both cells empty")
        other, _ = self.card(self.repo_a, title="BOOK-18")
        self.assertEqual({n["key"] for n in self.board.repo_knowledge(other)}, {"blank-cells"})
        self.assertNotIn("this table only", json.dumps(self.board.repo_knowledge(other)))

    def test_evidence_must_come_from_a_card_of_the_same_repo(self):
        task_b, _ = self.card(self.repo_b)
        foreign = self.board.add_artifact(task_b, self.csv(), "data_file")
        with self.assertRaises(InvalidInput):
            self.board.add_repo_note(self.repo_a, "tool", "extractor", "keeps columns", evidence_artifact_id=foreign["artifact_id"])
        task_a, _ = self.card(self.repo_a)
        own = self.board.add_artifact(task_a, self.csv("a.csv"), "data_file")
        self.board.add_repo_note(self.repo_a, "tool", "extractor", "keeps columns", evidence_artifact_id=own["artifact_id"])

    def test_document_paths_must_stay_inside_the_repo(self):
        for bad in ("../secret.md", "/etc/hosts", "docs/missing.md"):
            with self.assertRaises(InvalidInput):
                self.board.add_repo_note(self.repo_a, "convention", "x", "y", doc_relpath=bad)


class DispatchSwitchTest(HandoffCase):
    def test_with_sending_off_nothing_is_sent_recovered_or_upgraded_until_it_is_switched_on(self):
        repo = make_git_repo(self.tmp, "book")
        task, (step,) = self.card(repo)
        fake = fake_with("agent-1")
        dispatcher = Dispatcher(self.board, {"fake": fake})
        self.board.submit_intent(task, step, {"adapter": "fake", "session_ref": "agent-1"})
        self.board.set_dispatch_enabled(False)
        self.assertFalse(self.board.dispatch_enabled())
        self.assertIsNone(dispatcher.run_once())
        self.assertEqual((dispatcher.recover(lease_seconds=0), dispatcher.observe_progress()), ([], []))
        self.assertEqual(fake.delivered, {})
        self.board.set_dispatch_enabled(True)
        self.assertEqual(dispatcher.run_once()["state"], "running")
        self.assertEqual(fake.delivery_count("agent-1"), 1)


class BackupRestoreTest(HandoffCase):
    def setUp(self):
        super().setUp()
        self.repo_a = make_git_repo(self.tmp / "one", "book")
        self.repo_b = make_git_repo(self.tmp / "two", "other")
        self.write_doc(self.repo_a, "Blank cells stay blank.\n")
        self.board.add_repo_note(self.repo_a, "convention", "blank-cells", "blank cells stay blank", doc_relpath="docs/CONVENTIONS.md")
        self.task_a, (self.step_a1, self.step_a2) = self.card(self.repo_a, "BOOK-17", roles=("implementer", "verifier"))
        self.task_b, (self.step_b,) = self.card(self.repo_b, "HR-42")
        self.source = self.board.add_artifact(self.task_a, self.csv(), "data_file", name="table.csv", created_by="claude")
        self.board.add_artifact(self.task_b, self.csv("b.csv", "x,y\n1,2\n"), "data_file", name="b.csv")
        self.fake = fake_with("agent-1", "agent-2")
        self.dispatcher = Dispatcher(self.board, {"fake": self.fake}, worker_id="old-machine")
        self.decided = self.board.decide_and_dispatch(
            self.task_a, self.step_a1, "keep the empty cell empty", {"adapter": "fake", "session_ref": "agent-1"},
            event_id="click-1", inputs=[{"artifact_id": self.source["artifact_id"], "version": 1}],
        )
        self.dispatcher.run_once()  # running on the old machine
        self.waiting = self.board.submit_intent(
            self.task_a, self.step_a2, {"adapter": "fake", "session_ref": "agent-2"},
            inputs=[{"artifact_name": "table.csv"}], producer_intent=self.decided["intent_key"],
        )
        self.queued = self.board.submit_intent(self.task_b, self.step_b, {"adapter": "fake", "session_ref": "agent-2"})
        self.fake.ambiguous_refs.add("agent-2")
        self.dispatcher.run_once()  # agent-2: lost receipt -> unknown_sent
        self.fake.ambiguous_refs.clear()
        step_b2 = self.board.add_step(self.task_b, "second step", "implementer")["step_id"]
        self.pending = self.board.submit_intent(self.task_b, step_b2, {"adapter": "fake", "session_ref": "agent-1"})  # stays queued
        stray = self.tmp / "stray.bin"
        stray.write_bytes(b"orphan content")
        from agent_handoff.blobs import store_blob
        self.orphan = store_blob(self.board.store, stray).sha256  # not referenced by any artifact
        self.board.set_dispatch_enabled(False)
        self.dest = self.tmp / "backup"
        self.new_home = self.tmp / "new-machine" / "home"

    def make_backup(self, git_bundles=True, **kwargs) -> dict:
        # Bundles by default: a fresh clone on the "new machine" has none of the unpushed commits.
        return backup.create_backup(self.board, self.dest, git_bundles=git_bundles, **kwargs)

    def new_checkouts(self):
        a = make_git_repo(self.tmp / "new", "book-fresh", commit=False)
        b = make_git_repo(self.tmp / "new", "other-fresh", commit=False)
        return {self.board.register_repo(self.repo_a)["repo_id"]: a, self.board.register_repo(self.repo_b)["repo_id"]: b}

    def restored(self, mappings=None) -> tuple[dict, Board]:
        result = backup.restore_backup(self.dest, self.new_home, mappings if mappings is not None else self.new_checkouts())
        board = Board(self.new_home, roles_dir=self.roles)
        self.addCleanup(board.close)
        return result, board

    # ---- creating a backup --------------------------------------------------------------

    def test_a_backup_is_refused_while_sending_is_on_mid_send_or_into_a_used_folder(self):
        self.board.set_dispatch_enabled(True)
        with self.assertRaises(backup.BackupError):
            self.make_backup()
        self.board.set_dispatch_enabled(False)
        self.board.store.conn.execute("UPDATE attempts SET state = 'claimed' WHERE state = 'running'")
        with self.assertRaises(backup.BackupError):
            self.make_backup()
        self.board.store.conn.execute("UPDATE attempts SET state = 'running' WHERE state = 'claimed'")
        self.dest.mkdir()
        (self.dest / "x").write_text("x", encoding="utf-8")
        with self.assertRaises(backup.BackupError):
            self.make_backup()

    def test_the_manifest_lists_only_referenced_blobs_and_carries_no_machine_paths(self):
        manifest = self.make_backup()
        hashes = {b["sha256"] for b in manifest["blobs"]}
        self.assertNotIn(self.orphan, hashes)
        self.assertEqual(len(hashes), 2)
        text = (self.dest / backup.MANIFEST).read_text(encoding="utf-8")
        self.assertNotIn(str(self.tmp), text)
        self.assertNotIn(str(Path.home()), text)
        self.assertEqual(manifest["schema_version"], self.board.store.conn.execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual({r["display_name"] for r in manifest["repos"]}, {"book", "other"})

    def test_a_good_backup_verifies_and_every_kind_of_damage_is_named(self):
        self.make_backup()
        self.assertTrue(backup.verify_backup(self.dest)["ok"])
        blob = next((self.dest / "blobs").glob("*/*"))
        original = blob.read_bytes()
        blob.write_bytes(b"tampered")
        self.assertIn("checksum_mismatch", [p["code"] for p in backup.verify_backup(self.dest)["problems"]])
        blob.unlink()
        self.assertIn("missing_blob", [p["code"] for p in backup.verify_backup(self.dest)["problems"]])
        blob.write_bytes(original)
        with open(self.dest / backup.DB_NAME, "ab") as handle:
            handle.write(b"x")
        self.assertIn("db_checksum_mismatch", [p["code"] for p in backup.verify_backup(self.dest)["problems"]])
        (self.dest / backup.MANIFEST).unlink()
        self.assertEqual(backup.verify_backup(self.dest)["problems"][0]["code"], "no_manifest")

    # ---- restoring ----------------------------------------------------------------------

    def test_restore_rebuilds_the_board_on_a_new_path_with_sending_off(self):
        self.make_backup()
        result, board = self.restored()
        self.assertTrue(result["ok"], result["problems"])
        self.assertFalse(result["dispatch_enabled"])
        self.assertFalse(board.dispatch_enabled())
        for task in (self.task_a, self.task_b):
            self.assertEqual(json.dumps(board.get_task(task), sort_keys=True), json.dumps(self.board.get_task(task), sort_keys=True))
        opened = board.open_artifact(self.source["artifact_id"])
        self.assertEqual(Path(opened["path"]).read_text(encoding="utf-8"), CSV)
        self.assertEqual(opened["sha256"], self.source["sha256"])
        self.assertTrue((self.new_home / "restore-report.json").is_file())

    def test_restore_never_overwrites_an_existing_board(self):
        self.make_backup()
        self.new_home.mkdir(parents=True)
        (self.new_home / "keep.txt").write_text("mine", encoding="utf-8")
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(self.dest, self.new_home, self.new_checkouts())
        self.assertEqual((self.new_home / "keep.txt").read_text(encoding="utf-8"), "mine")

    def test_repos_are_mapped_to_their_new_checkouts_and_old_paths_are_dropped(self):
        self.make_backup()
        mappings = self.new_checkouts()
        _, board = self.restored(mappings)
        stored = {r["path"] for r in board.store.conn.execute("SELECT path FROM checkouts")}
        self.assertEqual(stored, {str(p.resolve()) for p in mappings.values()})
        for repo_id, path in mappings.items():
            marker = (path / ".git" / "agent-handoff-id").read_text(encoding="utf-8").strip()
            self.assertEqual(marker, repo_id)

    def test_an_unmapped_repo_is_reported_and_its_knowledge_becomes_unverifiable(self):
        self.make_backup()
        only_b = {k: v for k, v in self.new_checkouts().items() if v.name.startswith("other")}
        result, board = self.restored(only_b)
        self.assertIn("repo_unmapped", [p["code"] for p in result["problems"]])
        self.assertEqual(board.repo_knowledge(self.task_a)[0]["status"], "unverifiable")

    def test_a_mapping_onto_a_different_repo_is_refused_as_an_identity_conflict(self):
        self.make_backup()
        repo_id = self.board.register_repo(self.repo_a)["repo_id"]
        impostor = make_git_repo(self.tmp / "new", "impostor", commit=False)
        (impostor / ".git" / "agent-handoff-id").write_text("some-other-repo-id\n", encoding="utf-8")
        mappings = self.new_checkouts()
        mappings[repo_id] = impostor
        result, _ = self.restored(mappings)
        self.assertIn("repo_identity_conflict", [p["code"] for p in result["problems"]])
        self.assertFalse(result["ok"])

    # ---- ambiguous attempts -------------------------------------------------------------

    def attempt_states(self, board: Board) -> dict:
        return {r["attempt_id"]: r["state"] for r in board.store.conn.execute("SELECT attempt_id, state FROM attempts")}

    def test_attempts_that_were_in_flight_become_unknown_and_nothing_is_replayed(self):
        before = self.attempt_states(self.board)
        self.assertEqual(sorted(before.values()), ["queued", "running", "unknown_sent"])
        self.make_backup()
        result, board = self.restored()
        after = self.attempt_states(board)
        running = next(a for a, s in before.items() if s == "running")
        self.assertEqual(after[running], "unknown_sent")
        self.assertEqual(result["converted_to_unknown_sent"], [running])
        self.assertEqual(board.get_attempt(running)["events"][-1]["evidence"]["via"], "restore")
        self.assertEqual(sorted(after.values()), ["queued", "unknown_sent", "unknown_sent"])
        # The new machine switches sending on: unknown sends are never resent and nothing reaches any session.
        board.set_dispatch_enabled(True)
        new_host = fake_with()  # none of the old sessions exist on the new machine
        Dispatcher(board, {"fake": new_host}, worker_id="new-machine").run_until_idle()
        self.assertEqual(new_host.delivered, {})
        states = self.attempt_states(board)
        self.assertEqual(sorted(states.values()), ["failed", "unknown_sent", "unknown_sent"])
        unknown = sorted(a for a, s in states.items() if s == "unknown_sent")
        self.assertEqual(sorted(a["attempt_id"] for a in result["needs_reconciliation"]), unknown)
    def test_a_missing_attachment_shows_on_the_card_and_blocks_the_dependent_step(self):
        self.make_backup()
        (self.dest / "blobs" / self.source["sha256"][:2] / self.source["sha256"]).unlink()
        self.assertIn("missing_blob", [p["code"] for p in backup.verify_backup(self.dest)["problems"]])
        result, board = self.restored()
        self.assertFalse(result["ok"])
        self.assertIn("missing_blob", [p["code"] for p in result["problems"]])
        from agent_handoff import views
        reasons = [r for c in views.board_overview(board)["columns"]["needs_user"] for r in c["reasons"]]
        self.assertTrue(any("table.csv" in r and "missing" in r for r in reasons), reasons)
        detail = views.card_detail(board, self.task_a)
        self.assertEqual(next(a for a in detail["artifacts"] if a["name"] == "table.csv")["health"], "missing")
        # The person confirms the old work finished; the next step needs the missing file, so it cannot run.
        old_work = next(a for a in self.attempt_states(board) if board.get_attempt(a)["step_id"] == self.step_a1)
        board.complete_attempt(old_work, "succeeded", {"via": "test"})
        board.set_dispatch_enabled(True)
        host = fake_with("agent-2")
        Dispatcher(board, {"fake": host}, worker_id="new").run_until_idle()
        last = board.get_intent(self.waiting["intent_key"])["attempts"][-1]
        self.assertEqual(last["state"], "failed")
        self.assertEqual(last["events"][-1]["evidence"]["code"], "input_missing")
        self.assertEqual(host.delivered, {})
    def test_an_attachment_with_the_wrong_checksum_is_flagged_and_blocks_the_step(self):
        self.make_backup()
        blob = self.dest / "blobs" / self.source["sha256"][:2] / self.source["sha256"]
        blob.write_bytes(b"x" * len(CSV))  # same size, different content
        result, board = self.restored()
        self.assertIn("checksum_mismatch", [p["code"] for p in result["problems"]])
        from agent_handoff import views
        detail = views.card_detail(board, self.task_a)
        self.assertEqual(next(a for a in detail["artifacts"] if a["name"] == "table.csv")["health"], "corrupt")
        from agent_handoff.errors import ChecksumMismatch
        with self.assertRaises(ChecksumMismatch):
            board.open_artifact(self.source["artifact_id"])

    # ---- git ----------------------------------------------------------------------------

    def test_unpushed_commits_are_a_warning_and_without_a_bundle_the_new_machine_lacks_them(self):
        manifest = self.make_backup(git_bundles=False)
        self.assertIn("unpushed_commits", [w["code"] for w in manifest["warnings"]])
        self.assertTrue(backup.verify_backup(self.dest)["ok"])
        result, _ = self.restored()
        self.assertIn("git_object_missing", [p["code"] for p in result["problems"]])  # a fresh clone lacks the commit
    def test_with_bundles_the_needed_commit_exists_on_the_new_machine(self):
        self.make_backup(git_bundles=True)
        manifest = json.loads((self.dest / backup.MANIFEST).read_text(encoding="utf-8"))
        self.assertTrue(all(r["bundle"] for r in manifest["repos"]))
        self.assertTrue(backup.verify_backup(self.dest)["ok"])
        mappings = self.new_checkouts()
        result, _ = self.restored(mappings)
        self.assertNotIn("git_object_missing", [p["code"] for p in result["problems"]], result["problems"])
        for entry in manifest["repos"]:
            path = mappings[entry["repo_id"]]
            self.assertEqual(git(path, "cat-file", "-t", entry["head"]), "commit")
    def test_a_new_session_after_the_move_gets_the_pinned_brief_the_repo_knowledge_and_the_inputs(self):
        self.make_backup()
        mappings = self.new_checkouts()
        repo_a_id = self.board.register_repo(self.repo_a)["repo_id"]
        self.write_doc(mappings[repo_a_id], "Blank cells stay blank.\n")  # the repo's own document lives in its checkout
        _, board = self.restored(mappings)
        board.set_dispatch_enabled(True)
        old_work = next(a for a in self.attempt_states(board) if board.get_attempt(a)["step_id"] == self.step_a1)
        board.complete_attempt(old_work, "succeeded", {"via": "test"})  # the person confirmed the old work finished
        host = fake_with("agent-2")
        Dispatcher(board, {"fake": host}, worker_id="new", prompt_builder=ContextPrompt(board)).run_until_idle()
        verifier_prompts = [p for p in host.delivered.get("agent-2", []) if "verifier" in p]
        self.assertEqual(len(verifier_prompts), 1)
        prompt = verifier_prompts[0]
        self.assertIn("version one of the verifier brief", prompt)  # pinned before the move
        self.assertIn("blank cells stay blank", prompt)
        self.assertIn("status ok", prompt)
        self.assertIn(f"{self.source['artifact_id']} version 1", prompt)
    # ---- fixes from the independent review ------------------------------------------------

    def test_pausing_is_atomic_with_claiming_so_no_sender_can_slip_in_after_the_pause(self):
        self.board.set_dispatch_enabled(True)
        self.assertIsNotNone(self.board.claim_next("w"))  # the queued attempt can be claimed while sending is on
        self.board.store.conn.execute("UPDATE attempts SET state = 'queued', claimed_by = NULL WHERE state = 'claimed'")
        self.board.set_dispatch_enabled(False)
        self.assertIsNone(self.board.claim_next("w"))  # refused inside the claim itself, not only by the dispatcher

    def test_the_database_copy_carries_no_machine_paths_bindings_or_tokens(self):
        self.board.issue_capability(self.task_a, "read")
        self.board.bind_session(self.task_a, "orca", "pane-1")
        self.make_backup()
        copy = sqlite3.connect(self.dest / backup.DB_NAME)
        try:
            for table in ("checkouts", "session_bindings", "capabilities"):
                self.assertEqual(copy.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        finally:
            copy.close()
        raw = (self.dest / backup.DB_NAME).read_bytes()
        self.assertNotIn(str(self.tmp).encode(), raw)
        self.assertNotIn(str(Path.home()).encode(), raw)

    def test_a_failed_restore_leaves_no_half_built_board_and_no_staging_folder(self):
        self.make_backup()
        mappings = self.new_checkouts()
        original = backup._verify_restored_blobs
        backup._verify_restored_blobs = lambda store: (_ for _ in ()).throw(RuntimeError("disk full"))
        try:
            with self.assertRaises(RuntimeError):
                backup.restore_backup(self.dest, self.new_home, mappings)
        finally:
            backup._verify_restored_blobs = original
        self.assertFalse(self.new_home.exists())
        self.assertEqual([p.name for p in self.new_home.parent.glob(".*restoring*")], [])

    def test_restoring_into_an_existing_empty_folder_gives_a_complete_switched_off_board(self):
        self.make_backup()
        self.new_home.mkdir(parents=True)
        result = backup.restore_backup(self.dest, self.new_home, self.new_checkouts())
        self.assertFalse(result["dispatch_enabled"])
        board = Board(self.new_home, roles_dir=self.roles)
        self.addCleanup(board.close)
        self.assertFalse(board.dispatch_enabled())
        self.assertNotIn("running", self.attempt_states(board).values())

    def test_only_blobs_listed_in_the_manifest_are_imported(self):
        self.make_backup()
        stray = self.dest / "blobs" / "zz" / ("z" * 64)
        stray.parent.mkdir(parents=True)
        stray.write_bytes(b"unwanted")
        _, board = self.restored()
        self.assertFalse((board.store.blob_dir / "zz" / ("z" * 64)).exists())

    def test_a_restore_that_leaves_a_repo_unmapped_is_not_reported_as_ok(self):
        self.make_backup()
        result, _ = self.restored({})
        self.assertFalse(result["ok"])
        self.assertIn("repo_unmapped", [p["code"] for p in result["problems"]])

    def test_a_bundle_path_that_escapes_the_backup_folder_is_rejected(self):
        self.make_backup()
        manifest_path = self.dest / backup.MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        outside = self.tmp / "outside.bundle"
        outside.write_bytes(b"x")
        manifest["repos"][0]["bundle"] = "../outside.bundle"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertIn("bundle_invalid", [p["code"] for p in backup.verify_backup(self.dest)["problems"]])

    def test_an_unreadable_database_is_reported_and_refused_not_raised_as_a_raw_error(self):
        self.make_backup()
        garbage = b"this is not a sqlite database" * 50
        (self.dest / backup.DB_NAME).write_bytes(garbage)
        manifest_path = self.dest / backup.MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["db_sha256"] = backup._sha256_file(self.dest / backup.DB_NAME)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertIn("sqlite_unreadable", [p["code"] for p in backup.verify_backup(self.dest)["problems"]])
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(self.dest, self.new_home, self.new_checkouts())


class BackupCliTest(HandoffCase):
    def run_cli(self, home, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_handoff", "--home", str(home), *args],
            capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SRC), AGENT_HANDOFF_ROLES_DIR=str(self.roles)),
        )

    def ok(self, home, *args):
        done = self.run_cli(home, *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["result"]

    def test_pause_backup_verify_restore_and_resume_through_the_command_line(self):
        repo = make_git_repo(self.tmp / "one", "book")
        self.write_doc(repo, "Blank cells stay blank.\n")
        task = self.ok(self.home, "task", "create", "--repo", str(repo), "--title", "t")["task_id"]
        self.ok(self.home, "note", "add", "--repo", str(repo), "--kind", "convention", "--key", "blank",
                "--summary", "blank cells stay blank", "--doc", "docs/CONVENTIONS.md")
        self.assertEqual(self.ok(self.home, "note", "list", "--task", task)["notes"][0]["status"], "ok")
        csv = self.csv()
        self.ok(self.home, "artifact", "add", "--task", task, "--file", str(csv), "--kind", "data_file")
        self.assertEqual(self.run_cli(self.home, "backup", "create", "--dest", str(self.tmp / "bk")).returncode, 2)  # not paused
        self.assertFalse(self.ok(self.home, "dispatch", "pause")["dispatch_enabled"])
        created = self.ok(self.home, "backup", "create", "--dest", str(self.tmp / "bk"), "--git-bundles")
        self.assertEqual((created["blobs"], created["problems"]), (1, []))
        self.assertTrue(self.ok(self.home, "backup", "verify", "--src", str(self.tmp / "bk"))["ok"])
        board = Board(self.home, roles_dir=self.roles)
        repo_id = board.register_repo(repo)["repo_id"]
        board.close()
        fresh = make_git_repo(self.tmp / "new", "book", commit=False)
        new_home = self.tmp / "new-home"
        restored = self.ok(new_home, "restore", "--src", str(self.tmp / "bk"), "--map", f"{repo_id}={fresh}")
        self.assertTrue(restored["ok"], restored["problems"])
        self.assertFalse(self.ok(new_home, "dispatch", "status")["dispatch_enabled"])
        self.assertTrue(self.ok(new_home, "dispatch", "resume")["dispatch_enabled"])
        self.assertEqual(self.ok(new_home, "task", "show", "--task", task)["artifacts"][0]["latest_version"], 1)


class VerdictTest(HandoffCase):
    """What the first live verifier run showed: finishing is not passing, and a verifier needs the baseline too."""

    def setUp(self):
        super().setUp()
        self.repo = make_git_repo(self.tmp, "book")
        self.task, (self.work, self.check) = self.card(self.repo, roles=("implementer", "verifier"))

    def verdict(self, text: str, name="verdict-AT-9.txt"):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return self.board.add_artifact(self.task, path, "verdict", name=name, created_by="verifier")

    def status(self):
        from agent_handoff import views
        return views.derive_status(self.board.store.conn, self.task, self.board)

    def test_a_verdict_with_a_non_pass_line_keeps_the_card_out_of_done(self):
        self.verdict("blank cells follow the convention: inconclusive - baseline missing\nno other cell changed: pass - 3 of 3 match\n")
        derived = self.status()
        self.assertEqual(derived["status"], "needs_user")
        self.assertIn("1 of 2 criteria need your judgement", " ".join(derived["reasons"]))

    def test_a_verdict_where_every_line_passes_adds_no_reason(self):
        self.verdict("criterion one: pass - ok\ncriterion two: pass - ok\n")
        self.assertEqual(self.status()["reasons"], [])

    def test_a_verdict_without_per_criterion_lines_needs_a_person(self):
        self.verdict("Everything looks fine overall.\n")
        self.assertIn("no per-criterion lines", " ".join(self.status()["reasons"]))

    def test_a_fail_counts_like_inconclusive_and_the_newest_verdict_wins(self):
        self.verdict("criterion: fail - wrong value\n")
        self.assertEqual(self.status()["status"], "needs_user")
        self.verdict("criterion: pass - fixed\n")  # same name, new version
        self.assertEqual(self.status()["reasons"], [])

    def test_a_finished_attempt_with_an_inconclusive_verdict_is_not_shown_as_done(self):
        fake = fake_with("agent-1", "agent-2")
        dispatcher = Dispatcher(self.board, {"fake": fake})
        first = self.board.submit_intent(self.task, self.work, {"adapter": "fake", "session_ref": "agent-1"})
        second = self.board.submit_intent(self.task, self.check, {"adapter": "fake", "session_ref": "agent-2"})
        dispatcher.run_until_idle()
        for key in (first["intent_key"], second["intent_key"]):
            self.board.complete_attempt(self.board.get_intent(key)["attempts"][0]["attempt_id"], "succeeded", {"via": "test"})
        self.assertEqual(self.status()["status"], "done")
        self.verdict("criterion: inconclusive - no baseline\n")
        self.assertEqual(self.status()["status"], "needs_user")

    def test_a_verifier_that_inherits_the_producers_inputs_sees_the_baseline_and_the_output(self):
        baseline = self.board.add_artifact(self.task, self.csv("table.csv"), "data_file", name="table.csv")
        first = self.board.submit_intent(
            self.task, self.work, {"adapter": "fake", "session_ref": "agent-1"},
            inputs=[{"artifact_id": baseline["artifact_id"], "version": 1}])
        follower = self.board.submit_intent(
            self.task, self.check, {"adapter": "fake", "session_ref": "agent-2"},
            inputs=[{"artifact_name": "out.csv"}], producer_intent=first["intent_key"], inherit_producer_inputs=True)
        fake = fake_with("agent-1", "agent-2")
        Dispatcher(self.board, {"fake": fake}).run_once()
        self.board.add_artifact(self.task, self.csv("out.csv", "item,count\nrice,10\nbeans,0\n"), "data_file", name="out.csv")
        self.board.complete_attempt(self.board.get_intent(first["intent_key"])["attempts"][0]["attempt_id"], "succeeded", {})
        resolved = self.board.get_intent(follower["intent_key"])["attempts"][0]["resolved_inputs"]
        self.assertEqual({r["artifact_id"] for r in resolved}, {baseline["artifact_id"], self.board.get_task(self.task)["artifacts"][1]["artifact_id"]})

    def test_inheriting_inputs_without_a_producer_is_refused(self):
        with self.assertRaises(InvalidInput):
            self.board.submit_intent(self.task, self.check, {"adapter": "fake", "session_ref": "agent-2"},
                                     inherit_producer_inputs=True)

    def test_dash_separated_verdict_lines_are_read_and_words_inside_the_evidence_never_count(self):
        self.verdict("first criterion — fail — the cell is 0\nsecond criterion - pass - the tests pass and nothing can fail here\n")
        derived = self.status()
        self.assertIn("1 of 2 criteria failed", " ".join(derived["reasons"]))
        self.verdict("first criterion: pass - ok\nsecond criterion: pass - it will not fail or be inconclusive\n")
        self.assertEqual(self.status()["reasons"], [])


class IsolationFixesTest(HandoffCase):
    """Cases from the independent review: cross-card producers, verifier independence both ways, symlinks."""

    def test_a_producer_from_another_card_is_refused_so_no_foreign_artifact_can_be_inherited(self):
        repo = make_git_repo(self.tmp, "book")
        task_a, (a1,) = self.card(repo, "card A")
        task_b, (b1,) = self.card(repo, "card B", roles=("verifier",))
        foreign = self.board.submit_intent(task_a, a1, {"adapter": "fake", "session_ref": "agent-1"})
        with self.assertRaises(InvalidInput):
            self.board.submit_intent(task_b, b1, {"adapter": "fake", "session_ref": "agent-2"},
                                     producer_intent=foreign["intent_key"], inherit_producer_inputs=True)

    def test_a_session_that_verified_a_card_cannot_then_do_its_work(self):
        repo = make_git_repo(self.tmp, "book")
        task, (check, work) = self.card(repo, roles=("verifier", "implementer"))
        self.board.submit_intent(task, check, {"adapter": "fake", "session_ref": "agent-1"})
        with self.assertRaises(VerifierNotIndependent):
            self.board.submit_intent(task, work, {"adapter": "fake", "session_ref": "agent-1"})
        self.board.submit_intent(task, work, {"adapter": "fake", "session_ref": "agent-2"})  # a different session is fine

    def test_one_verifier_session_may_verify_the_same_card_twice(self):
        repo = make_git_repo(self.tmp, "book")
        task, (first, second) = self.card(repo, roles=("verifier", "verifier"))
        self.board.submit_intent(task, first, {"adapter": "fake", "session_ref": "agent-1"})
        self.board.submit_intent(task, second, {"adapter": "fake", "session_ref": "agent-1"})

    def test_a_document_symlink_that_points_outside_the_repo_is_refused(self):
        repo = make_git_repo(self.tmp, "book")
        secret = self.tmp / "outside-secret.txt"
        secret.write_text("not part of the repo", encoding="utf-8")
        link = repo / "docs" / "LINK.md"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(secret)
        with self.assertRaises(InvalidInput):
            self.board.add_repo_note(repo, "convention", "x", "y", doc_relpath="docs/LINK.md")
        inside = repo / "docs" / "REAL.md"
        inside.write_text("real", encoding="utf-8")
        (repo / "docs" / "ALIAS.md").symlink_to(inside)  # a symlink that stays inside the repo is fine
        self.board.add_repo_note(repo, "convention", "y", "z", doc_relpath="docs/ALIAS.md")

    def test_a_note_whose_document_later_becomes_an_outside_symlink_reads_as_missing(self):
        repo = make_git_repo(self.tmp, "book")
        doc = repo / "docs" / "C.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("rule", encoding="utf-8")
        task, _ = self.card(repo)
        self.board.add_repo_note(repo, "convention", "c", "s", doc_relpath="docs/C.md")
        doc.unlink()
        doc.symlink_to(self.tmp / "elsewhere.txt")
        (self.tmp / "elsewhere.txt").write_text("other", encoding="utf-8")
        self.assertEqual(self.board.repo_knowledge(task)[0]["status"], "missing")
