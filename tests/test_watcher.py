"""Offline synthetic tests for SessionWatcher incremental ingestion (Task 1.3)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.session_store import SessionStore
from walk_bridge.watcher import SessionWatcher

from conftest import FakeTTS


def test_watcher_silent_historical_import_and_untruncated_new_answer(
    isolated_config: BridgeConfig,
) -> None:
    codex_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_uuid}.jsonl"
    codex_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": codex_uuid, "cwd": str(isolated_config.default_cwd), "source": "vscode"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "t0", "item": {"type": "UserMessage", "id": "u0", "content": [{"type": "text", "text": "Old prompt"}]}}}),
                json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t0", "last_agent_message": "Old historical answer."}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    active = store.create_session(backend="claude", title="Active Session")
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # First discovery: silent historical import
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0
    assert fake_tts.calls == []
    assert store.active_session_id == active.id

    sessions = [s for s in store.list_bridge_sessions() if s.external_session_id == codex_uuid]
    assert len(sessions) == 1
    hist_msgs = store.get_messages(sessions[0].id)
    assert len(hist_msgs) == 2
    assert all(m["read_at"] is not None and m["listened_at"] is not None for m in hist_msgs)

    # Append a >1000-char Markdown answer -> persisted untruncated, unread/unheard, and announced
    long_reply = "## Summary\n\n" + ("Detailed markdown line with `code`.\n" * 40)
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": long_reply}})
            + "\n"
        )

    asyncio.run(watcher._scan_once())
    events = watcher.get_events_since(0)
    assert len(events) == 1
    assert events[0]["reply_text"] == long_reply.strip()
    assert len(events[0]["spoken_text"]) <= 525
    assert store.active_session_id == active.id

    all_msgs = store.get_messages(sessions[0].id)
    assert len(all_msgs) == 3
    newest = all_msgs[-1]
    assert newest["markdown_text"] == long_reply.strip()
    assert len(newest["markdown_text"]) > 1000
    assert newest["read_at"] is None
    assert newest["listened_at"] is None


def test_watcher_filters_subagents_and_persists_on_tts_failure(
    isolated_config: BridgeConfig,
) -> None:
    # 1. Codex subagent (discovered on Scan 1, then appends task_complete before Scan 2)
    sub_codex = isolated_config.codex_sessions_dir / "rollout-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.jsonl"
    sub_codex.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "cwd": str(isolated_config.default_cwd), "source": {"subagent": {}}}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Subagent output"}})
        + "\n",
        encoding="utf-8",
    )

    # 2. Claude subagent
    claude_sub = isolated_config.claude_projects_dir / "proj" / "sess-1" / "subagents" / "agent-1.jsonl"
    claude_sub.parent.mkdir(parents=True)
    claude_sub.write_text(
        json.dumps({"type": "assistant", "isSidechain": True, "sessionId": "agent-1", "message": {"id": "m1", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Sub"}]}})
        + "\n",
        encoding="utf-8",
    )

    # 3. Main Claude session
    main_claude = isolated_config.claude_projects_dir / "proj" / "cccccccc-cccc-cccc-cccc-cccccccccccc.jsonl"
    main_claude.write_text(
        json.dumps({"type": "user", "uuid": "u1", "sessionId": "cccccccc-cccc-cccc-cccc-cccccccccccc", "isSidechain": False, "cwd": str(isolated_config.default_cwd), "message": {"role": "user", "content": "Hi"}})
        + "\n",
        encoding="utf-8",
    )

    class FailingTTS(FakeTTS):
        def synthesize_mp3(self, text: str) -> Path:
            raise RuntimeError("kokoro timeout")

    store = SessionStore(isolated_config)
    failing_tts = FailingTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, failing_tts)  # type: ignore[arg-type]

    asyncio.run(watcher._scan_once())
    assert [s.external_session_id for s in store.list_bridge_sessions()] == ["cccccccc-cccc-cccc-cccc-cccccccccccc"]

    # Append new Claude answer while TTS fails -> message still persisted and event emitted with empty audio_url
    with main_claude.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "assistant", "uuid": "a1", "sessionId": "cccccccc-cccc-cccc-cccc-cccccccccccc", "isSidechain": False, "message": {"id": "m-main", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Saved despite TTS error."}]}})
            + "\n"
        )
    asyncio.run(watcher._scan_once())
    events = watcher.get_events_since(0)
    assert len(events) == 1
    assert events[0]["reply_text"] == "Saved despite TTS error."
    assert events[0]["audio_url"] == ""
    sess = store.db.get_session_by_external("claude", "cccccccc-cccc-cccc-cccc-cccccccccccc")
    assert sess is not None
    msgs = store.get_messages(sess["id"])
    assert msgs[-1]["markdown_text"] == "Saved despite TTS error."


def test_watcher_simultaneous_providers_and_restart_recovery(
    isolated_config: BridgeConfig,
) -> None:
    codex_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    claude_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    agy_id = "ffffffff-ffff-ffff-ffff-ffffffffffff"

    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_id}.jsonl"
    codex_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": codex_id, "cwd": str(isolated_config.default_cwd), "source": "vscode"}}) + "\n",
        encoding="utf-8",
    )
    claude_proj = isolated_config.claude_projects_dir / "proj"
    claude_proj.mkdir(parents=True)
    claude_file = claude_proj / f"{claude_id}.jsonl"
    claude_file.write_text(
        json.dumps({"type": "user", "uuid": "u0", "sessionId": claude_id, "isSidechain": False, "cwd": str(isolated_config.default_cwd), "message": {"role": "user", "content": "Start"}}) + "\n",
        encoding="utf-8",
    )
    agy_logs = isolated_config.antigravity_cli_brain_dir / agy_id / ".system_generated" / "logs"
    agy_logs.mkdir(parents=True)
    agy_file = agy_logs / "transcript.jsonl"
    agy_file.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Go"}) + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    active = store.create_session(backend="codex", title="Pinned")
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # Seed cursors
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0

    # All 3 answer simultaneously
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Codex reply"}}) + "\n")
    with claude_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "uuid": "a1", "sessionId": claude_id, "isSidechain": False, "message": {"id": "m1", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Claude reply"}]}}) + "\n")
    with agy_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Agy reply"}) + "\n")

    asyncio.run(watcher._scan_once())
    events = watcher.get_events_since(0)
    assert len(events) == 3
    assert {e["reply_text"] for e in events} == {"Codex reply", "Claude reply", "Agy reply"}
    assert store.active_session_id == active.id

    # Simulate Walk restart while Codex writes another answer
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2", "last_agent_message": "Codex reply"}}) + "\n")

    restarted_store = SessionStore(isolated_config)
    restarted_watcher = SessionWatcher(isolated_config, restarted_store, fake_tts)  # type: ignore[arg-type]
    asyncio.run(restarted_watcher._scan_once())

    restarted_events = restarted_watcher.get_events_since(0)
    assert len(restarted_events) == 1
    assert restarted_events[0]["reply_text"] == "Codex reply"
    codex_sess = restarted_store.db.get_session_by_external("codex", codex_id)
    assert codex_sess is not None
    assert restarted_store.db.count_messages(codex_sess["id"]) == 2


def test_watcher_codex_subagent_incremental_append_stays_filtered(
    isolated_config: BridgeConfig,
) -> None:
    sub_id = "12121212-1212-1212-1212-121212121212"
    sub_file = isolated_config.codex_sessions_dir / f"rollout-{sub_id}.jsonl"
    sub_file.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": sub_id,
                    "cwd": str(isolated_config.default_cwd),
                    "source": {"subagent": {"thread_spawn": {}}},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # Scan 1: identifies subagent and commits cursor with session_id=None
    asyncio.run(watcher._scan_once())
    assert store.list_bridge_sessions() == []
    assert watcher.latest_event_id() == 0
    assert fake_tts.calls == []

    # Append a new task_complete line without session_meta before Scan 2
    with sub_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "sub-turn-2",
                        "last_agent_message": "Subagent follow-up must stay filtered.",
                    },
                }
            )
            + "\n"
        )

    asyncio.run(watcher._scan_once())
    assert store.list_bridge_sessions() == []
    assert watcher.latest_event_id() == 0
    assert fake_tts.calls == []


def test_watcher_codex_provisional_reconciliation_across_scans_and_restart(
    isolated_config: BridgeConfig,
) -> None:
    codex_id = "13131313-1313-1313-1313-131313131313"
    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_id}.jsonl"
    codex_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": codex_id, "cwd": str(isolated_config.default_cwd), "source": "vscode"}}) + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # Scan 1: seed cursor
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0

    # Scan 2: agent_message (phase=final_answer, no turn_id) -> 1 DB row (codex:prov:...) + 1 event
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "Provisional draft"}}) + "\n"
        )
    asyncio.run(watcher._scan_once())
    events = watcher.get_events_since(0)
    assert len(events) == 1
    assert events[0]["reply_text"] == "Provisional draft"
    sess = store.db.get_session_by_external("codex", codex_id)
    assert sess is not None
    msgs_after_scan2 = store.get_messages(sess["id"])
    assert len(msgs_after_scan2) == 1
    assert msgs_after_scan2[0]["source_message_id"].startswith("codex:prov:")
    orig_msg_id = msgs_after_scan2[0]["id"]

    # Full Walk restart before Scan 3
    restarted_store = SessionStore(isolated_config)
    restarted_watcher = SessionWatcher(isolated_config, restarted_store, fake_tts)  # type: ignore[arg-type]

    # Scan 3: task_complete (turn_id="t1") with longer/corrected text -> upgrades in-place, 0 new events!
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Canonical corrected final answer."}}) + "\n"
        )
    asyncio.run(restarted_watcher._scan_once())
    assert restarted_watcher.latest_event_id() == 0
    msgs_after_scan3 = restarted_store.get_messages(sess["id"])
    assert len(msgs_after_scan3) == 1
    assert msgs_after_scan3[0]["id"] == orig_msg_id
    assert msgs_after_scan3[0]["source_message_id"] == "codex:turn:t1"
    assert msgs_after_scan3[0]["markdown_text"] == "Canonical corrected final answer."

    # Also verify item_completed (no turn_id) + task_complete (turn_id="t2") across scans
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "id": "i2", "phase": "final_answer", "content": [{"type": "text", "text": "Item draft"}]}}}) + "\n"
        )
    asyncio.run(restarted_watcher._scan_once())
    assert len(restarted_watcher.get_events_since(0)) == 1
    assert restarted_store.db.count_messages(sess["id"]) == 2

    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2", "last_agent_message": "Item draft"}}) + "\n"
        )
    asyncio.run(restarted_watcher._scan_once())
    assert len(restarted_watcher.get_events_since(0)) == 1
    msgs_final = restarted_store.get_messages(sess["id"])
    assert len(msgs_final) == 2
    assert msgs_final[1]["source_message_id"] == "codex:turn:t2"


def test_watcher_codex_identical_turns_interleaved_and_legacy_and_historical_partial(
    isolated_config: BridgeConfig,
) -> None:
    id_a = "14141414-1414-1414-1414-141414141414"
    id_b = "15151515-1515-1515-1515-151515151515"
    file_a = isolated_config.codex_sessions_dir / f"rollout-{id_a}.jsonl"
    file_b = isolated_config.codex_sessions_dir / f"rollout-{id_b}.jsonl"

    # Historical import on file_a ends with a partial turn (agent_message without task_complete)
    file_a.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "payload": {"id": id_a, "cwd": str(isolated_config.default_cwd)}}),
            json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "Historical partial"}}),
        ]) + "\n",
        encoding="utf-8",
    )
    file_b.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": id_b, "cwd": str(isolated_config.default_cwd)}}) + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # Scan 1: silent historical import
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0

    # Scan 2: task_complete finishes historical partial on file_a -> 0 events, reconciled in-place!
    with file_a.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "hist-1", "last_agent_message": "Historical partial"}}) + "\n")
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0
    sess_a = store.db.get_session_by_external("codex", id_a)
    assert sess_a is not None
    assert store.get_messages(sess_a["id"])[0]["source_message_id"] == "codex:turn:hist-1"

    # Scan 3: legacy final response lacking task_complete on file_a + identical text on file_b -> BOTH emitted!
    with file_a.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "reply A"}}) + "\n")
    with file_b.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "reply A"}}) + "\n")
    asyncio.run(watcher._scan_once())
    assert len(watcher.get_events_since(0)) == 2

    # Scan 4: New turn on file_a (UserMessage clears pending_provisional) with identical "reply A" -> 3rd event!
    with file_a.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "id": "u2", "content": [{"type": "text", "text": "Again"}]}}}) + "\n")
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "reply A"}}) + "\n")
    asyncio.run(watcher._scan_once())
    assert len(watcher.get_events_since(0)) == 3
    assert store.db.count_messages(sess_a["id"]) == 4  # hist-1, reply A, user Again, reply A


def test_watcher_claude_cross_scan_multiblock_survives_restart(
    isolated_config: BridgeConfig,
) -> None:
    claude_id = "16161616-1616-1616-1616-161616161616"
    proj_dir = isolated_config.claude_projects_dir / "proj"
    proj_dir.mkdir(parents=True)
    claude_file = proj_dir / f"{claude_id}.jsonl"
    claude_file.write_text(
        json.dumps({"type": "user", "uuid": "u0", "sessionId": claude_id, "isSidechain": False, "cwd": str(isolated_config.default_cwd), "message": {"role": "user", "content": "Go"}}) + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]
    asyncio.run(watcher._scan_once())

    # Scan 2: Part 1 of streaming message.id (stop_reason=None)
    with claude_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "uuid": "a1", "sessionId": claude_id, "isSidechain": False, "message": {"id": "msg_split", "stop_reason": None, "content": [{"type": "text", "text": "Part 1."}]}}) + "\n")
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0

    # Full restart!
    restarted_store = SessionStore(isolated_config)
    restarted_watcher = SessionWatcher(isolated_config, restarted_store, fake_tts)  # type: ignore[arg-type]

    # Scan 3: Part 2 with stop_reason=end_turn -> full "Part 1.\nPart 2." persisted and emitted!
    with claude_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "uuid": "a2", "sessionId": claude_id, "isSidechain": False, "message": {"id": "msg_split", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Part 2."}]}}) + "\n")
    asyncio.run(restarted_watcher._scan_once())
    events = restarted_watcher.get_events_since(0)
    assert len(events) == 1
    assert events[0]["reply_text"] == "Part 1.\nPart 2."


def test_watcher_atomic_replacements_and_identity_change(
    isolated_config: BridgeConfig,
) -> None:
    codex_id = "17171717-1717-1717-1717-171717171717"
    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_id}.jsonl"
    base_line = json.dumps({"type": "session_meta", "payload": {"id": codex_id, "cwd": str(isolated_config.default_cwd)}}) + "\n"
    msg1 = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Answer AAAA"}}) + "\n"
    codex_file.write_text(base_line + msg1, encoding="utf-8")

    store = SessionStore(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # Scan 1: historical import
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0

    # 1. Identical-content Path.replace() -> generation increments, 0 duplicate rows/events
    tmp_f = isolated_config.codex_sessions_dir / "tmp.jsonl"
    tmp_f.write_text(base_line + msg1, encoding="utf-8")
    tmp_f.replace(codex_file)
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0
    cursor = store.db.get_source_cursor(str(codex_file))
    assert cursor is not None and cursor["generation"] == 2

    # 2. Same-size atomic Path.replace() with new answer -> detected & emitted!
    msg2_same = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2", "last_agent_message": "Answer BBBB"}}) + "\n"
    assert len(msg2_same) == len(msg1)
    tmp_f.write_text(base_line + msg2_same, encoding="utf-8")
    tmp_f.replace(codex_file)
    asyncio.run(watcher._scan_once())
    events = watcher.get_events_since(0)
    assert len(events) == 1
    assert events[0]["reply_text"] == "Answer BBBB"
    assert store.db.get_source_cursor(str(codex_file))["generation"] == 3  # type: ignore[index]

    # 3. Larger atomic Path.replace() after restart
    restarted_store = SessionStore(isolated_config)
    restarted_watcher = SessionWatcher(isolated_config, restarted_store, fake_tts)  # type: ignore[arg-type]
    msg3_large = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t3", "last_agent_message": "Answer CCCCCCCCCCCCCCCCCCCCC"}}) + "\n"
    tmp_f.write_text(base_line + msg3_large, encoding="utf-8")
    tmp_f.replace(codex_file)
    asyncio.run(restarted_watcher._scan_once())
    assert len(restarted_watcher.get_events_since(0)) == 1
    assert restarted_watcher.get_events_since(0)[0]["reply_text"] == "Answer CCCCCCCCCCCCCCCCCCCCC"
    assert restarted_store.db.get_source_cursor(str(codex_file))["generation"] == 4  # type: ignore[index]

    # 4. Smaller atomic Path.replace()
    msg4_small = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t4", "last_agent_message": "OK"}}) + "\n"
    tmp_f.write_text(base_line + msg4_small, encoding="utf-8")
    tmp_f.replace(codex_file)
    asyncio.run(restarted_watcher._scan_once())
    assert len(restarted_watcher.get_events_since(0)) == 2
    assert restarted_watcher.get_events_since(0)[1]["reply_text"] == "OK"

    # 5. Replacement with DIFFERENT external_session_id -> preserves old session history, creates new session!
    old_sess = restarted_store.db.get_session_by_external("codex", codex_id)
    assert old_sess is not None
    old_count = restarted_store.db.count_messages(old_sess["id"])
    assert old_count == 4

    new_ext_id = "18181818-1818-1818-1818-181818181818"
    new_meta = json.dumps({"type": "session_meta", "payload": {"id": new_ext_id, "cwd": str(isolated_config.default_cwd)}}) + "\n"
    new_msg = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "n1", "last_agent_message": "New conversation answer"}}) + "\n"
    tmp_f.write_text(new_meta + new_msg, encoding="utf-8")
    tmp_f.replace(codex_file)
    asyncio.run(restarted_watcher._scan_once())

    assert restarted_store.db.count_messages(old_sess["id"]) == old_count
    new_sess = restarted_store.db.get_session_by_external("codex", new_ext_id)
    assert new_sess is not None and new_sess["id"] != old_sess["id"]
    new_msgs = restarted_store.get_messages(new_sess["id"])
    assert [m["markdown_text"] for m in new_msgs] == ["New conversation answer"]
    assert restarted_watcher.get_events_since(0)[-1]["session_id"] == new_sess["id"]


def test_watcher_astra_codex_turn_t3_canonical_upgrade_and_shorter_override(
    isolated_config: BridgeConfig,
) -> None:
    """Astra repro: task_started(t3) -> agent_message(short) -> task_complete(t3, updated)."""
    for with_restart in (False, True):
        sub_dir = isolated_config.codex_sessions_dir / f"case_{with_restart}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        codex_id = f"20202020-2020-2020-2020-20202020202{1 if with_restart else 0}"
        codex_file = sub_dir / f"rollout-{codex_id}.jsonl"
        codex_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": codex_id, "cwd": str(isolated_config.default_cwd)}}) + "\n",
            encoding="utf-8",
        )

        # Fresh isolated DB per sub-case
        cfg = BridgeConfig(
            root_dir=isolated_config.root_dir,
            data_dir=isolated_config.data_dir / f"case_{with_restart}",
            audio_cache_dir=isolated_config.audio_cache_dir / f"case_{with_restart}",
            sessions_file=isolated_config.data_dir / f"case_{with_restart}" / "sessions.json",
            web_dir=isolated_config.web_dir,
            kokoro_python=isolated_config.kokoro_python,
            default_cwd=isolated_config.default_cwd,
            workspaces_root=isolated_config.workspaces_root,
            claude_projects_dir=isolated_config.claude_projects_dir,
            codex_sessions_dir=sub_dir,
            antigravity_brain_dir=isolated_config.antigravity_brain_dir / f"empty_{with_restart}",
            antigravity_cli_brain_dir=isolated_config.antigravity_cli_brain_dir / f"empty_{with_restart}",
        )
        cfg.antigravity_brain_dir.mkdir(parents=True, exist_ok=True)
        cfg.antigravity_cli_brain_dir.mkdir(parents=True, exist_ok=True)

        store = SessionStore(cfg)
        fake_tts = FakeTTS(cfg.audio_cache_dir)
        watcher = SessionWatcher(cfg, store, fake_tts)  # type: ignore[arg-type]

        # Scan 1: session_meta
        asyncio.run(watcher._scan_once())
        # Scan 2: task_started(t3)
        with codex_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t3"}}) + "\n")
        asyncio.run(watcher._scan_once())
        # Scan 3: agent_message("short", phase="final_answer") -> emits 1 row with codex:turn:t3, is_authoritative=False
        with codex_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "phase": "final_answer", "message": "short"}}) + "\n")
        asyncio.run(watcher._scan_once())

        sess = store.db.get_session_by_external("codex", codex_id)
        assert sess is not None
        msgs_s3 = store.get_messages(sess["id"])
        assert len(msgs_s3) == 1
        assert msgs_s3[0]["source_message_id"] == "codex:turn:t3"
        assert msgs_s3[0]["markdown_text"] == "short"
        assert msgs_s3[0]["is_authoritative"] is False
        assert msgs_s3[0]["content_version"] == 1
        msg_id = msgs_s3[0]["id"]

        # Pre-seed a v1 segment to verify invalidation on upgrade
        store.db.upsert_playback_segment(
            message_id=msg_id,
            content_version=1,
            mode="full",
            segment_index=0,
            segment_text="short",
            audio_path="old_v1.mp3",
            status="ready",
        )
        assert len(store.db.list_playback_queue()) == 1

        if with_restart:
            store = SessionStore(cfg)
            watcher = SessionWatcher(cfg, store, fake_tts)  # type: ignore[arg-type]

        # Scan 4: task_complete(t3, "short plus details")
        with codex_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t3", "last_agent_message": "short plus details"}}) + "\n")
        asyncio.run(watcher._scan_once())

        msgs_s4 = store.get_messages(sess["id"])
        assert len(msgs_s4) == 1
        assert msgs_s4[0]["id"] == msg_id
        assert msgs_s4[0]["markdown_text"] == "short plus details"
        assert msgs_s4[0]["is_authoritative"] is True
        assert msgs_s4[0]["content_version"] == 2
        # No second automatic playback queue item created
        pq = store.db.list_playback_queue()
        assert len(pq) == 1
        assert pq[0]["content_version"] == 2
        # Stale v1 segments invalidated
        assert store.db.list_playback_segments(msg_id, content_version=1) == []

        # Scan 5: provisional message for same codex:turn:t3 must NEVER overwrite authoritative row
        with codex_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "turn_id": "t3", "content": [{"type": "output_text", "text": "stale provisional"}]}}) + "\n")
        asyncio.run(watcher._scan_once())
        msgs_s5 = store.get_messages(sess["id"])
        assert len(msgs_s5) == 1
        assert msgs_s5[0]["markdown_text"] == "short plus details"
        assert msgs_s5[0]["content_version"] == 2


def test_watcher_ingestion_continues_while_tts_is_slow(
    isolated_config: BridgeConfig,
) -> None:
    import threading
    import time

    codex_id = "21212121-2121-2121-2121-212121212121"
    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_id}.jsonl"
    codex_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": codex_id, "cwd": str(isolated_config.default_cwd)}}) + "\n",
        encoding="utf-8",
    )

    gate = threading.Event()

    class SlowTTS(FakeTTS):
        def synthesize_mp3(self, text: str, voice=None, speed=None) -> Path:
            gate.wait(timeout=3.0)
            return super().synthesize_mp3(text, voice=voice, speed=speed)

    store = SessionStore(isolated_config)
    slow_tts = SlowTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, slow_tts)  # type: ignore[arg-type]

    asyncio.run(watcher._scan_once())

    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Fast ingest despite slow TTS."}}) + "\n")

    t0 = time.monotonic()
    asyncio.run(watcher._scan_once())
    elapsed = time.monotonic() - t0
    gate.set()

    # Ingestion must not block waiting on slow TTS
    assert elapsed < 1.0
    sess = store.db.get_session_by_external("codex", codex_id)
    assert sess is not None
    msgs = store.get_messages(sess["id"])
    assert len(msgs) == 1
    assert msgs[0]["markdown_text"] == "Fast ingest despite slow TTS."
    assert len(store.db.list_playback_queue()) == 1


def test_watcher_user_only_batch_reconciles_delivery_service_and_bounded_tts_executor(
    isolated_config: BridgeConfig,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from walk_bridge.delivery import DeliveryService
    from walk_bridge.session_registry import SessionRegistry

    codex_id = "31313131-3131-3131-3131-313131313131"
    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_id}.jsonl"
    codex_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": codex_id, "cwd": str(isolated_config.default_cwd)}}) + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    registry = SessionRegistry(store.db)
    delivery = DeliveryService(store.db, registry)
    watcher = SessionWatcher(isolated_config, store, fake_tts, delivery_service=delivery)  # type: ignore[arg-type]

    assert isinstance(watcher._tts_executor, ThreadPoolExecutor)
    assert watcher._tts_executor._max_workers == 1

    # Initial scan discovers the Codex session
    asyncio.run(watcher._scan_once())
    sess = store.db.get_session_by_external("codex", codex_id)
    assert sess is not None

    # Seed a queued outbox item waiting for transcript confirmation
    store.db.create_outbox_item(
        request_id="req-user-only-1",
        session_id=sess["id"],
        prompt_text="Run tests now",
        status="queued",
        cursor_offset_before=0,
    )

    # Append a USER-ONLY batch (both user_message and item_completed:UserMessage, zero assistant messages)
    with codex_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "Run tests now"}})
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "turn-u1",
                        "item": {"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "Run tests now"}]},
                    },
                }
            )
            + "\n"
        )

    asyncio.run(watcher._scan_once())

    # Deduplicated to 1 user message, and delivery_service confirmed the outbox item!
    msgs = store.get_messages(sess["id"])
    assert len(msgs) == 1
    assert msgs[0]["role"] == "user"
    assert msgs[0]["markdown_text"] == "Run tests now"

    outbox_item = store.db.get_outbox_item("req-user-only-1")
    assert outbox_item is not None
    assert outbox_item["status"] == "confirmed"
    assert outbox_item["confirmed_source_message_id"] == "codex:user:turn:turn-u1"

    asyncio.run(watcher.stop())
    assert watcher._tts_executor is None
