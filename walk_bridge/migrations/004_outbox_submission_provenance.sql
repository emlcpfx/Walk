-- Migration 004: Outbox submission provenance (cursor generation & submission timestamp)

ALTER TABLE outbox ADD COLUMN cursor_generation_before INTEGER NOT NULL DEFAULT 1;
ALTER TABLE outbox ADD COLUMN submitted_at TEXT;
