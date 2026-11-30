-- Schema version 5: one git worktree per dispatch attempt, and what happened to it.

CREATE TABLE attempt_worktrees (
    attempt_id       TEXT PRIMARY KEY REFERENCES attempts (attempt_id),
    name             TEXT NOT NULL,
    path             TEXT NOT NULL,
    branch           TEXT,
    repo_path        TEXT NOT NULL,
    base_commit      TEXT NOT NULL,
    state            TEXT NOT NULL
                     CHECK (state IN ('created', 'captured', 'removed', 'kept', 'needs_attention')),
    tree_sha         TEXT,
    diff_artifact_id TEXT REFERENCES artifacts (artifact_id),
    note             TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE INDEX attempt_worktrees_by_state ON attempt_worktrees (state);
