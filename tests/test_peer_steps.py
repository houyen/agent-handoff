"""Peer steps: pairing rules, message storage, limits, and upgrades of older databases."""

from __future__ import annotations

import shutil
import unittest
from unittest.mock import patch

import support  # noqa: F401  (first: puts this checkout's src on the import path)
import test_dispatch_recovery as base

from agent_handoff import store as store_mod
from agent_handoff.backup import create_backup, restore_backup
from agent_handoff.board import Board
from agent_handoff.errors import EventConflict, InvalidInput, NotFound
from agent_handoff.peers import DEFAULT_MESSAGE_LIMIT, MAX_BODY_CHARS, PeerFinished, PeerLimitReached

OTHER_TARGET = {"adapter": "fake", "session_ref": "codex-1"}


class PeerBase(base.DispatchBase):
    def setUp(self):
        super().setUp()
        self.other = self.board.add_step(self.task, "read the table", "implementer")["step_id"]

    def pair(self):
        return self.board.pair_steps(self.task, self.step, self.other)

    def start(self, step_id, target=base.TARGET, **extra) -> str:
        attempt = self.submit(step_id=step_id, target=target, **extra)["attempt_ids"][0]
        self.dispatcher.run_once()
        self.assertIn(self.board.get_attempt(attempt)["state"], ("accepted", "running"))
        return attempt

    def start_both(self) -> tuple[str, str]:
        self.pair()
        return self.start(self.step), self.start(self.other, OTHER_TARGET)

    def peer_ids(self) -> dict:
        return {s["step_id"]: s["peer_step_id"] for s in self.board.get_task(self.task)["steps"]}


class PairingTest(PeerBase):
    def test_a_pair_is_mutual_and_steps_start_without_a_peer(self):
        self.assertEqual(self.peer_ids(), {self.step: None, self.other: None})
        self.pair()
        self.assertEqual(self.peer_ids(), {self.step: self.other, self.other: self.step})

    def test_pairing_the_same_two_steps_again_changes_nothing(self):
        self.assertEqual(self.pair(), self.board.pair_steps(self.task, self.other, self.step))

    def test_a_verifier_or_user_step_cannot_be_a_peer(self):
        for role in ("verifier", "user"):
            step = self.board.add_step(self.task, role, role)["step_id"]
            with self.assertRaisesRegex(InvalidInput, "cannot work as a peer"):
                self.board.pair_steps(self.task, self.step, step)
        self.assertIsNone(self.peer_ids()[self.step])

    def test_a_paired_step_cannot_become_a_verifier(self):
        self.pair()
        with self.assertRaisesRegex(InvalidInput, "unpair"):
            self.board.update_step(self.task, self.step, role="verifier")
        self.board.update_step(self.task, self.step, role="researcher")

    def test_steps_of_different_cards_cannot_be_peers(self):
        card = self.board.create_task(self.repo, "another card")["task_id"]
        foreign = self.board.add_step(card, "elsewhere", "implementer")["step_id"]
        with self.assertRaises(NotFound):
            self.board.pair_steps(self.task, self.step, foreign)

    def test_a_step_has_one_peer_at_most_and_never_itself(self):
        third = self.board.add_step(self.task, "third", "implementer")["step_id"]
        self.pair()
        with self.assertRaisesRegex(InvalidInput, "already has a peer"):
            self.board.pair_steps(self.task, self.step, third)
        with self.assertRaises(InvalidInput):
            self.board.pair_steps(self.task, third, third)

    def test_a_step_that_was_sent_cannot_be_paired_or_unpaired(self):
        self.submit()
        with self.assertRaisesRegex(InvalidInput, "before sending"):
            self.pair()
        third = self.board.add_step(self.task, "third", "implementer")["step_id"]
        self.board.pair_steps(self.task, self.other, third)
        self.submit(step_id=third)
        with self.assertRaisesRegex(InvalidInput, "cannot change"):
            self.board.unpair_step(self.task, self.other)

    def test_unpairing_frees_both_steps(self):
        self.pair()
        self.board.unpair_step(self.task, self.other)
        self.assertEqual(self.peer_ids(), {self.step: None, self.other: None})
        self.pair()

    def test_deleting_an_unsent_peer_frees_the_other_step(self):
        self.pair()
        self.board.remove_step(self.task, self.other)
        self.assertEqual(self.peer_ids(), {self.step: None})
        third = self.board.add_step(self.task, "third", "implementer")["step_id"]
        self.board.pair_steps(self.task, self.step, third)

    def test_a_peer_cannot_wait_for_the_other_to_finish(self):
        self.pair()
        producer = self.submit()["intent_key"]
        with self.assertRaisesRegex(InvalidInput, "same time"):
            self.submit(step_id=self.other, producer_intent=producer)
        with self.assertRaisesRegex(InvalidInput, "same time"):
            self.board.decide_and_dispatch(self.task, self.other, "go", OTHER_TARGET, event_id="click-1",
                                           producer_intent=producer)


