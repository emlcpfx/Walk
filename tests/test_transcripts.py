"""Offline synthetic tests for walk_bridge.transcripts (Task 1.3)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from walk_bridge.database import MIGRATIONS_DIR, WalkDatabase
from walk_bridge.transcripts import (
    AntigravityTranscriptReader,
    ClaudeTranscriptReader,
    CodexTranscriptReader,
    commit_incremental_ingestion,
    read_incremental_jsonl,
)


def test_incremental_partial_write_and_split_utf8_at_eof(tmp_path: Path) -> None:
    log = tmp_path / "partial.jsonl"
    line1 = (json.dumps({"id": 1, "text": "hello"}) + "\n").encode("utf-8")
    # 4-byte UTF-8 emoji '🚀' split across two writes before trailing '\n'
    full_line2 = (json.dumps({"id": 2, "text": "launch 🚀"}, ensure_ascii=False) + "\n").encode("utf-8")
    emoji_idx = full_line2.index("🚀".encode("utf-8"))
    partial_line2 = full_line2[: emoji_idx + 2]  # mid-UTF-8 char, no newline

    log.write_bytes(line1 + partial_line2)

    r1 = read_incremental_jsonl(log, byte_offset=0)
    assert len(r1.records) == 1
    assert r1.records[0].data["id"] == 1
    assert r1.end_offset == len(line1)
    assert r1.had_incomplete_tail is True

    # Complete the UTF-8 sequence and newline
    with log.open("ab") as fh:
        fh.write(full_line2[emoji_idx + 2 :])

    r2 = read_incremental_jsonl(log, byte_offset=r1.end_offset)
    assert len(r2.records) == 1
    assert r2.records[0].data["id"] == 2
    assert r2.records[0].data["text"] == "launch 🚀"
    assert r2.end_offset == len(line1) + len(full_line2)
    assert r2.had_incomplete_tail is False


def test_incremental_truncation_resets_offset_to_zero(tmp_path: Path) -> None:
    log = tmp_path / "rotated.jsonl"
    log.write_text(
        json.dumps({"n": 1, "pad": "x" * 200}) + "\n",
        encoding="utf-8",
    )
    r1 = read_incremental_jsonl(log, byte_offset=0)
    assert r1.end_offset > 100

    # Simulate file truncation / replacement with smaller content
    log.write_text(json.dumps({"n": 2}) + "\n", encoding="utf-8")
    r2 = read_incremental_jsonl(log, byte_offset=r1.end_offset)
    assert r2.was_truncated is True
    assert r2.start_offset == 0
    assert len(r2.records) == 1
    assert r2.records[0].data["n"] == 2


def test_incremental_malformed_json_line_skipped_without_losing_subsequent_lines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = tmp_path / "corrupt.jsonl"
    log.write_text(
        json.dumps({"ok": 1})
        + "\n"
        + "{SECRET_RAW_LINE_NOT_JSON\n"
        + json.dumps({"ok": 2})
        + "\n",
        encoding="utf-8",
    )
    with caplog.at_level("WARNING"):
        res = read_incremental_jsonl(log, byte_offset=0)

    assert [r.data["ok"] for r in res.records] == [1, 2]
    assert len(res.warnings) == 1
    assert res.end_offset == log.stat().st_size
    assert "SECRET_RAW_LINE_NOT_JSON" not in caplog.text


def test_incremental_handles_permission_error_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "locked.jsonl"
    log.write_text(json.dumps({"ok": 1}) + "\n", encoding="utf-8")

    orig_open = Path.open

    def fail_open(self: Path, *args, **kwargs):
        if self == log:
            raise PermissionError("sharing violation")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)
    res = read_incremental_jsonl(log, byte_offset=0)
    assert res.io_error == "PermissionError"
    assert res.records == []
    assert res.end_offset == 0


def test_stale_reader_cannot_regress_committed_cursor_or_duplicate(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", external_session_id="ext-1", cwd=str(tmp_path))
    src = str(tmp_path / "rollout.jsonl")

    # Newer reader commits offset 500
    c1 = commit_incremental_ingestion(
        db,
        source_path=src,
        session_id=sess["id"],
        provider="codex",
        messages=[{"role": "assistant", "markdown_text": "Turn 1", "source_message_id": "codex:turn:t1"}],
        expected_prev_offset=0,
        byte_offset=500,
        file_size=500,
        mtime_ns=100,
        last_source_id="codex:turn:t1",
    )
    assert len(c1.inserted) == 1
    assert c1.stale_skipped is False

    # Stale reader tries to commit from offset 0 -> 250
    c2 = commit_incremental_ingestion(
        db,
        source_path=src,
        session_id=sess["id"],
        provider="codex",
        messages=[{"role": "assistant", "markdown_text": "Stale", "source_message_id": "codex:turn:t0"}],
        expected_prev_offset=0,
        byte_offset=250,
        file_size=500,
        mtime_ns=100,
        last_source_id="codex:turn:t0",
    )
    assert c2.stale_skipped is True
    assert c2.inserted == []
    cursor = db.get_source_cursor(src)
    assert cursor is not None and cursor["byte_offset"] == 500
    assert db.count_messages(sess["id"]) == 1


def test_concurrent_incremental_ingestion_no_duplicates(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", external_session_id="ext-conc", cwd=str(tmp_path))
    log = tmp_path / "rollout-ext-conc.jsonl"
    log.write_text(
        json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Done."}})
        + "\n",
        encoding="utf-8",
    )

    reader = CodexTranscriptReader()

    def worker() -> int:
        res = reader.read_file(log, byte_offset=0)
        c = commit_incremental_ingestion(
            db,
            source_path=str(log),
            session_id=sess["id"],
            provider="codex",
            messages=[m.to_db_message() for m in res.messages],
            expected_prev_offset=0,
            byte_offset=res.byte_offset,
            file_size=res.file_size,
            mtime_ns=res.mtime_ns,
            last_source_id=res.last_source_id,
        )
        return len(c.inserted)

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(lambda _: worker(), range(4)))

    assert sum(counts) == 1
    assert db.count_messages(sess["id"]) == 1


def test_codex_dedupes_same_turn_preserves_distinct_turns_and_filters_subagents(tmp_path: Path) -> None:
    codex_file = tmp_path / "rollout-2026-12-26-11111111-1111-1111-1111-111111111111.jsonl"
    long_markdown = "# Heading\n\n- item 1\n- item 2\n\n```python\nprint('hello')\n```\n" + ("word " * 140)
    lines = [
        {"type": "session_meta", "payload": {"id": "11111111-1111-1111-1111-111111111111", "cwd": str(tmp_path), "source": "vscode"}},
        {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "text", "text": "system"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "commentary", "content": [{"type": "output_text", "text": "Thinking..."}]}},
        {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "turn-1", "item": {"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "Run tests"}]}}},
        # 3 representations of turn-1 final answer:
        {"type": "response_item", "payload": {"type": "message", "status": "completed", "id": "msg-1", "role": "assistant", "phase": "final_answer", "content": [{"type": "output_text", "text": long_markdown}]}},
        {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "turn-1", "item": {"type": "AgentMessage", "id": "msg-1", "phase": "final_answer", "content": [{"type": "text", "text": long_markdown}]}}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": long_markdown}},
        # Turn 2 & Turn 3 with identical text "Done."
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-2", "last_agent_message": "Done."}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-3", "last_agent_message": "Done."}},
    ]
    codex_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    res = CodexTranscriptReader().read_file(codex_file)
    assert res.is_subagent is False
    assert res.external_session_id == "11111111-1111-1111-1111-111111111111"
    assistant_msgs = [m for m in res.messages if m.role == "assistant"]
    user_msgs = [m for m in res.messages if m.role == "user"]
    assert len(user_msgs) == 1
    assert len(assistant_msgs) == 3
    assert assistant_msgs[0].source_message_id == "codex:turn:turn-1"
    assert assistant_msgs[0].markdown_text == long_markdown.strip()
    assert len(assistant_msgs[0].markdown_text) > 520
    assert assistant_msgs[1].source_message_id == "codex:turn:turn-2"
    assert assistant_msgs[2].source_message_id == "codex:turn:turn-3"

    # Subagent detection
    sub_file = tmp_path / "rollout-sub.jsonl"
    sub_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "sub-1", "cwd": str(tmp_path), "source": {"subagent": {"thread_spawn": {}}}}}) + "\n",
        encoding="utf-8",
    )
    sub_res = CodexTranscriptReader().read_file(sub_file)
    assert sub_res.is_subagent is True


def test_claude_multiblock_aggregation_tool_use_exclusion_and_subagent(tmp_path: Path) -> None:
    claude_file = tmp_path / "22222222-2222-2222-2222-222222222222.jsonl"
    reader = ClaudeTranscriptReader()

    # Chunk 1: user prompt, tool_use commentary (must be ignored), and first half of final msg_final
    chunk1 = [
        {"type": "user", "uuid": "u-1", "sessionId": "22222222-2222-2222-2222-222222222222", "isSidechain": False, "cwd": str(tmp_path), "message": {"role": "user", "content": "Check status"}},
        {"type": "assistant", "uuid": "a-1", "sessionId": "22222222-2222-2222-2222-222222222222", "isSidechain": False, "message": {"id": "msg_tool", "stop_reason": "tool_use", "content": [{"type": "text", "text": "Let me check..."}, {"type": "tool_use", "name": "bash"}]}},
        {"type": "assistant", "uuid": "a-2", "sessionId": "22222222-2222-2222-2222-222222222222", "isSidechain": False, "apiBlockIndex": 0, "message": {"id": "msg_final", "stop_reason": None, "content": [{"type": "thinking", "text": "secret thoughts"}]}},
        {"type": "assistant", "uuid": "a-3", "sessionId": "22222222-2222-2222-2222-222222222222", "isSidechain": False, "apiBlockIndex": 1, "message": {"id": "msg_final", "stop_reason": None, "content": [{"type": "text", "text": "Part 1."}]}},
    ]
    claude_file.write_text("\n".join(json.dumps(x) for x in chunk1) + "\n", encoding="utf-8")

    r1 = reader.read_file(claude_file, byte_offset=0)
    assert [m.role for m in r1.messages] == ["user"]

    # Chunk 2: final text block with stop_reason == "end_turn"
    chunk2 = [
        {"type": "assistant", "uuid": "a-4", "sessionId": "22222222-2222-2222-2222-222222222222", "isSidechain": False, "apiBlockIndex": 2, "message": {"id": "msg_final", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Part 2."}]}},
    ]
    with claude_file.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in chunk2) + "\n")

    r2 = reader.read_file(claude_file, byte_offset=r1.byte_offset)
    assert len(r2.messages) == 1
    assert r2.messages[0].role == "assistant"
    assert r2.messages[0].source_message_id == "claude:msg:msg_final"
    assert r2.messages[0].markdown_text == "Part 1.\nPart 2."
    assert "secret thoughts" not in r2.messages[0].markdown_text

    # Subagent path detection
    sub_dir = tmp_path / "22222222-2222-2222-2222-222222222222" / "subagents"
    sub_dir.mkdir(parents=True)
    sub_file = sub_dir / "agent-abc123.jsonl"
    sub_file.write_text(json.dumps({"type": "assistant", "isSidechain": True, "message": {"id": "m1", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Sub"}]}}) + "\n", encoding="utf-8")
    assert reader.read_file(sub_file).is_subagent is True


def test_antigravity_cli_desktop_truncation_recovery_and_subagent_db(tmp_path: Path) -> None:
    brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"
    conv_id = "33333333-3333-3333-3333-333333333333"
    logs_dir = brain / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)

    # Create conversation_summaries.db
    db_path = brain / "conversation_summaries.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, nesting_depth INTEGER, parent_conversation_id TEXT, workspace_uris TEXT, title TEXT)"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, 0, '', ?, 'Main CLI')",
            (conv_id, json.dumps(["file:///D:/Work/Coding/walk-voice-bridge"])),
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, 1, ?, ?, 'Subagent')",
            ("sub-conv-1", conv_id, json.dumps(["file:///D:/Work/Coding/walk-voice-bridge"])),
        )

    full_text = "Full untruncated answer:\n" + ("Detail line\n" * 80)
    compact_lines = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Explain architecture"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Calling tool", "tool_calls": [{"name": "read_file"}]},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "thinking": "hidden", "content": "Full untruncated...", "truncated_fields": ["content"]},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Missing full...", "truncated_fields": ["content"]},
    ]
    (logs_dir / "transcript.jsonl").write_text("\n".join(json.dumps(x) for x in compact_lines) + "\n", encoding="utf-8")
    (logs_dir / "transcript_full.jsonl").write_text(
        json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": full_text}) + "\n",
        encoding="utf-8",
    )

    res = AntigravityTranscriptReader().read_file(logs_dir / "transcript.jsonl")
    assert res.provider == "antigravity-cli"
    assert res.is_subagent is False
    assert res.cwd == "D:/Work/Coding/walk-voice-bridge"
    assistant = [m for m in res.messages if m.role == "assistant"]
    assert len(assistant) == 2
    assert assistant[0].source_message_id == "agy:step:2"
    assert assistant[0].markdown_text == full_text.strip()
    assert assistant[0].truncated is False
    # Step 3 had no entry in transcript_full.jsonl -> preserves available text and marks truncated=True
    assert assistant[1].source_message_id == "agy:step:3"
    assert assistant[1].markdown_text == "Missing full..."
    assert assistant[1].truncated is True

    # Subagent conversation
    sub_logs = brain / "sub-conv-1" / ".system_generated" / "logs"
    sub_logs.mkdir(parents=True)
    (sub_logs / "transcript.jsonl").write_text(
        json.dumps({"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Sub answer"}) + "\n",
        encoding="utf-8",
    )
    sub_res = AntigravityTranscriptReader().read_file(sub_logs / "transcript.jsonl")
    assert sub_res.is_subagent is True


def test_large_file_incremental_append_performance(tmp_path: Path) -> None:
    log = tmp_path / "large-codex.jsonl"
    # Build ~5 MB synthetic JSONL file
    padding = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "blob": "x" * 950}}) + "\n"
    with log.open("wb") as fh:
        fh.write(padding.encode("utf-8") * 5000)

    initial_size = log.stat().st_size
    assert initial_size > 4_500_000

    # Append a single small final answer
    new_line = json.dumps(
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "perf-1", "last_agent_message": "Fast incremental read."}}
    ) + "\n"
    with log.open("ab") as fh:
        fh.write(new_line.encode("utf-8"))

    t0 = time.perf_counter()
    res = CodexTranscriptReader().read_file(log, byte_offset=initial_size)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(res.messages) == 1
    assert res.messages[0].markdown_text == "Fast incremental read."
    assert res.byte_offset == log.stat().st_size
    assert elapsed_ms < 100.0


def test_large_file_fingerprinted_incremental_append_performance(tmp_path: Path) -> None:
    log = tmp_path / "large-fingerprinted.jsonl"
    padding = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "blob": "x" * 950}}) + "\n"
    with log.open("wb") as fh:
        fh.write(padding.encode("utf-8") * 5000)

    r1 = read_incremental_jsonl(log, byte_offset=0)
    assert r1.end_offset > 4_500_000

    new_line = json.dumps(
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "perf-2", "last_agent_message": "Fast fingerprinted read."}}
    ) + "\n"
    with log.open("ab") as fh:
        fh.write(new_line.encode("utf-8"))

    t0 = time.perf_counter()
    r2 = read_incremental_jsonl(
        log,
        byte_offset=r1.end_offset,
        prev_file_size=r1.file_size,
        prev_generation=r1.generation,
        prev_file_id=r1.file_id,
        prev_prefix_sha256=r1.prefix_sha256,
        prev_tail_sha256=r1.tail_sha256,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert r2.was_replaced is False
    assert r2.generation == 1
    assert len(r2.records) == 1
    assert elapsed_ms < 100.0


def test_migration_001_to_002_preserves_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_001.db"
    sql_001 = (MIGRATIONS_DIR / "001_initial.sql").read_text(encoding="utf-8")
    with sqlite3.connect(db_path) as conn:
        conn.executescript(sql_001)
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (1, '2026-12-26T00:00:00Z')")
        conn.execute(
            "INSERT INTO sessions (id, provider, external_session_id, source, project, cwd, title, is_subagent, created_at, updated_at, meta_json) "
            "VALUES ('s1', 'codex', 'ext-1', 'discovered', 'proj', '/proj', 'Existing', 0, '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z', '{}')"
        )
        conn.execute(
            "INSERT INTO messages (id, seq, session_id, role, source_message_id, markdown_text, speech_text, created_at) "
            "VALUES ('m1', 1, 's1', 'assistant', 'codex:turn:t0', 'Preserved answer', 'Preserved answer', '2026-12-26T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO source_cursors (source_path, session_id, provider, byte_offset, file_size, mtime_ns, last_source_id, updated_at) "
            "VALUES ('/tmp/rollout.jsonl', 's1', 'codex', 420, 420, 999, 'codex:turn:t0', '2026-12-26T00:00:00Z')"
        )

    db = WalkDatabase(db_path)
    assert {1, 2, 3}.issubset(set(db.get_applied_migrations()))
    sess = db.get_session("s1")
    assert sess is not None and sess["title"] == "Existing"
    msgs = db.list_messages("s1")
    assert len(msgs) == 1 and msgs[0]["markdown_text"] == "Preserved answer"
    cursor = db.get_source_cursor("/tmp/rollout.jsonl")
    assert cursor is not None
    assert cursor["byte_offset"] == 420
    assert cursor["generation"] == 1
    assert cursor["file_id"] == ""
    assert cursor["prefix_sha256"] == ""
    assert cursor["tail_sha256"] == ""
    assert cursor["parser_state"] == {}


def test_generation_guard_rejects_stale_scan_with_identical_offset(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", external_session_id="ext-gen", cwd=str(tmp_path))
    src = str(tmp_path / "rollout.jsonl")

    # Gen 1 at offset 200
    c1 = commit_incremental_ingestion(
        db,
        source_path=src,
        session_id=sess["id"],
        provider="codex",
        messages=[{"role": "assistant", "markdown_text": "Gen 1", "source_message_id": "codex:turn:g1"}],
        expected_prev_offset=0,
        byte_offset=200,
        file_size=200,
        mtime_ns=100,
        generation=1,
        expected_generation=1,
    )
    assert c1.stale_skipped is False

    # Replacement commits Gen 2 at the exact same offset 200
    c2 = commit_incremental_ingestion(
        db,
        source_path=src,
        session_id=sess["id"],
        provider="codex",
        messages=[{"role": "assistant", "markdown_text": "Gen 2", "source_message_id": "codex:turn:g2"}],
        expected_prev_offset=200,
        byte_offset=200,
        file_size=200,
        mtime_ns=200,
        was_truncated=True,
        generation=2,
        expected_generation=1,
    )
    assert c2.stale_skipped is False

    # Stale scan from Gen 1 (even with identical byte_offset=200) MUST be rejected
    c_stale = commit_incremental_ingestion(
        db,
        source_path=src,
        session_id=sess["id"],
        provider="codex",
        messages=[{"role": "assistant", "markdown_text": "Stale Gen 1", "source_message_id": "codex:turn:stale"}],
        expected_prev_offset=200,
        byte_offset=200,
        file_size=200,
        mtime_ns=150,
        generation=2,
        expected_generation=1,
    )
    assert c_stale.stale_skipped is True
    assert c_stale.inserted == []
    cursor = db.get_source_cursor(src)
    assert cursor is not None and cursor["generation"] == 2
    assert db.count_messages(sess["id"]) == 2


def test_incremental_replacement_detection_and_timestamp_only_stability(tmp_path: Path) -> None:
    log = tmp_path / "replace.jsonl"
    initial = (json.dumps({"n": 1, "pad": "A" * 600}) + "\n").encode("utf-8")
    log.write_bytes(initial)

    r1 = read_incremental_jsonl(log, byte_offset=0)
    assert r1.generation == 1
    assert r1.was_replaced is False

    # Metadata-only timestamp change must NOT trigger replacement
    os.utime(log, ns=(r1.mtime_ns + 5_000_000_000, r1.mtime_ns + 5_000_000_000))
    r_utime = read_incremental_jsonl(
        log,
        byte_offset=r1.end_offset,
        prev_file_size=r1.file_size,
        prev_generation=r1.generation,
        prev_file_id=r1.file_id,
        prev_prefix_sha256=r1.prefix_sha256,
        prev_tail_sha256=r1.tail_sha256,
    )
    assert r_utime.was_replaced is False
    assert r_utime.generation == 1
    assert r_utime.records == []

    # Same-size atomic Path.replace() MUST trigger replacement
    same_size = (json.dumps({"n": 2, "pad": "B" * 600}) + "\n").encode("utf-8")
    assert len(same_size) == len(initial)
    tmp_file = tmp_path / "replace.tmp"
    tmp_file.write_bytes(same_size)
    tmp_file.replace(log)

    r2 = read_incremental_jsonl(
        log,
        byte_offset=r1.end_offset,
        prev_file_size=r1.file_size,
        prev_generation=r1.generation,
        prev_file_id=r1.file_id,
        prev_prefix_sha256=r1.prefix_sha256,
        prev_tail_sha256=r1.tail_sha256,
    )
    assert r2.was_replaced is True
    assert r2.was_truncated is True
    assert r2.generation == 2
    assert r2.start_offset == 0
    assert [r.data["n"] for r in r2.records] == [2]

    # In-place rewrite + regrowth (same file, different tail/prefix)
    regrown = (json.dumps({"n": 3, "pad": "C" * 700}) + "\n").encode("utf-8")
    log.write_bytes(regrown)
    r3 = read_incremental_jsonl(
        log,
        byte_offset=r2.end_offset,
        prev_file_size=r2.file_size,
        prev_generation=r2.generation,
        prev_file_id=r2.file_id,
        prev_prefix_sha256=r2.prefix_sha256,
        prev_tail_sha256=r2.tail_sha256,
    )
    assert r3.was_replaced is True
    assert r3.generation == 3
    assert [r.data["n"] for r in r3.records] == [3]


def test_codex_same_scan_collapse_and_known_turn_context(tmp_path: Path) -> None:
    codex_file = tmp_path / "rollout-same-scan.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": "44444444-4444-4444-4444-444444444444", "cwd": str(tmp_path)}},
        # Case 1: agent_message (no turn_id) + task_complete (turn_id=t1) in SAME scan -> 1 canonical message
        {"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "Draft answer"}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Final canonical answer"}},
        # Case 2: turn_context sets active_turn_id=t2 before agent_message without turn_id -> directly codex:turn:t2
        {"type": "turn_context", "payload": {"turn_id": "t2"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "Direct turn 2"}},
    ]
    codex_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    res = CodexTranscriptReader().read_file(codex_file)
    assistant = [m for m in res.messages if m.role == "assistant"]
    assert len(assistant) == 2
    assert assistant[0].source_message_id == "codex:turn:t1"
    assert assistant[0].markdown_text == "Final canonical answer"
    assert assistant[0].is_authoritative is True
    assert assistant[1].source_message_id == "codex:turn:t2"
    assert assistant[1].markdown_text == "Direct turn 2"
    assert assistant[1].is_authoritative is False


def test_codex_authoritative_flag_and_shorter_canonical_override(tmp_path: Path) -> None:
    codex_file = tmp_path / "rollout-auth.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": "55555555-5555-5555-5555-555555555555", "cwd": str(tmp_path)}},
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t3"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "Much longer provisional draft answer."}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t3", "last_agent_message": "Short canonical."}},
        # Trailing provisional for same turn must NOT overwrite authoritative task_complete
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "turn_id": "t3", "content": [{"type": "output_text", "text": "Stale trailing provisional answer."}]}},
    ]
    codex_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    res = CodexTranscriptReader().read_file(codex_file)
    assistant = [m for m in res.messages if m.role == "assistant"]
    assert len(assistant) == 1
    assert assistant[0].source_message_id == "codex:turn:t3"
    assert assistant[0].markdown_text == "Short canonical."
    assert assistant[0].is_authoritative is True
    assert assistant[0].to_db_message()["is_authoritative"] is True


def test_codex_user_message_and_item_completed_deduplication_with_byte_offset(tmp_path: Path) -> None:
    codex_file = tmp_path / "rollout-user-dedupe.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": "66666666-6666-6666-6666-666666666666", "cwd": str(tmp_path)}},
        # Three representations for the same user prompt in one turn:
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Check playback queue"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Check playback queue"}]}},
        {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "tu-1", "item": {"type": "UserMessage", "id": "u-1", "content": [{"type": "text", "text": "Check playback queue"}]}}},
        # Injected internal context must still be filtered
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions"}]}},
    ]
    codex_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    res = CodexTranscriptReader().read_file(codex_file)
    users = [m for m in res.messages if m.role == "user"]
    assert len(users) == 1
    assert users[0].source_message_id == "codex:user:turn:tu-1"
    assert users[0].markdown_text == "Check playback queue"
    assert users[0].provenance["turn_id"] == "tu-1"
    assert users[0].provenance["source_path"] == str(codex_file)
    assert isinstance(users[0].provenance["byte_offset"], int) and users[0].provenance["byte_offset"] > 0
