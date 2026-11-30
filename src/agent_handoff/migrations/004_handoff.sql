-- Schema version 4 (milestone 5): pinned role briefs, per-repo knowledge pointers, and the dispatch switch.

-- A role brief is copied here when an intent is created, so the exact text a session was given can always
-- be shown later even if roles/<role>.md changes. Rows are never updated.
CREATE TABLE role_briefs (
    sha256     TEXT PRIMARY KEY,
    role       TEXT NOT NULL,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Long-lived knowledge belongs to a repo and points at a document in it (with the hash seen when it was
-- verified), so a receiving session can tell whether the document changed since. Card-specific decisions
-- stay in `decisions`; nothing here is shared between repos, even repos with the same folder name.
CREATE TABLE repo_notes (
    note_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id              TEXT NOT NULL REFERENCES repos (repo_id),
    kind                 TEXT NOT NULL CHECK (kind IN ('convention', 'tool')),
    note_key             TEXT NOT NULL,
    summary              TEXT NOT NULL,
    doc_relpath          TEXT,
    doc_sha256           TEXT,
    doc_commit           TEXT,
    evidence_artifact_id TEXT REFERENCES artifacts (artifact_id),
    active               INTEGER NOT NULL DEFAULT 1,
    verified_at          TEXT NOT NULL,
    created_by           TEXT NOT NULL
);
CREATE UNIQUE INDEX one_active_note_per_key ON repo_notes (repo_id, kind, note_key) WHERE active = 1;

-- Machine-level switches. `dispatch_enabled` = 0 stops every sender (dispatcher, recovery, the service).
CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_enabled', '1', datetime('now'));
