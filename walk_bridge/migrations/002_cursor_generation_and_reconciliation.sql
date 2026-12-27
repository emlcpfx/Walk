-- Migration 002: Add file generation, bounded O(1) fingerprints, and durable parser state to source_cursors

ALTER TABLE source_cursors ADD COLUMN generation INTEGER NOT NULL DEFAULT 1;
ALTER TABLE source_cursors ADD COLUMN file_id TEXT NOT NULL DEFAULT '';
ALTER TABLE source_cursors ADD COLUMN prefix_sha256 TEXT NOT NULL DEFAULT '';
ALTER TABLE source_cursors ADD COLUMN tail_sha256 TEXT NOT NULL DEFAULT '';
ALTER TABLE source_cursors ADD COLUMN parser_state_json TEXT NOT NULL DEFAULT '{}';
