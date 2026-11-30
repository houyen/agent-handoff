import os
import stat
import threading

from support import TempDirTestCase, add_worktree, git, make_git_repo

from agent_handoff.blobs import blob_path, store_blob
from agent_handoff.board import Board
from agent_handoff.errors import (
    ArtifactMissing,
    ChecksumMismatch,
    EventConflict,
    InvalidInput,
    NotFound,
)

CSV_V1 = "item,count\nrice,10\nbeans,\n"  # one empty cell, like the BOOK-17 case
CSV_V2 = "item,count\nrice,10\nbeans,7\n"


class TaskArtifactTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board(self.home)
        self.addCleanup(self.board.close)

    # ---- tasks and repos ---------------------------------------------------------------

    def test_tasks_in_two_repos_with_the_same_folder_name_stay_separate(self):
        one = make_git_repo(self.tmp / "one", "book")
        two = make_git_repo(self.tmp / "two", "book")
        task_one = self.board.create_task(one, "extract table 3.2")
        task_two = self.board.create_task(two, "extract table 4.1")
        self.assertNotEqual(task_one["repo_id"], task_two["repo_id"])
        self.assertNotEqual(task_one["task_id"], task_two["task_id"])

    def test_repeating_the_same_create_event_returns_the_same_task(self):
        repo = make_git_repo(self.tmp, "book")
        first = self.board.create_task(repo, "extract table 3.2", event_id="evt-1")
        second = self.board.create_task(repo, "extract table 3.2", event_id="evt-1")
        self.assertEqual(first, second)
        count = self.board.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        self.assertEqual(count, 1)

    def test_reusing_an_event_id_for_a_different_operation_is_rejected(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.board.create_task(repo, "t", event_id="evt-1")
        csv = self.tmp / "x.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        with self.assertRaises(EventConflict):
            self.board.add_artifact(task["task_id"], csv, "data_file", event_id="evt-1")

    def test_empty_title_is_rejected(self):
        repo = make_git_repo(self.tmp, "book")
        with self.assertRaises(InvalidInput):
            self.board.create_task(repo, "   ")

    def test_concurrent_task_creation_never_reuses_an_id(self):
        repo = make_git_repo(self.tmp, "book")
        self.board.register_repo(repo)
        ids: list[str] = []
        lock = threading.Lock()

        def worker(index: int):
            local = Board(self.home)  # one connection per thread
            try:
                for n in range(5):
                    created = local.create_task(repo, f"task {index}-{n}")
                    with lock:
                        ids.append(created["task_id"])
            finally:
                local.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(ids), 40)
        self.assertEqual(len(set(ids)), 40)

    # ---- steps and sessions ------------------------------------------------------------

    def test_steps_carry_a_role_and_acceptance_and_get_increasing_positions(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.board.create_task(repo, "t")["task_id"]
        first = self.board.add_step(task, "extract", "implementer")
        second = self.board.add_step(
            task,
            "check",
            "verifier",
            acceptance=[{"text": "row count matches the source page", "check": "machine"}],
            max_loops=1,
        )
        self.assertEqual((first["position"], second["position"]), (1, 2))
        steps = self.board.get_task(task)["steps"]
        self.assertEqual([s["role"] for s in steps], ["implementer", "verifier"])
        self.assertEqual(steps[1]["max_loops"], 1)
        self.assertEqual(steps[1]["acceptance"][0]["check"], "machine")

    def test_unknown_role_and_bad_acceptance_are_rejected(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.board.create_task(repo, "t")["task_id"]
        with self.assertRaises(InvalidInput):
            self.board.add_step(task, "x", "wizard")
        with self.assertRaises(InvalidInput):
            self.board.add_step(task, "x", "verifier", acceptance=[{"text": "ok", "check": "maybe"}])
        with self.assertRaises(InvalidInput):
            self.board.add_step(task, "x", "verifier", acceptance=[{"text": " ", "check": "human"}])

    def test_binding_the_same_session_twice_keeps_one_link(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.board.create_task(repo, "t")["task_id"]
        first = self.board.bind_session(task, "orca", "pane-1")
        again = self.board.bind_session(task, "orca", "pane-1")
        other = self.board.bind_session(task, "orca", "pane-2")
        self.assertEqual(first["binding_id"], again["binding_id"])
        self.assertNotEqual(first["binding_id"], other["binding_id"])
        self.assertEqual(len(self.board.get_task(task)["sessions"]), 2)

    def test_unknown_task_is_reported_as_not_found(self):
        with self.assertRaises(NotFound):
            self.board.get_task("T-999")
        with self.assertRaises(NotFound):
            self.board.bind_session("T-999", "orca", "pane-1")

    # ---- artifacts ---------------------------------------------------------------------

    def test_artifact_outside_git_survives_deleting_its_source_folder(self):
        loose = self.tmp / "scratch"
        loose.mkdir()
        csv = loose / "table-3-2.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(loose, "extract table 3.2")["task_id"]
        added = self.board.add_artifact(task, csv, "data_file", created_by="claude")
        for child in loose.iterdir():
            child.unlink()
        loose.rmdir()
        opened = self.board.open_artifact(added["artifact_id"])
        with open(opened["path"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), CSV_V1)
        self.assertEqual(opened["sha256"], added["sha256"])

    def test_csv_from_a_removed_worktree_is_still_reachable_through_the_card(self):
        repo = make_git_repo(self.tmp, "book")
        worktree = add_worktree(repo, self.tmp / "book-temp", "temp-extract")
        csv = worktree / "table-3-2.csv"  # untracked file, never committed
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(worktree, "extract table 3.2")["task_id"]
        added = self.board.add_artifact(task, csv, "data_file")
        git(repo, "worktree", "remove", "--force", str(worktree))
        self.assertFalse(worktree.exists())
        opened = self.board.open_artifact(added["artifact_id"])
        with open(opened["path"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), CSV_V1)

    def test_artifact_inside_a_known_checkout_records_a_relative_path_only(self):
        repo = make_git_repo(self.tmp, "book")
        (repo / "out").mkdir()
        csv = repo / "out" / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        self.board.add_artifact(task, csv, "data_file")
        row = self.board.store.conn.execute("SELECT source_repo_id, source_relpath FROM artifact_versions").fetchone()
        self.assertEqual(row["source_relpath"], os.path.join("out", "t.csv"))
        self.assertFalse(row["source_relpath"].startswith(os.sep))

    def test_changed_content_creates_a_new_version_and_old_versions_stay_openable(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        task = self.board.create_task(repo, "t")["task_id"]
        csv.write_text(CSV_V1, encoding="utf-8")
        v1 = self.board.add_artifact(task, csv, "data_file")
        csv.write_text(CSV_V2, encoding="utf-8")
        v2 = self.board.add_artifact(task, csv, "data_file")
        self.assertEqual((v1["version"], v2["version"]), (1, 2))
        self.assertEqual(v1["artifact_id"], v2["artifact_id"])
        with open(self.board.open_artifact(v1["artifact_id"], version=1)["path"], encoding="utf-8") as h:
            self.assertEqual(h.read(), CSV_V1)
        with open(self.board.open_artifact(v1["artifact_id"])["path"], encoding="utf-8") as h:
            self.assertEqual(h.read(), CSV_V2)

    def test_same_content_again_does_not_create_a_new_version(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        first = self.board.add_artifact(task, csv, "data_file")
        second = self.board.add_artifact(task, csv, "data_file")
        self.assertEqual(first, second)

    def test_repeating_the_same_add_event_returns_the_same_result(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        first = self.board.add_artifact(task, csv, "data_file", event_id="evt-add")
        second = self.board.add_artifact(task, csv, "data_file", event_id="evt-add")
        self.assertEqual(first, second)
        count = self.board.store.conn.execute("SELECT COUNT(*) FROM artifact_versions").fetchone()[0]
        self.assertEqual(count, 1)

    def test_tampered_blob_is_reported_as_a_checksum_mismatch(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        added = self.board.add_artifact(task, csv, "data_file")
        path = blob_path(self.board.store, added["sha256"])
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        path.write_text("tampered", encoding="utf-8")
        with self.assertRaises(ChecksumMismatch):
            self.board.open_artifact(added["artifact_id"])

    def test_missing_blob_is_reported_as_missing_not_as_empty(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        added = self.board.add_artifact(task, csv, "data_file")
        blob_path(self.board.store, added["sha256"]).unlink()
        with self.assertRaises(ArtifactMissing):
            self.board.open_artifact(added["artifact_id"])

    def test_blobs_are_read_only_on_disk(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        added = self.board.add_artifact(task, csv, "data_file")
        mode = blob_path(self.board.store, added["sha256"]).stat().st_mode
        self.assertEqual(mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH), 0)

    def test_oversized_file_leaves_no_temp_or_blob_behind(self):
        big = self.tmp / "big.bin"
        big.write_bytes(b"x" * 100)
        with self.assertRaises(InvalidInput):
            store_blob(self.board.store, big, max_bytes=10)
        self.assertEqual(list(self.board.store.tmp_dir.iterdir()), [])
        self.assertEqual(list(self.board.store.blob_dir.glob("*/*")), [])

    def test_a_blob_without_a_database_row_is_listed_as_unreferenced(self):
        orphan = self.tmp / "orphan.csv"
        orphan.write_text(CSV_V1, encoding="utf-8")
        info = store_blob(self.board.store, orphan)  # copy done, database commit never happened
        self.assertIn(info.sha256, self.board.unreferenced_blobs())
        repo = make_git_repo(self.tmp, "book")
        task = self.board.create_task(repo, "t")["task_id"]
        self.board.add_artifact(task, orphan, "data_file")
        self.assertNotIn(info.sha256, self.board.unreferenced_blobs())

    def test_invalid_kind_and_non_file_sources_are_rejected(self):
        repo = make_git_repo(self.tmp, "book")
        task = self.board.create_task(repo, "t")["task_id"]
        with self.assertRaises(InvalidInput):
            self.board.add_artifact(task, repo / "README.md", "spreadsheet")
        with self.assertRaises(InvalidInput):
            self.board.add_artifact(task, repo, "data_file")  # a directory
        with self.assertRaises(NotFound):
            self.board.add_artifact("T-999", repo / "README.md", "data_file")

    def test_task_revision_grows_when_the_card_changes(self):
        repo = make_git_repo(self.tmp, "book")
        csv = self.tmp / "t.csv"
        csv.write_text(CSV_V1, encoding="utf-8")
        task = self.board.create_task(repo, "t")["task_id"]
        before = self.board.get_task(task)["revision"]
        self.board.add_artifact(task, csv, "data_file")
        self.assertGreater(self.board.get_task(task)["revision"], before)
