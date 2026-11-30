-- agent-handoff schema, version 1 (milestone 1).
-- Only the single board service/facade opens this database for writing.
-- Timestamps are UTC ISO-8601 strings. Absolute machine paths live only in `checkouts`.

CREATE TABLE repos (
    repo_id      TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('git', 'folder')),
    created_at   TEXT NOT NULL
);

-- One row per checkout (main repo directory, linked worktree, or plain folder).
CREATE TABLE checkouts (
    checkout_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id      TEXT NOT NULL REFERENCES repos (repo_id),
    path         TEXT NOT NULL UNIQUE,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL
);

CREATE TABLE tasks (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL UNIQUE,
    repo_id    TEXT NOT NULL REFERENCES repos (repo_id),
    title      TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'ready'
               CHECK (status IN ('ready', 'in_progress', 'needs_user', 'done')),
    revision   INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- A step belongs to a task; the role belongs to the step, never to a session.
CREATE TABLE steps (
    step_id         TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks (task_id),
    position        INTEGER NOT NULL,
    title           TEXT NOT NULL,
    role            TEXT NOT NULL
                    CHECK (role IN ('planner', 'researcher', 'implementer', 'verifier', 'recorder', 'user')),
    acceptance_json TEXT NOT NULL DEFAULT '[]',
    max_loops       INTEGER NOT NULL DEFAULT 2 CHECK (max_loops >= 0),
    created_at      TEXT NOT NULL,
    UNIQUE (task_id, position)
);

CREATE TABLE artifacts (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id TEXT NOT NULL UNIQUE,
    task_id     TEXT NOT NULL REFERENCES tasks (task_id),
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL
                CHECK (kind IN ('plan', 'research_note', 'data_file', 'diff', 'verdict', 'doc_update')),
    created_at  TEXT NOT NULL,
    UNIQUE (task_id, name)
);

-- Immutable content versions. Blob file name equals sha256; rows are never updated.
CREATE TABLE artifact_versions (
    artifact_id   TEXT NOT NULL REFERENCES artifacts (artifact_id),
    version       INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL,
    source_repo_id TEXT REFERENCES repos (repo_id),
    source_relpath TEXT,
    created_by    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (artifact_id, version)
);

-- Links a task to a live or past session of some adapter (for example an Orca pane key).
CREATE TABLE session_bindings (
    binding_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks (task_id),
    adapter     TEXT NOT NULL,
    session_ref TEXT NOT NULL,
    repo_id     TEXT NOT NULL REFERENCES repos (repo_id),
    created_at  TEXT NOT NULL,
    UNIQUE (task_id, adapter, session_ref)
);

-- Idempotency ledger: the same event id always returns the first stored result.
CREATE TABLE events (
    event_id    TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
