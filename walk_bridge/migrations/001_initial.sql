-- Initial Walk Voice Bridge SQLite schema (Task 1.1)

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('codex', 'claude', 'antigravity-cli', 'antigravity-desktop')),
    external_session_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL CHECK (source IN ('bridge', 'discovered')),
    project TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    is_subagent INTEGER NOT NULL DEFAULT 0 CHECK (is_subagent IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_provider_ext
ON sessions(provider, external_session_id)
WHERE external_session_id != '';

CREATE INDEX IF NOT EXISTS idx_sessions_updated_at
ON sessions(updated_at DESC);


CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    source_message_id TEXT NOT NULL DEFAULT '',
    markdown_text TEXT NOT NULL,
    speech_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    read_at TEXT,
    listened_at TEXT,
    playback_offset_sec REAL NOT NULL DEFAULT 0.0,
    audio_path TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_dedupe
ON messages(session_id, role, source_message_id)
WHERE source_message_id != '';

CREATE INDEX IF NOT EXISTS idx_messages_session_seq
ON messages(session_id, seq);

CREATE INDEX IF NOT EXISTS idx_messages_seq
ON messages(seq);


CREATE TABLE IF NOT EXISTS live_bindings (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    pane_id TEXT NOT NULL DEFAULT '',
    history_key TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    binding_source TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'unresolved' CHECK (state IN ('live', 'working', 'waiting', 'offline', 'unresolved')),
    verified_at TEXT,
    updated_at TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS source_cursors (
    source_path TEXT PRIMARY KEY,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    provider TEXT NOT NULL CHECK (provider IN ('codex', 'claude', 'antigravity-cli', 'antigravity-desktop')),
    byte_offset INTEGER NOT NULL DEFAULT 0,
    file_size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    last_source_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS outbox (
    request_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    pane_id TEXT NOT NULL DEFAULT '',
    prompt_text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'queued', 'confirmed', 'failed', 'unknown')),
    lpm_queue_id TEXT NOT NULL DEFAULT '',
    error_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_outbox_session_created
ON outbox(session_id, created_at);


CREATE TABLE IF NOT EXISTS playback_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE REFERENCES messages(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'playing', 'paused', 'completed', 'skipped')),
    segment_index INTEGER NOT NULL DEFAULT 0,
    offset_sec REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_playback_queue_pos
ON playback_queue(position, id);


CREATE TABLE IF NOT EXISTS preferences (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
