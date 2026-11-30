-- Schema version 2 (milestone 3): decisions, dispatch intents, attempts and their audit trail.
-- An intent says WHAT should be sent and WHEN; an attempt is one try to send it.

CREATE TABLE decisions (
    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks (task_id),
    revision    INTEGER NOT NULL,
    text        TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (task_id, revision)
);

-- intent_key is a hash of the declared input bundle, so the same click always yields the same key.
CREATE TABLE dispatch_intents (
    intent_key        TEXT PRIMARY KEY,
    task_id           TEXT NOT NULL REFERENCES tasks (task_id),
    step_id           TEXT NOT NULL REFERENCES steps (step_id),
    decision_revision INTEGER,
    input_json        TEXT NOT NULL,   -- canonical declared bundle: artifact refs, target, producer. No prompt text.
    input_hash        TEXT NOT NULL,
    resolved_json     TEXT,            -- concrete artifact versions, pinned when the intent is released
    status            TEXT NOT NULL
                      CHECK (status IN ('waiting', 'ready', 'stale', 'blocked', 'cancelled')),
    status_reason     TEXT,
    created_by        TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE attempts (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id  TEXT NOT NULL UNIQUE,
    intent_key  TEXT NOT NULL REFERENCES dispatch_intents (intent_key),
    number      INTEGER NOT NULL,
    state       TEXT NOT NULL
                CHECK (state IN ('queued', 'claimed', 'accepted', 'running',
                                 'succeeded', 'failed', 'cancelled', 'unknown_sent')),
    request_id  TEXT NOT NULL UNIQUE,
    claimed_by  TEXT,
    claimed_at  TEXT,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (intent_key, number)
);

-- At most one live attempt per intent: a second sender can never be created by accident.
CREATE UNIQUE INDEX one_active_attempt_per_intent
    ON attempts (intent_key)
    WHERE state IN ('queued', 'claimed', 'accepted', 'running', 'unknown_sent');

CREATE INDEX attempts_by_state ON attempts (state, seq);

CREATE TABLE attempt_events (
    attempt_id    TEXT NOT NULL REFERENCES attempts (attempt_id),
    seq           INTEGER NOT NULL,
    from_state    TEXT,
    to_state      TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (attempt_id, seq)
);
