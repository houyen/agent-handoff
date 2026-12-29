-- Schema version 13: lessons a card taught, drafted from recorded signals and used only after the user approves them.
-- One card has at most one lesson. Approved lessons reach later prompts of the same repo until they expire.
CREATE TABLE lessons (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    lesson_id    TEXT NOT NULL UNIQUE,
    repo_id      TEXT NOT NULL REFERENCES repos (repo_id),
    task_id      TEXT NOT NULL UNIQUE REFERENCES tasks (task_id),
    signal       TEXT NOT NULL,           -- the signal code this lesson is meant to prevent
    signals_json TEXT NOT NULL,           -- every signal of the card when the lesson was drafted: the evidence
    summary      TEXT NOT NULL,
    role         TEXT,                    -- only steps of this role get it; NULL means every role
    state        TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'approved', 'rejected', 'retired')),
    days         INTEGER NOT NULL,        -- how long it stays in prompts, counted from the approval
    expires_at   TEXT,
    decided_by   TEXT,
    user_said    TEXT,
    created_at   TEXT NOT NULL,
    decided_at   TEXT
);
CREATE INDEX lessons_by_repo ON lessons (repo_id, state);
