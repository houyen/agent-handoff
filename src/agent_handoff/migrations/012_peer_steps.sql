-- Schema version 12: two steps of one card can work as peers and message each other through the board.
-- Steps with the same peer_group are peers. A message is stored before anything is sent to the host.
ALTER TABLE steps ADD COLUMN peer_group TEXT;
CREATE TABLE peer_messages (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL REFERENCES tasks (task_id),
    from_step_id    TEXT NOT NULL REFERENCES steps (step_id),
    from_attempt_id TEXT NOT NULL REFERENCES attempts (attempt_id),
    to_step_id      TEXT NOT NULL REFERENCES steps (step_id),
    to_attempt_id   TEXT REFERENCES attempts (attempt_id),  -- the attempt it was sent to; NULL until then
    body            TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'waiting'
                    CHECK (state IN ('waiting', 'sending', 'sent', 'unknown_sent', 'undeliverable')),
    reason          TEXT,  -- a code that says why it was not (or may not have been) delivered
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX peer_messages_by_task ON peer_messages (task_id, seq);
CREATE INDEX peer_messages_by_state ON peer_messages (state, seq);
