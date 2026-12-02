-- Schema version 9: a step can be voided. It stays in the record (attempts, decisions and artifacts point at it)
-- but no longer counts toward the card's progress or status.
ALTER TABLE steps ADD COLUMN voided_at TEXT;
ALTER TABLE steps ADD COLUMN void_reason TEXT;
