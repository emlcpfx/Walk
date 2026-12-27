"""Offline tests for independent read/listen state, playback queue, outbox, cursors, and live_bindings."""

from __future__ import annotations

from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.database import WalkDatabase
from walk_bridge.session_store import SessionStore


def test_read_and_listen_states_are_independent(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", title="Independent State")

    msg_read_only = db.append_message(session_id=sess["id"], role="assistant", markdown_text="Visual only")
    msg_listen_only = db.append_message(session_id=sess["id"], role="assistant", markdown_text="Audio only")
    assert msg_read_only is not None and msg_listen_only is not None

    # Reading must NOT mark listened.
    read_updated = db.mark_message_read(msg_read_only["id"], read_at="2026-12-26T12:00:00+00:00")
    assert read_updated is not None
    assert read_updated["read_at"] == "2026-12-26T12:00:00+00:00"
    assert read_updated["listened_at"] is None
    assert read_updated["playback_offset_sec"] == 0.0

    # Listening must NOT mark read.
    listened_updated = db.mark_message_listened(
        msg_listen_only["id"],
        listened_at="2026-12-26T12:05:00+00:00",
        offset_sec=14.25,
    )
    assert listened_updated is not None
    assert listened_updated["listened_at"] == "2026-12-26T12:05:00+00:00"
    assert listened_updated["playback_offset_sec"] == 14.25
    assert listened_updated["read_at"] is None


def test_playback_progress_and_queue_order_survive_restart_without_changing_selection(tmp_path: Path) -> None:
    db_path = tmp_path / "walk.db"
    db1 = WalkDatabase(db_path)
    s1 = db1.create_session(provider="claude", title="Selected Session")
    s2 = db1.create_session(provider="codex", title="Playback Session")
    db1.set_preference("selected_session_id", s1["id"])

    m1 = db1.append_message(session_id=s2["id"], role="assistant", markdown_text="First clip")
    m2 = db1.append_message(session_id=s2["id"], role="assistant", markdown_text="Second clip")
    m3 = db1.append_message(session_id=s2["id"], role="assistant", markdown_text="Third clip")
    assert m1 is not None and m2 is not None and m3 is not None

    db1.enqueue_playback(m1["id"], position=1, state="completed", segment_index=2, offset_sec=18.0)
    db1.enqueue_playback(m2["id"], position=2, state="playing", segment_index=1, offset_sec=7.5)
    db1.enqueue_playback(m3["id"], position=3, state="queued", segment_index=0, offset_sec=0.0)

    db1.update_playback_progress(
        m2["id"],
        offset_sec=11.25,
        segment_index=2,
        state="paused",
        listened_at="2026-12-26T13:00:00+00:00",
    )
    del db1

    db2 = WalkDatabase(db_path)
    assert db2.get_preference("selected_session_id") == s1["id"]

    queue = db2.list_playback_queue()
    assert [item["message_id"] for item in queue] == [m1["id"], m2["id"], m3["id"]]
    assert [item["position"] for item in queue] == [1, 2, 3]

    m2_q = db2.get_playback_item(m2["id"])
    assert m2_q is not None
    assert m2_q["state"] == "paused"
    assert m2_q["segment_index"] == 2
    assert m2_q["offset_sec"] == 11.25

    m2_msg = db2.get_message(m2["id"])
    assert m2_msg is not None
    assert m2_msg["playback_offset_sec"] == 11.25
    assert m2_msg["listened_at"] == "2026-12-26T13:00:00+00:00"
    assert m2_msg["read_at"] is None


def test_outbox_request_id_idempotency_and_conflict_rejection(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    s1 = db.create_session(provider="codex", title="Outbox 1")
    s2 = db.create_session(provider="codex", title="Outbox 2")

    item1 = db.create_outbox_item(
        request_id="req-abc",
        session_id=s1["id"],
        pane_id="%1",
        prompt_text="Run tests",
        status="queued",
        lpm_queue_id="q-1",
    )
    item1_repeat = db.create_outbox_item(
        request_id="req-abc",
        session_id=s1["id"],
        pane_id="%1",
        prompt_text="Run tests",
    )
    assert item1_repeat["request_id"] == item1["request_id"]
    assert len(db.list_outbox(s1["id"])) == 1

    # Conflicting reuse with different prompt_text, pane_id, or session_id must fail.
    with pytest.raises(ValueError, match="Conflicting reuse"):
        db.create_outbox_item(request_id="req-abc", session_id=s1["id"], pane_id="%1", prompt_text="Different prompt")
    with pytest.raises(ValueError, match="Conflicting reuse"):
        db.create_outbox_item(request_id="req-abc", session_id=s1["id"], pane_id="%2", prompt_text="Run tests")
    with pytest.raises(ValueError, match="Conflicting reuse"):
        db.create_outbox_item(request_id="req-abc", session_id=s2["id"], pane_id="%1", prompt_text="Run tests")

    confirmed = db.update_outbox_status("req-abc", status="confirmed")
    assert confirmed is not None
    assert confirmed["status"] == "confirmed"
    assert confirmed["confirmed_at"] is not None


def test_atomic_cursor_and_message_persistence_and_rollback(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="claude", title="Cursor Ingestion")
    source_path = "/synthetic/claude/session.jsonl"

    inserted = db.ingest_messages_and_advance_cursor(
        source_path=source_path,
        session_id=sess["id"],
        provider="claude",
        messages=[
            {"role": "user", "markdown_text": "Hello", "source_message_id": "src-1"},
            {"role": "assistant", "markdown_text": "World", "source_message_id": "src-2"},
        ],
        byte_offset=256,
        file_size=256,
        mtime_ns=123456789,
        last_source_id="src-2",
    )
    assert len(inserted) == 2
    cursor = db.get_source_cursor(source_path)
    assert cursor is not None
    assert cursor["byte_offset"] == 256
    assert cursor["last_source_id"] == "src-2"

    # Simulated failure on second message must roll back the first message AND cursor advance.
    with pytest.raises(ValueError, match="Invalid message role"):
        db.ingest_messages_and_advance_cursor(
            source_path=source_path,
            session_id=sess["id"],
            provider="claude",
            messages=[
                {"role": "user", "markdown_text": "Partial", "source_message_id": "src-3"},
                {"role": "invalid-role", "markdown_text": "Boom", "source_message_id": "src-4"},
            ],
            byte_offset=512,
            file_size=512,
            mtime_ns=223456789,
            last_source_id="src-4",
        )

    assert db.count_messages(sess["id"]) == 2
    cursor_after = db.get_source_cursor(source_path)
    assert cursor_after is not None
    assert cursor_after["byte_offset"] == 256
    assert cursor_after["last_source_id"] == "src-2"


def test_stored_live_bindings_do_not_establish_liveness_after_restart(isolated_config: BridgeConfig) -> None:
    store1 = SessionStore(isolated_config)
    sess = store1.create_session(backend="codex", title="Liveness Check")
    store1.db.upsert_live_binding(
        session_id=sess.id,
        pane_id="%99",
        history_key="hist-99",
        project="demo-project",
        binding_source="lpm",
        state="live",
        verified_at="2026-12-26T10:00:00+00:00",
    )
    del store1

    store2 = SessionStore(isolated_config)
    persisted_binding = store2.db.get_live_binding(sess.id)
    assert persisted_binding is not None
    assert persisted_binding["state"] == "live"

    # SessionStore does not expose live_bindings as live session state on restart.
    reloaded = store2.get(sess.id)
    assert reloaded is not None
    assert "live" not in reloaded.meta
    unified = store2.list_unified_sessions()
    entry = next(u for u in unified if u["id"] == sess.id)
    assert "live_state" not in entry
    assert "pane_id" not in entry
