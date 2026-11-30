-- Schema version 3 (milestone 2): comments, capability tokens for agent sessions, artifact anchors.

-- Comments only store information. Nothing here ever creates an intent or an attempt.
CREATE TABLE comments (
    comment_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks (task_id),
    author      TEXT NOT NULL,
    author_kind TEXT NOT NULL CHECK (author_kind IN ('user', 'agent', 'system')),
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX comments_by_task ON comments (task_id, comment_id);

-- A narrow, expiring capability for one agent session on one card. Only the hash of the token is stored.
CREATE TABLE capabilities (
    token_hash TEXT PRIMARY KEY,
    task_id    TEXT NOT NULL REFERENCES tasks (task_id),
    attempt_id TEXT,
    scope      TEXT NOT NULL CHECK (scope IN ('read', 'comment')),
    label      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- Optional source coordinates (for example a page and a cell) that let the UI offer "view cells".
ALTER TABLE artifact_versions ADD COLUMN anchors_json TEXT;
