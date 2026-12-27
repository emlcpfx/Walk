-- Migration 006: Direct Codex session ownership and execution state columns

ALTER TABLE sessions ADD COLUMN control_method TEXT NOT NULL DEFAULT 'external-read-only'
    CHECK (control_method IN ('walk-app-server', 'walk-cli-resume', 'lpm', 'external-read-only'));
ALTER TABLE sessions ADD COLUMN model TEXT NOT NULL DEFAULT '';
ALTER TABLE sessions ADD COLUMN execution_state TEXT NOT NULL DEFAULT 'idle'
    CHECK (execution_state IN (
        'starting',
        'idle',
        'running',
        'waiting_for_approval',
        'interrupting',
        'interrupted',
        'disconnected',
        'recovering',
        'failed',
        'closed'
    ));
ALTER TABLE sessions ADD COLUMN current_turn_id TEXT NOT NULL DEFAULT '';
ALTER TABLE sessions ADD COLUMN controller_instance_id TEXT NOT NULL DEFAULT '';
