-- Schema version 11: record which attempt submitted each artifact version (NULL for legacy or non-attempt uploads).
ALTER TABLE artifact_versions ADD COLUMN attempt_id TEXT;
CREATE INDEX artifact_versions_by_attempt ON artifact_versions (attempt_id);
