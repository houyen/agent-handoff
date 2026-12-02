-- Schema version 10: local usage log. Codes, ids and numbers only; never prompt text, paths or tokens.
CREATE TABLE usage_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    event       TEXT NOT NULL,
    actor       TEXT NOT NULL,
    surface     TEXT NOT NULL,
    repo_id     TEXT,
    task_id     TEXT,
    step_role   TEXT,
    attempt_id  TEXT,
    duration_ms INTEGER,
    outcome     TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX usage_events_by_time ON usage_events (ts);
CREATE INDEX usage_events_by_task ON usage_events (task_id, ts);
