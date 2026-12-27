-- Migration 005: Persist transcript source provenance on messages for restart reconciliation

ALTER TABLE messages ADD COLUMN source_path TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN source_generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN source_byte_offset INTEGER NOT NULL DEFAULT -1;
ALTER TABLE messages ADD COLUMN turn_id TEXT NOT NULL DEFAULT '';
