-- Schema version 8: allow 'head_with_diffs' worktree base mode and store approved check commands on repo_notes.

CREATE TABLE attempt_worktrees_new (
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
    updated_at       TEXT NOT NULL,
    base_mode        TEXT NOT NULL DEFAULT 'head'
                     CHECK (base_mode IN ('head', 'working_tree', 'head_with_diffs'))
);
INSERT INTO attempt_worktrees_new
    (attempt_id, name, path, branch, repo_path, base_commit, state, tree_sha, diff_artifact_id, note, created_at, updated_at, base_mode)
SELECT attempt_id, name, path, branch, repo_path, base_commit, state, tree_sha, diff_artifact_id, note, created_at, updated_at, base_mode
FROM attempt_worktrees;
DROP TABLE attempt_worktrees;
ALTER TABLE attempt_worktrees_new RENAME TO attempt_worktrees;
CREATE INDEX attempt_worktrees_by_state ON attempt_worktrees (state);

ALTER TABLE repo_notes ADD COLUMN command_json TEXT;
