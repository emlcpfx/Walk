-- Migration 003: Outbox delivery metadata, authoritative message versioning, and segmented playback

CREATE TABLE outbox_new (
    request_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    expected_provider TEXT NOT NULL DEFAULT '',
    expected_external_session_id TEXT NOT NULL DEFAULT '',
    originating_message_id TEXT NOT NULL DEFAULT '',
    pane_id TEXT NOT NULL DEFAULT '',
    binding_generation TEXT NOT NULL DEFAULT '',
    prompt_text TEXT NOT NULL,
    input_method TEXT NOT NULL DEFAULT 'text' CHECK (input_method IN ('voice', 'text')),
    status TEXT NOT NULL CHECK (status IN ('draft', 'submitting', 'queued', 'confirmed', 'failed', 'unknown')),
    lpm_queue_id TEXT NOT NULL DEFAULT '',
    error_text TEXT NOT NULL DEFAULT '',
    cursor_offset_before INTEGER NOT NULL DEFAULT 0,
    confirmed_source_message_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT
);

INSERT INTO outbox_new (
    request_id, session_id, pane_id, prompt_text, status,
    lpm_queue_id, error_text, created_at, updated_at, confirmed_at
)
SELECT
    request_id, session_id, pane_id, prompt_text, status,
    lpm_queue_id, error_text, created_at, updated_at, confirmed_at
FROM outbox;

DROP TABLE outbox;

ALTER TABLE outbox_new RENAME TO outbox;

CREATE INDEX IF NOT EXISTS idx_outbox_session_status
ON outbox(session_id, status, created_at);

ALTER TABLE messages ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE messages ADD COLUMN is_authoritative INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN playback_eligible INTEGER NOT NULL DEFAULT 0;

ALTER TABLE playback_queue ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE playback_queue ADD COLUMN mode TEXT NOT NULL DEFAULT 'full';
ALTER TABLE playback_queue ADD COLUMN total_segments INTEGER NOT NULL DEFAULT 0;
ALTER TABLE playback_queue ADD COLUMN play_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE playback_queue ADD COLUMN interrupted_from_state TEXT NOT NULL DEFAULT '';
ALTER TABLE playback_queue ADD COLUMN error_text TEXT NOT NULL DEFAULT '';
ALTER TABLE playback_queue ADD COLUMN is_manual INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS playback_segments (
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    content_version INTEGER NOT NULL,
    mode TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    segment_text TEXT NOT NULL,
    is_code INTEGER NOT NULL DEFAULT 0,
    audio_path TEXT NOT NULL DEFAULT '',
    duration_sec REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'failed')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (message_id, content_version, mode, segment_index)
);