class MessageTest(PeerBase):
    def test_a_message_goes_to_the_other_step_and_is_only_stored(self):
        first, second = self.start_both()
        deliveries = [self.fake.delivery_count(ref) for ref in ("claude-1", "codex-1")]
        result = self.board.add_peer_message(first, "  fields: id, total  ")
        self.assertEqual((result["from_step_id"], result["to_step_id"]), (self.step, self.other))
        self.board.add_peer_message(second, "add a checksum")
        stored = self.board.peer_messages(self.task)
        self.assertEqual([m["body"] for m in stored], ["fields: id, total", "add a checksum"])
        self.assertEqual({m["state"] for m in stored}, {"waiting"})
        self.assertEqual([m["to_attempt_id"] for m in stored], [None, None])
        self.assertEqual([self.fake.delivery_count(ref) for ref in ("claude-1", "codex-1")], deliveries)

    def test_a_repeated_event_id_stores_one_message(self):
        first, _ = self.start_both()
        one = self.board.add_peer_message(first, "hello", event_id="m-1")
        self.assertEqual(one, self.board.add_peer_message(first, "hello", event_id="m-1"))
        self.assertEqual(len(self.board.peer_messages(self.task)), 1)
        with self.assertRaises(EventConflict):
            self.board.add_comment(self.task, "hello", "user", event_id="m-1")

    def test_a_step_without_a_peer_cannot_send(self):
        attempt = self.start(self.step)
        with self.assertRaisesRegex(InvalidInput, "no peer"):
            self.board.add_peer_message(attempt, "anyone there?")

    def test_a_message_waits_for_a_peer_that_has_not_started(self):
        self.pair()
        first = self.start(self.step)
        self.assertEqual(self.board.add_peer_message(first, "early note")["state"], "waiting")

    def test_a_finished_peer_refuses_and_nothing_is_stored(self):
        first, second = self.start_both()
        self.board.complete_attempt(second, "succeeded", {"via": "test"})
        with self.assertRaises(PeerFinished):
            self.board.add_peer_message(first, "too late")
        self.assertEqual(self.board.peer_messages(self.task), [])

    def test_only_a_working_attempt_can_send(self):
        self.pair()
        queued = self.submit()["attempt_ids"][0]
        with self.assertRaisesRegex(InvalidInput, "is queued"):
            self.board.add_peer_message(queued, "not started")
        self.dispatcher.run_once()
        self.board.complete_attempt(queued, "failed", {"via": "test"})
        with self.assertRaisesRegex(InvalidInput, "is failed"):
            self.board.add_peer_message(queued, "already over")

    def test_the_body_must_be_text_of_a_reasonable_size(self):
        first, _ = self.start_both()
        for body in ("", "   ", None, 7, "x" * (MAX_BODY_CHARS + 1)):
            with self.assertRaises(InvalidInput):
                self.board.add_peer_message(first, body)
        self.board.add_peer_message(first, "x" * MAX_BODY_CHARS)

    def test_the_limit_is_per_step_and_only_the_user_raises_it(self):
        first, second = self.start_both()
        for index in range(DEFAULT_MESSAGE_LIMIT):
            left = self.board.add_peer_message(first, f"note {index}")["remaining"]
        self.assertEqual(left, 0)
        with self.assertRaises(PeerLimitReached):
            self.board.add_peer_message(first, "one too many")
        self.board.add_peer_message(second, "the other step has its own limit")
        self.assertEqual(self.board.allow_more_peer_messages(self.task, self.step, 2)["limit"], DEFAULT_MESSAGE_LIMIT + 2)
        self.assertEqual(self.board.add_peer_message(first, "allowed again")["remaining"], 1)

    def test_sending_the_step_again_does_not_reset_the_limit(self):
        first, _ = self.start_both()
        for index in range(DEFAULT_MESSAGE_LIMIT):
            self.board.add_peer_message(first, f"note {index}")
        self.board.complete_attempt(first, "failed", {"via": "test"})
        again = self.board.resend_attempt(first)["attempt_id"]
        self.dispatcher.run_once()
        with self.assertRaises(PeerLimitReached):
            self.board.add_peer_message(again, "fresh start")

    def test_the_extra_amount_is_checked(self):
        self.pair()
        for extra in (0, -1, 21, True, "3"):
            with self.assertRaises(InvalidInput):
                self.board.allow_more_peer_messages(self.task, self.step, extra)

    def test_the_usage_log_never_holds_the_message_text(self):
        first, _ = self.start_both()
        self.board.add_peer_message(first, "private wording")
        rows = [r["detail_json"] for r in self.board.store.conn.execute(
            "SELECT detail_json FROM usage_events WHERE event = 'peer_message_stored'")]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("private", rows[0])


