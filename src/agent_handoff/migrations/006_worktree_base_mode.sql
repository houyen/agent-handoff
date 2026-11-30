-- Schema version 6: what a per-attempt worktree was started from.
-- head: the repository's committed HEAD. working_tree: a snapshot commit of its uncommitted working state.
ALTER TABLE attempt_worktrees ADD COLUMN base_mode TEXT NOT NULL DEFAULT 'head'
    CHECK (base_mode IN ('head', 'working_tree'));
