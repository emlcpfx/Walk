"""Offline tests for SessionStore SQLite persistence, unbounded history, and synthetic discovery."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.session_store import SessionStore


def test_persistence_roundtrip_and_unbounded_history(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)
    s1 = store.create_session(backend="claude", title="Synthetic Claude")
    for i in range(18):
        store.record_turn(s1, f"user {i}", f"assistant {i}", external_session_id="ext-claude-1")

    # Full unbounded history is retained in memory and in SQLite (no 20/30-entry truncation).
    assert len(s1.history) == 36
    # to_dict() remains a lightweight 20-entry preview for API payloads.
    assert len(s1.to_dict()["history"]) == 20
    # SQLite is the sole persistence target; sessions.json is never written.
    assert isolated_config.db_path.exists()
    assert not isolated_config.sessions_file.exists()

    reloaded = SessionStore(isolated_config)
    assert reloaded.active_session_id == s1.id
    loaded = reloaded.get(s1.id)
    assert loaded is not None
    assert loaded.external_session_id == "ext-claude-1"
    assert len(loaded.history) == 20

    all_msgs = reloaded.get_messages(s1.id, limit=100)
    assert len(all_msgs) == 36
    assert all_msgs[0]["markdown_text"] == "user 0"
    assert all_msgs[-1]["markdown_text"] == "assistant 17"


def test_synthetic_discovery_claude_codex_antigravity(isolated_config: BridgeConfig) -> None:
    # 1. Synthetic Claude JSONL + subagent files that must be skipped
    claude_proj = isolated_config.claude_projects_dir / "proj-a"
    claude_proj.mkdir(parents=True)
    claude_main = claude_proj / "11111111-1111-1111-1111-111111111111.jsonl"
    claude_main.write_text(
        json.dumps({"type": "user", "cwd": str(isolated_config.default_cwd), "message": {"content": "Fix parser bug"}})
        + "\n",
        encoding="utf-8",
    )
    (claude_proj / "agent-sub.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "Should be ignored"}}) + "\n",
        encoding="utf-8",
    )
    sub_dir = claude_proj / "subagents"
    sub_dir.mkdir()
    (sub_dir / "nested.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "Nested subagent"}}) + "\n",
        encoding="utf-8",
    )

    # 2. Synthetic Codex JSONL with AGENTS.md preamble followed by real user turn
    codex_uuid = "22222222-2222-2222-2222-222222222222"
    codex_file = isolated_config.codex_sessions_dir / "2026" / "12" / f"rollout-2026-12-26-{codex_uuid}.jsonl"
    codex_file.parent.mkdir(parents=True)
    codex_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": codex_uuid, "cwd": str(isolated_config.default_cwd)}}),
                json.dumps({"payload": {"role": "user", "content": "# AGENTS.md instructions"}}),
                json.dumps({"payload": {"role": "user", "content": [{"text": "Refactor router tests"}]}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Synthetic Antigravity transcript
    agy_conv = "33333333-3333-3333-3333-333333333333"
    agy_log = isolated_config.antigravity_brain_dir / agy_conv / ".system_generated" / "logs" / "transcript.jsonl"
    agy_log.parent.mkdir(parents=True)
    agy_log.write_text(
        json.dumps({"source": "USER", "content": "Audit voice pipeline"}) + "\n",
        encoding="utf-8",
    )

    # Deterministic mtimes
    os.utime(claude_main, (1700000100, 1700000100))
    os.utime(codex_file, (1700000200, 1700000200))
    os.utime(agy_log, (1700000300, 1700000300))

    store = SessionStore(isolated_config)
    discovered = store.discover_external_sessions(limit_per_backend=5)
    by_backend = {d["backend"]: d for d in discovered}

    assert set(by_backend.keys()) == {"claude", "codex", "antigravity"}
    assert by_backend["claude"]["external_session_id"] == "11111111-1111-1111-1111-111111111111"
    assert by_backend["claude"]["last_preview"] == "Fix parser bug"
    assert by_backend["codex"]["external_session_id"] == codex_uuid
    assert by_backend["codex"]["last_preview"] == "Refactor router tests"
    assert by_backend["antigravity"]["external_session_id"] == agy_conv
    assert by_backend["antigravity"]["last_preview"] == "Audit voice pipeline"

    # Unified list deduplicates attached discovered sessions and keeps active first
    active = store.create_session(backend="codex", title="Active Bridge")
    attached = store.attach_discovered(
        backend="claude",
        external_id=by_backend["claude"]["external_session_id"],
        title=by_backend["claude"]["title"],
        cwd=by_backend["claude"]["cwd"],
        meta=by_backend["claude"]["meta"],
        make_active=False,
    )
    assert store.active_session_id == active.id

    unified = store.list_unified_sessions()
    assert unified[0]["id"] == active.id
    assert unified[0]["is_active"] is True
    assert unified[0]["index"] == 1
    claude_entries = [u for u in unified if u["external_session_id"] == attached.external_session_id]
    assert len(claude_entries) == 1
    assert claude_entries[0]["attached"] is True


def test_session_ids_uuid_and_import_preserved(isolated_config: BridgeConfig) -> None:
    isolated_config.ensure_dirs()
    isolated_config.sessions_file.write_text(
        json.dumps(
            {
                "active_session_id": "legacy-non-uuid-id",
                "sessions": [
                    {
                        "id": "legacy-non-uuid-id",
                        "backend": "claude",
                        "title": "Imported Custom ID",
                        "cwd": str(isolated_config.default_cwd),
                        "history": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    imported = store.get("legacy-non-uuid-id")
    assert imported is not None
    assert imported.id == "legacy-non-uuid-id"

    fresh = store.create_session(backend="codex", title="Fresh UUID")
    parsed = uuid.UUID(fresh.id)
    assert str(parsed) == fresh.id
    assert len(fresh.id) == 36


def test_external_id_uniqueness_and_multiple_unbound_sessions(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)

    # Multiple unbound sessions (external_session_id == "") are allowed for the same provider.
    u1 = store.create_session(backend="codex", title="Unbound 1", external_session_id="")
    u2 = store.create_session(backend="codex", title="Unbound 2", external_session_id="")
    assert u1.id != u2.id

    # Nonempty (provider, external_session_id) must be unique per provider.
    store.create_session(backend="codex", title="Bound Codex", external_session_id="ext-shared")
    with pytest.raises(sqlite3.IntegrityError):
        store.create_session(backend="codex", title="Duplicate Codex", external_session_id="ext-shared")

    # Same external_session_id across different providers is allowed.
    other_provider = store.create_session(backend="claude", title="Bound Claude", external_session_id="ext-shared")
    assert other_provider.external_session_id == "ext-shared"


def test_distinct_antigravity_cli_and_desktop_providers_with_backend_compat(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)

    cli_sess = store.attach_discovered(
        backend="antigravity",
        external_id="agy-same-ext",
        title="Antigravity CLI · agy-same",
        cwd=str(isolated_config.default_cwd),
        meta={"transcript_path": str(isolated_config.antigravity_cli_brain_dir / "agy-same" / "transcript.jsonl")},
        make_active=False,
    )
    desk_sess = store.attach_discovered(
        backend="antigravity",
        external_id="agy-same-ext",
        title="Antigravity · agy-same",
        cwd=str(isolated_config.default_cwd),
        meta={"transcript_path": str(isolated_config.antigravity_brain_dir / "agy-same" / "transcript.jsonl")},
        make_active=False,
    )

    assert cli_sess.id != desk_sess.id
    assert cli_sess.provider == "antigravity-cli"
    assert desk_sess.provider == "antigravity-desktop"
    assert cli_sess.backend == "antigravity"
    assert desk_sess.backend == "antigravity"


def test_unbounded_history_long_markdown_unicode_and_identical_turns(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)
    sess = store.create_session(backend="codex", title="Rich History")

    # Exceed old 20/30 caps.
    for i in range(35):
        store.record_turn(sess, f"prompt {i}", f"answer {i}")

    long_markdown = (
        "# Architecture Summary 🚀\n\n"
        "Multiline — Unicode: 日本語, λ-calculus, café.\n\n"
        "```python\n"
        "def greet(name: str) -> str:\n"
        "    return f'Hello, {name}!'\n"
        "```\n\n"
        + ("Detailed explanation line.\n" * 600)
    )
    store.record_turn(sess, "Explain architecture", long_markdown)
    # Identical text on separate turns must both be persisted.
    store.record_turn(sess, "Repeat please", "Exact same reply")
    store.record_turn(sess, "Repeat please", "Exact same reply")

    reloaded = SessionStore(isolated_config)
    all_msgs = reloaded.get_messages(sess.id, limit=200)
    assert len(all_msgs) == 76
    assert all_msgs[71]["markdown_text"] == long_markdown
    assert all_msgs[72]["markdown_text"] == "Repeat please"
    assert all_msgs[73]["markdown_text"] == "Exact same reply"
    assert all_msgs[74]["markdown_text"] == "Repeat please"
    assert all_msgs[75]["markdown_text"] == "Exact same reply"


def test_duplicate_source_message_id_suppression_and_equal_timestamp_pagination(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)
    sess = store.create_session(backend="claude", title="Pagination & Dedupe")

    same_ts = "2026-12-26T15:00:00+00:00"
    m1 = store.db.append_message(
        session_id=sess.id,
        role="assistant",
        markdown_text="Msg 1",
        source_message_id="ext-msg-1",
        created_at=same_ts,
        ignore_duplicate=True,
    )
    m1_dup = store.db.append_message(
        session_id=sess.id,
        role="assistant",
        markdown_text="Msg 1 duplicate",
        source_message_id="ext-msg-1",
        created_at=same_ts,
        ignore_duplicate=True,
    )
    assert m1 is not None and m1_dup is not None
    assert m1_dup["id"] == m1["id"]
    assert store.db.count_messages(sess.id) == 1

    with pytest.raises(sqlite3.IntegrityError):
        store.db.append_message(
            session_id=sess.id,
            role="assistant",
            markdown_text="Msg 1 strict",
            source_message_id="ext-msg-1",
            created_at=same_ts,
            ignore_duplicate=False,
        )

    for idx in range(2, 8):
        store.db.append_message(
            session_id=sess.id,
            role="assistant",
            markdown_text=f"Msg {idx}",
            source_message_id=f"ext-msg-{idx}",
            created_at=same_ts,
        )

    page1 = store.get_messages(sess.id, limit=3)
    page2 = store.get_messages(sess.id, limit=3, after_seq=page1[-1]["seq"])
    page3 = store.get_messages(sess.id, limit=3, after_seq=page2[-1]["seq"])
    tail = store.get_messages(sess.id, limit=3, latest=True)
    before_tail = store.get_messages(sess.id, limit=3, before_seq=tail[0]["seq"])

    assert [m["markdown_text"] for m in page1] == ["Msg 1", "Msg 2", "Msg 3"]
    assert [m["markdown_text"] for m in page2] == ["Msg 4", "Msg 5", "Msg 6"]
    assert [m["markdown_text"] for m in page3] == ["Msg 7"]
    assert [m["markdown_text"] for m in tail] == ["Msg 5", "Msg 6", "Msg 7"]
    assert [m["markdown_text"] for m in before_tail] == ["Msg 2", "Msg 3", "Msg 4"]


def test_background_attach_and_record_never_change_selection(
    isolated_config: BridgeConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(isolated_config)
    active = store.create_session(backend="codex", title="Active Conversation")
    assert store.active_session_id == active.id

    pref_writes: list[tuple[str, object]] = []
    orig_set_pref = store.db.set_preference

    def spy_set_pref(key: str, value: object) -> None:
        pref_writes.append((key, value))
        orig_set_pref(key, value)

    monkeypatch.setattr(store.db, "set_preference", spy_set_pref)

    # First attach + re-attach with make_active=False must never write selected_session_id even transiently.
    bg = store.attach_discovered(
        backend="claude",
        external_id="bg-ext-1",
        title="Background Claude",
        cwd=str(isolated_config.default_cwd),
        meta={"source": "watcher"},
        make_active=False,
    )
    store.attach_discovered(
        backend="claude",
        external_id="bg-ext-1",
        title="Background Claude",
        cwd=str(isolated_config.default_cwd),
        meta={"updated": True},
        make_active=False,
    )
    store.record_turn(bg, "Background prompt", "Background answer")

    assert all(k != "selected_session_id" for k, _ in pref_writes)
    assert store.active_session_id == active.id
    assert store.db.count_messages(bg.id) == 2


# ---------------------------------------------------------------------------
# Task 1.1a Regression Tests: FIX 1 (atomic record_turn) & FIX 2 (no stale cache writes)
# ---------------------------------------------------------------------------


def test_record_turn_atomic_on_conflicting_external_id_and_recovers(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)
    existing = store.create_session(backend="codex", title="Existing", external_session_id="ext-taken")
    target = store.create_session(backend="codex", title="Target", external_session_id="ext-orig")
    orig_updated_at = target.updated_at

    # Successful turn persists both messages and updates identity
    store.record_turn(target, "u1", "a1")
    assert store.db.count_messages(target.id) == 2
    assert len(target.history) == 2

    # Conflicting external_session_id must roll back BOTH messages and leave SessionRecord untouched
    with pytest.raises(sqlite3.IntegrityError):
        store.record_turn(target, "u-fail", "a-fail", external_session_id="ext-taken")

    assert store.db.count_messages(target.id) == 2
    assert len(target.history) == 2
    assert target.external_session_id == "ext-orig"
    db_target = store.db.get_session(target.id)
    assert db_target is not None
    assert db_target["external_session_id"] == "ext-orig"
    assert db_target["updated_at"] != orig_updated_at
    assert existing.id != target.id

    # Subsequent valid operations still work normally
    store.record_turn(target, "u2", "a2", external_session_id="ext-new-valid")
    assert store.db.count_messages(target.id) == 4
    assert target.external_session_id == "ext-new-valid"
    assert len(target.history) == 4


def test_record_turn_rolls_back_first_message_when_second_insert_fails(
    isolated_config: BridgeConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(isolated_config)
    sess = store.create_session(backend="claude", title="Rollback Second Insert", external_session_id="")
    orig_updated = sess.updated_at

    orig_insert = store.db._insert_message_in_tx
    calls = {"count": 0}

    def fail_on_second(conn, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("simulated second message failure")
        return orig_insert(conn, **kwargs)

    monkeypatch.setattr(store.db, "_insert_message_in_tx", fail_on_second)

    with pytest.raises(RuntimeError, match="simulated second message failure"):
        store.record_turn(sess, "user prompt", "assistant reply", external_session_id="ext-should-rollback")

    assert store.db.count_messages(sess.id) == 0
    assert sess.history == []
    assert sess.external_session_id == ""
    assert sess.updated_at == orig_updated
    db_row = store.db.get_session(sess.id)
    assert db_row is not None
    assert db_row["external_session_id"] == ""


def test_record_turn_preserves_newer_unrelated_db_metadata(isolated_config: BridgeConfig) -> None:
    store1 = SessionStore(isolated_config)
    store2 = SessionStore(isolated_config)
    sess = store1.create_session(backend="codex", title="Shared", meta={"initial": True})

    # Another store instance writes newer metadata
    store2.update_session_metadata(sess.id, lpm_bound=True, newer_key="keep-me")

    # store1's stale in-memory SessionRecord still has old meta; record_turn must preserve newer DB meta
    store1.record_turn(sess, "hello", "world")
    reloaded = store2.get(sess.id)
    assert reloaded is not None
    assert reloaded.meta == {"initial": True, "lpm_bound": True, "newer_key": "keep-me"}
    assert sess.meta == {"initial": True, "lpm_bound": True, "newer_key": "keep-me"}


def test_save_is_noop_and_cannot_overwrite_newer_db_title_or_metadata(isolated_config: BridgeConfig) -> None:
    store = SessionStore(isolated_config)
    s = store.create_session(backend="codex", title="old title", meta={"a": 1})
    stale_loaded = store.get(s.id)
    assert stale_loaded is not None

    # Newer DB title written directly (e.g. from another request/process)
    store.update_session_fields(s.id, title="new title")

    # Mutate stale record and call store.save() — must NOT overwrite newer DB title
    stale_loaded.title = "stale cached title"
    stale_loaded.meta["stale"] = True
    store.save()

    fresh = store.get(s.id)
    assert fresh is not None
    assert fresh.title == "new title"
    assert "stale" not in fresh.meta


def test_independent_stores_update_different_fields_and_sessions_without_clobbering(
    isolated_config: BridgeConfig,
) -> None:
    store1 = SessionStore(isolated_config)
    store2 = SessionStore(isolated_config)

    s1 = store1.create_session(backend="codex", title="S1", meta={"k1": "v1"})
    s2 = store1.create_session(backend="claude", title="S2", meta={"other": "untouched"})

    # Store 1 updates title on s1; Store 2 updates metadata key on s1; Store 1 updates another key on s1
    store1.update_session_fields(s1.id, title="Updated Title")
    store2.update_session_metadata(s1.id, lpm_bound=True)
    store1.update_session_metadata(s1.id, pane_id="pane-9")

    final_s1 = store2.get(s1.id)
    final_s2 = store2.get(s2.id)
    assert final_s1 is not None
    assert final_s1.title == "Updated Title"
    assert final_s1.meta == {"k1": "v1", "lpm_bound": True, "pane_id": "pane-9"}
    assert final_s2 is not None
    assert final_s2.title == "S2"
    assert final_s2.meta == {"other": "untouched"}


def test_listing_sessions_creates_no_tracked_cache_or_pending_writes(
    isolated_config: BridgeConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(isolated_config)
    store.create_session(backend="codex", title="Listed Session")
    assert not hasattr(store, "_tracked")

    writes: list[str] = []
    monkeypatch.setattr(store.db, "update_session", lambda *a, **kw: writes.append("update_session"))
    monkeypatch.setattr(store.db, "update_session_metadata", lambda *a, **kw: writes.append("update_session_metadata"))

    _ = store.list_bridge_sessions()
    _ = store.list_unified_sessions()
    store.save()

    assert writes == []


# ---------------------------------------------------------------------------
# Preliminary Storage Concurrency & Deduplication Regression Tests
# ---------------------------------------------------------------------------


def test_attach_discovered_preserves_concurrent_metadata_interleaved(
    isolated_config: BridgeConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store1 = SessionStore(isolated_config)
    store2 = SessionStore(isolated_config)

    initial = store1.attach_discovered(
        backend="claude",
        external_id="race-ext-1",
        title="Race Session",
        cwd=str(isolated_config.default_cwd),
        meta={"initial": True},
        make_active=True,
    )

    # Simulate concurrent metadata update from store2 landing just before store1 enters BEGIN IMMEDIATE.
    orig_tx = store1.db.transaction
    injected = {"done": False}

    def interleaved_tx():
        if not injected["done"]:
            injected["done"] = True
            store2.update_session_metadata(initial.id, lpm_bound=True, pane_id="pane-42")
        return orig_tx()

    monkeypatch.setattr(store1.db, "transaction", interleaved_tx)

    updated = store1.attach_discovered(
        backend="claude",
        external_id="race-ext-1",
        title="Race Session",
        cwd=str(isolated_config.default_cwd),
        meta={"watcher_seen": True},
        make_active=False,
    )

    assert updated.id == initial.id
    assert updated.meta == {
        "initial": True,
        "lpm_bound": True,
        "pane_id": "pane-42",
        "watcher_seen": True,
    }
    reloaded = store2.get(initial.id)
    assert reloaded is not None
    assert reloaded.meta == updated.meta


def test_concurrent_attach_discovered_same_external_id_no_duplicates_or_errors(
    isolated_config: BridgeConfig,
) -> None:
    # Ensure schema is initialized before spawning concurrent stores.
    _ = SessionStore(isolated_config)
    num_workers = 4
    barrier = threading.Barrier(num_workers)
    results: list[tuple[str, dict]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            local_store = SessionStore(isolated_config)
            barrier.wait(timeout=5.0)
            rec = local_store.attach_discovered(
                backend="codex",
                external_id="concurrent-ext-1",
                title="Concurrent Codex",
                cwd=str(isolated_config.default_cwd),
                meta={f"worker_{idx}": True},
                make_active=False,
            )
            with lock:
                results.append((rec.id, rec.meta))
        except BaseException as exc:  # pragma: no cover - test fails if populated
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    assert len(results) == num_workers
    session_ids = {sid for sid, _ in results}
    assert len(session_ids) == 1

    verify_store = SessionStore(isolated_config)
    final_rec = verify_store.get(next(iter(session_ids)))
    assert final_rec is not None
    for idx in range(num_workers):
        assert final_rec.meta.get(f"worker_{idx}") is True
    all_codex = [s for s in verify_store.list_bridge_sessions() if s.external_session_id == "concurrent-ext-1"]
    assert len(all_codex) == 1


def test_attach_discovered_make_active_false_preserves_selected_session(
    isolated_config: BridgeConfig,
) -> None:
    store = SessionStore(isolated_config)
    selected = store.create_session(backend="codex", title="User Selected")
    assert store.active_session_id == selected.id

    bg = store.attach_discovered(
        backend="claude",
        external_id="bg-preserve-1",
        title="Background",
        cwd=str(isolated_config.default_cwd),
        meta={"step": 1},
        make_active=False,
    )
    assert store.active_session_id == selected.id

    store.attach_discovered(
        backend="claude",
        external_id="bg-preserve-1",
        title="Background",
        cwd=str(isolated_config.default_cwd),
        meta={"step": 2},
        make_active=False,
    )
    assert store.active_session_id == selected.id
    assert bg.id != selected.id


def test_list_unified_sessions_keeps_antigravity_cli_and_desktop_distinct(
    isolated_config: BridgeConfig,
) -> None:
    shared_conv_id = "44444444-4444-4444-4444-444444444444"
    desk_log = isolated_config.antigravity_brain_dir / shared_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    cli_log = isolated_config.antigravity_cli_brain_dir / shared_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    desk_log.parent.mkdir(parents=True)
    cli_log.parent.mkdir(parents=True)
    desk_log.write_text(json.dumps({"source": "USER", "content": "Desktop task"}) + "\n", encoding="utf-8")
    cli_log.write_text(json.dumps({"source": "USER", "content": "CLI task"}) + "\n", encoding="utf-8")

    store = SessionStore(isolated_config)
    _ = store.create_session(backend="codex", title="Active Codex")

    # 1. Both unattached: must NOT collapse into one entry.
    unified_unattached = store.list_unified_sessions()
    agy_unattached = [u for u in unified_unattached if u["external_session_id"] == shared_conv_id]
    assert len(agy_unattached) == 2
    assert {u["provider"] for u in agy_unattached} == {"antigravity-desktop", "antigravity-cli"}

    # 2. Attach only antigravity-cli: CLI is attached & deduplicated, Desktop remains unattached.
    cli_rec = store.attach_discovered(
        backend="antigravity",
        external_id=shared_conv_id,
        title=f"Antigravity CLI · {shared_conv_id[:8]}",
        cwd=str(isolated_config.default_cwd),
        meta={"transcript_path": str(cli_log)},
        make_active=False,
    )
    assert cli_rec.provider == "antigravity-cli"

    unified_partial = store.list_unified_sessions()
    agy_partial = [u for u in unified_partial if u["external_session_id"] == shared_conv_id]
    assert len(agy_partial) == 2
    by_provider_partial = {u["provider"]: u for u in agy_partial}
    assert by_provider_partial["antigravity-cli"]["attached"] is True
    assert by_provider_partial["antigravity-cli"]["id"] == cli_rec.id
    assert by_provider_partial["antigravity-desktop"]["attached"] is False
    assert by_provider_partial["antigravity-desktop"]["id"] == ""

    # 3. Attach antigravity-desktop as well: both attached, no duplicates.
    desk_rec = store.attach_discovered(
        backend="antigravity",
        external_id=shared_conv_id,
        title=f"Antigravity · {shared_conv_id[:8]}",
        cwd=str(isolated_config.default_cwd),
        meta={"transcript_path": str(desk_log)},
        make_active=False,
    )
    assert desk_rec.provider == "antigravity-desktop"
    assert desk_rec.id != cli_rec.id

    unified_both = store.list_unified_sessions()
    agy_both = [u for u in unified_both if u["external_session_id"] == shared_conv_id]
    assert len(agy_both) == 2
    assert all(u["attached"] is True for u in agy_both)
    assert {u["provider"] for u in agy_both} == {"antigravity-desktop", "antigravity-cli"}


def test_allowed_session_ids_filters_discovery_and_watcher(tmp_path: Path) -> None:
    from walk_bridge.tts import LocalKokoroTTS
    from walk_bridge.watcher import SessionWatcher

    codex_dir = tmp_path / "codex_sessions"
    codex_dir.mkdir(parents=True)
    allowed_id = "11111111-1111-1111-1111-111111111111"
    private_id = "22222222-2222-2222-2222-222222222222"

    allowed_log = codex_dir / f"rollout-{allowed_id}.jsonl"
    allowed_log.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": allowed_id, "cwd": str(tmp_path / "proj")},
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "allowed prompt"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    private_log = codex_dir / f"rollout-{private_id}.jsonl"
    private_log.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": private_id, "cwd": str(tmp_path / "private")},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = BridgeConfig(
        data_dir=tmp_path / "data",
        codex_sessions_dir=codex_dir,
        claude_projects_dir=tmp_path / "claude_none",
        antigravity_brain_dir=tmp_path / "agy_none",
        antigravity_cli_brain_dir=tmp_path / "agy_cli_none",
        allowed_session_ids=(allowed_id,),
    )
    store = SessionStore(cfg)
    discovered = store.discover_external_sessions(limit_per_backend=10)
    assert [d["external_session_id"] for d in discovered] == [allowed_id]

    watcher = SessionWatcher(cfg, store, LocalKokoroTTS(cfg))
    blocked = watcher._process_source(
        {
            "backend": "codex",
            "external_session_id": private_id,
            "title": "Private",
            "cwd": str(tmp_path / "private"),
            "meta": {"jsonl_path": str(private_log)},
        }
    )
    assert blocked is None
    assert store.db.get_session_by_external("codex", private_id) is None