class UpgradeTest(PeerBase):
    def test_a_version_11_board_keeps_its_steps_and_gains_peers(self):
        old = self.tmp / "migrations-v11"
        old.mkdir()
        for path in store_mod.MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"):
            if int(path.name[:3]) <= 11:
                shutil.copy2(path, old / path.name)
        home = self.tmp / "old-home"
        with patch.object(store_mod, "SCHEMA_VERSION", 11), patch.object(store_mod, "MIGRATIONS_DIR", old):
            store = store_mod.Store(home)
            store.conn.execute("INSERT INTO repos VALUES ('r1', 'book', 'git', 'now')")
            store.conn.execute("INSERT INTO tasks (task_id, repo_id, title, created_at, updated_at)"
                               " VALUES ('T-1', 'r1', 't', 'n', 'n')")
            for number in (1, 2):
                store.conn.execute("INSERT INTO steps (step_id, task_id, position, title, role, created_at)"
                                   " VALUES (?, 'T-1', ?, 's', 'implementer', 'n')", (f"T-1.S{number}", number))
            store.close()
        board = Board(home)
        self.addCleanup(board.close)
        self.assertEqual([s["peer_step_id"] for s in board.get_task("T-1")["steps"]], [None, None])
        board.pair_steps("T-1", "T-1.S1", "T-1.S2")
        self.assertEqual(board.peer_messages("T-1"), [])

    def test_a_backup_keeps_pairs_and_messages(self):
        first, _ = self.start_both()
        self.board.add_peer_message(first, "keep me")
        self.board.set_dispatch_enabled(False)
        create_backup(self.board, self.tmp / "backup")
        restore_backup(self.tmp / "backup", self.tmp / "restored")
        board = Board(self.tmp / "restored")
        self.addCleanup(board.close)
        self.assertEqual([m["body"] for m in board.peer_messages(self.task)], ["keep me"])
        peers = {s["step_id"]: s["peer_step_id"] for s in board.get_task(self.task)["steps"]}
        self.assertEqual(peers[self.step], self.other)


if __name__ == "__main__":
    unittest.main()
