-- Schema version 7: a capability may now also write (add artifacts, complete its attempt over HTTP).
-- SQLite cannot change a CHECK constraint in place, so the table is rebuilt. Tokens are short-lived and are
-- re-derived for every send, so nothing is lost by carrying the rows over as they are.
CREATE TABLE capabilities_new (
    token_hash TEXT PRIMARY KEY,
    task_id    TEXT NOT NULL REFERENCES tasks (task_id),
    attempt_id TEXT,
    scope      TEXT NOT NULL CHECK (scope IN ('read', 'comment', 'write')),
    label      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
INSERT INTO capabilities_new SELECT token_hash, task_id, attempt_id, scope, label, created_at, expires_at FROM capabilities;
DROP TABLE capabilities;
ALTER TABLE capabilities_new RENAME TO capabilities;
