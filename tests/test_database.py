"""Offline tests for WalkDatabase schema, constraints, concurrency, and isolation."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.database import WalkDatabase
from walk_bridge.session_store import SessionStore


def test_fresh_db_creation_pragmas_and_migrations(tmp_path: Path) -> None:
    db_path = tmp_path / "walk.db"
    db = WalkDatabase(db_path)
    assert db_path.exists()
    assert db.get_applied_migrations() == [1, 2, 3, 4, 5, 6]

    with db.connection() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        mig_row = conn.execute("SELECT version, applied_at FROM schema_migrations WHERE version = 1").fetchone()

    assert str(journal_mode).lower() == "wal"
    assert int(foreign_keys) == 1
    assert {
        "schema_migrations",
        "sessions",
        "messages",
        "live_bindings",
        "source_cursors",
        "outbox",
        "playback_queue",
        "playback_segments",
        "preferences",
    }.issubset(tables)
    assert mig_row is not None
    assert mig_row["applied_at"]


def test_repeated_initialization_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "walk.db"
    db1 = WalkDatabase(db_path)
    sess = db1.create_session(provider="codex", title="Persistent")
    db1.set_preference("theme", "dark")

    db1.init_schema()
    db2 = WalkDatabase(db_path)

    assert db2.get_applied_migrations() == [1, 2, 3, 4, 5, 6]
    assert db2.get_session(sess["id"]) is not None
    assert db2.get_preference("theme") == "dark"


def test_foreign_key_enforcement_and_cascades(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")

    # Non-existent parent session/message must fail with IntegrityError.
    with pytest.raises(sqlite3.IntegrityError):
        db.append_message(session_id="missing-session", role="user", markdown_text="hello")
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_live_binding(session_id="missing-session", pane_id="%1", state="live")
    with pytest.raises(sqlite3.IntegrityError):
        db.create_outbox_item(request_id="req-missing", session_id="missing-session", prompt_text="hi")
    with pytest.raises(sqlite3.IntegrityError):
        db.enqueue_playback(message_id="missing-msg")

    # Cascading deletes for messages, live_bindings, outbox, playback_queue; SET NULL for source_cursors.
    sess = db.create_session(provider="claude", title="Cascade Target")
    msg = db.append_message(session_id=sess["id"], role="assistant", markdown_text="reply")
    assert msg is not None
    db.upsert_live_binding(session_id=sess["id"], pane_id="%2", state="live")
    db.create_outbox_item(request_id="req-1", session_id=sess["id"], prompt_text="hi")
    db.enqueue_playback(message_id=msg["id"])
    db.upsert_source_cursor(source_path="/tmp/log.jsonl", session_id=sess["id"], provider="claude", byte_offset=100)

    assert db.delete_session(sess["id"]) is True
    assert db.get_message(msg["id"]) is None
    assert db.get_live_binding(sess["id"]) is None
    assert db.get_outbox_item("req-1") is None
    assert db.get_playback_item(msg["id"]) is None

    cursor = db.get_source_cursor("/tmp/log.jsonl")
    assert cursor is not None
    assert cursor["session_id"] is None


def test_transaction_rollback_on_simulated_failure(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", title="Before Failure")

    with pytest.raises(RuntimeError, match="simulated failure"):
        with db.transaction() as conn:
            db._insert_message_in_tx(
                conn,
                session_id=sess["id"],
                role="user",
                markdown_text="should roll back",
            )
            conn.execute(
                "INSERT INTO preferences (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("ephemeral", '"nope"', "2026-12-26T00:00:00+00:00"),
            )
            raise RuntimeError("simulated failure")

    assert db.count_messages(sess["id"]) == 0
    assert db.get_preference("ephemeral") is None


def test_concurrent_reads_and_writes_across_threads(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", title="Concurrent")

    errors: list[BaseException] = []
    writer_count = 6
    msgs_per_writer = 20

    def writer(worker_idx: int) -> None:
        try:
            for j in range(msgs_per_writer):
                db.append_message(
                    session_id=sess["id"],
                    role="assistant",
                    markdown_text=f"w{worker_idx}-m{j}",
                )
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(30):
                _ = db.count_messages(sess["id"])
                _ = db.list_messages(sess["id"], limit=10, latest=True)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(writer_count)]
    threads.extend(threading.Thread(target=reader) for _ in range(4))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    assert db.count_messages(sess["id"]) == writer_count * msgs_per_writer


def test_db_restart_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "walk.db"
    db1 = WalkDatabase(db_path)
    sess = db1.create_session(provider="antigravity-desktop", title="Restartable")
    msg = db1.append_message(session_id=sess["id"], role="assistant", markdown_text="Saved answer")
    assert msg is not None
    db1.set_preference("selected_session_id", sess["id"])
    del db1

    db2 = WalkDatabase(db_path)
    loaded_sess = db2.get_session(sess["id"])
    assert loaded_sess is not None
    assert loaded_sess["title"] == "Restartable"
    assert db2.get_preference("selected_session_id") == sess["id"]
    msgs = db2.list_messages(sess["id"], limit=10)
    assert len(msgs) == 1
    assert msgs[0]["markdown_text"] == "Saved answer"


def test_isolated_tests_never_touch_real_walk_db(isolated_config: BridgeConfig) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    real_db = repo_root / "data" / "walk.db"
    existed_before = real_db.exists()
    stat_before = (real_db.stat().st_mtime_ns, real_db.stat().st_size) if existed_before else None

    assert isolated_config.db_path != real_db
    store = SessionStore(isolated_config)
    s = store.create_session(backend="codex", title="Isolated Only")
    store.record_turn(s, "hi", "hello")

    assert isolated_config.db_path.exists()
    if existed_before:
        assert (real_db.stat().st_mtime_ns, real_db.stat().st_size) == stat_before
    else:
        assert not real_db.exists()


def test_migration_002_to_003_preserves_existing_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade.db"
    mig_dir = Path(__file__).resolve().parents[1] / "walk_bridge" / "migrations"
    sql_001 = (mig_dir / "001_initial.sql").read_text(encoding="utf-8")
    sql_002 = (mig_dir / "002_cursor_generation_and_reconciliation.sql").read_text(encoding="utf-8")

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
    )
    conn.executescript(sql_001)
    conn.executescript(sql_002)
    conn.execute("INSERT INTO schema_migrations VALUES (1, '2026-12-26T00:00:00+00:00')")
    conn.execute("INSERT INTO schema_migrations VALUES (2, '2026-12-26T00:00:00+00:00')")
    conn.execute(
        """
        INSERT INTO sessions (id, provider, external_session_id, source, created_at, updated_at)
        VALUES ('s-upg', 'codex', 'ext-upg', 'discovered', '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.execute(
        """
        INSERT INTO messages (id, seq, session_id, role, source_message_id, markdown_text, speech_text, created_at)
        VALUES ('m-upg', 1, 's-upg', 'assistant', 'src-upg', 'Hello', 'Hello', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.execute(
        """
        INSERT INTO outbox (request_id, session_id, pane_id, prompt_text, status, created_at, updated_at)
        VALUES ('req-upg', 's-upg', '%1', 'Run', 'draft', '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.execute(
        """
        INSERT INTO playback_queue (message_id, position, state, segment_index, offset_sec, updated_at)
        VALUES ('m-upg', 1, 'queued', 0, 0.0, '2026-12-26T00:00:00+00:00')
        """
    )
    conn.commit()
    conn.close()

    db = WalkDatabase(db_path)
    assert db.get_applied_migrations() == [1, 2, 3, 4, 5, 6]

    msg = db.get_message("m-upg")
    assert msg is not None
    assert msg["markdown_text"] == "Hello"
    assert msg["content_version"] == 1
    assert msg["is_authoritative"] is False
    assert msg["playback_eligible"] is False

    outbox = db.get_outbox_item("req-upg")
    assert outbox is not None
    assert outbox["prompt_text"] == "Run"
    assert outbox["input_method"] == "text"
    assert outbox["cursor_offset_before"] == 0

    claimed, claimed_row = db.claim_outbox_for_submission("req-upg", pane_id="%1", binding_generation="gen-1")
    assert claimed is True
    assert claimed_row is not None
    assert claimed_row["status"] == "submitting"
    assert claimed_row["binding_generation"] == "gen-1"

    pq = db.get_playback_item("m-upg")
    assert pq is not None
    assert pq["content_version"] == 1
    assert pq["mode"] == "full"
    assert pq["play_count"] == 0


def test_migration_003_to_004_preserves_existing_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade_004.db"
    mig_dir = Path(__file__).resolve().parents[1] / "walk_bridge" / "migrations"
    sql_001 = (mig_dir / "001_initial.sql").read_text(encoding="utf-8")
    sql_002 = (mig_dir / "002_cursor_generation_and_reconciliation.sql").read_text(encoding="utf-8")
    sql_003 = (mig_dir / "003_delivery_and_playback.sql").read_text(encoding="utf-8")

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
    )
    conn.executescript(sql_001)
    conn.executescript(sql_002)
    conn.executescript(sql_003)
    conn.execute("INSERT INTO schema_migrations VALUES (1, '2026-12-26T00:00:00+00:00')")
    conn.execute("INSERT INTO schema_migrations VALUES (2, '2026-12-26T00:00:00+00:00')")
    conn.execute("INSERT INTO schema_migrations VALUES (3, '2026-12-26T00:00:00+00:00')")
    conn.execute(
        """
        INSERT INTO sessions (id, provider, external_session_id, source, created_at, updated_at)
        VALUES ('s-004', 'codex', 'ext-004', 'discovered', '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.execute(
        """
        INSERT INTO outbox (
            request_id, session_id, expected_provider, expected_external_session_id,
            pane_id, prompt_text, status, cursor_offset_before, created_at, updated_at
        ) VALUES (
            'req-004', 's-004', 'codex', 'ext-004',
            'pane-1', 'Run tests', 'draft', 250, '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00'
        )
        """
    )
    conn.commit()
    conn.close()

    db = WalkDatabase(db_path)
    assert db.get_applied_migrations() == [1, 2, 3, 4, 5, 6]

    existing = db.get_outbox_item("req-004")
    assert existing is not None
    assert existing["cursor_offset_before"] == 250
    assert existing["cursor_generation_before"] == 1
    assert existing["submitted_at"] is None

    claimed, row = db.claim_outbox_for_submission(
        "req-004",
        pane_id="pane-1",
        cursor_offset_before=400,
        cursor_generation_before=2,
        submitted_at="2026-12-27T01:00:00+00:00",
    )
    assert claimed is True
    assert row is not None
    assert row["status"] == "submitting"
    assert row["cursor_offset_before"] == 400
    assert row["cursor_generation_before"] == 2
    assert row["submitted_at"] == "2026-12-27T01:00:00+00:00"


def test_migration_004_to_005_preserves_existing_rows_and_adds_provenance(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade_005.db"
    mig_dir = Path(__file__).resolve().parents[1] / "walk_bridge" / "migrations"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
    )
    for ver, name in [
        (1, "001_initial.sql"),
        (2, "002_cursor_generation_and_reconciliation.sql"),
        (3, "003_delivery_and_playback.sql"),
        (4, "004_outbox_submission_provenance.sql"),
    ]:
        conn.executescript((mig_dir / name).read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations VALUES (?, '2026-12-26T00:00:00+00:00')", (ver,))

    conn.execute(
        """
        INSERT INTO sessions (id, provider, external_session_id, source, created_at, updated_at)
        VALUES ('s-005', 'codex', 'ext-005', 'discovered', '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.execute(
        """
        INSERT INTO messages (id, seq, session_id, role, source_message_id, markdown_text, created_at)
        VALUES ('m-legacy', 1, 's-005', 'user', 'src-legacy', 'legacy msg', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.commit()
    conn.close()

    db = WalkDatabase(db_path)
    assert db.get_applied_migrations() == [1, 2, 3, 4, 5, 6]

    legacy = db.get_message("m-legacy")
    assert legacy is not None
    assert legacy["source_path"] == ""
    assert legacy["source_generation"] == 0
    assert legacy["source_byte_offset"] == -1
    assert legacy["turn_id"] == ""

    appended = db.append_message(
        session_id="s-005",
        role="user",
        markdown_text="new msg",
        source_message_id="src-new",
        source_path="/logs/codex.jsonl",
        source_generation=2,
        source_byte_offset=512,
        turn_id="turn-9",
    )
    assert appended is not None
    assert appended["source_path"] == "/logs/codex.jsonl"
    assert appended["source_generation"] == 2
    assert appended["source_byte_offset"] == 512
    assert appended["turn_id"] == "turn-9"

    # Verify Migration 006 defaults on pre-existing session
    legacy_sess = db.get_session("s-005")
    assert legacy_sess is not None
    assert legacy_sess["control_method"] == "external-read-only"
    assert legacy_sess["execution_state"] == "idle"
    assert legacy_sess["model"] == ""
    assert legacy_sess["current_turn_id"] == ""
    assert legacy_sess["controller_instance_id"] == ""

    inserted, stale_skipped = db.ingest_messages_and_advance_cursor_with_status(
        source_path="/logs/codex.jsonl",
        session_id="s-005",
        provider="codex",
        messages=[
            {
                "role": "user",
                "markdown_text": "ingested msg",
                "source_message_id": "src-ing",
                "source_byte_offset": 700,
                "turn_id": "turn-10",
            }
        ],
        byte_offset=800,
        file_size=800,
        mtime_ns=123,
        generation=3,
    )
    assert stale_skipped is False
    assert len(inserted) == 1
    assert inserted[0]["source_path"] == "/logs/codex.jsonl"
    assert inserted[0]["source_generation"] == 3
    assert inserted[0]["source_byte_offset"] == 700
    assert inserted[0]["turn_id"] == "turn-10"


def test_migration_005_to_006_preserves_existing_rows_and_adds_ownership(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade_006.db"
    mig_dir = Path(__file__).resolve().parents[1] / "walk_bridge" / "migrations"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
    )
    for ver, name in [
        (1, "001_initial.sql"),
        (2, "002_cursor_generation_and_reconciliation.sql"),
        (3, "003_delivery_and_playback.sql"),
        (4, "004_outbox_submission_provenance.sql"),
        (5, "005_message_provenance.sql"),
    ]:
        conn.executescript((mig_dir / name).read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations VALUES (?, '2026-12-26T00:00:00+00:00')", (ver,))

    conn.execute(
        """
        INSERT INTO sessions (id, provider, external_session_id, source, cwd, title, created_at, updated_at)
        VALUES ('s-006', 'codex', 'ext-006', 'discovered', 'D:/repo', 'Legacy', '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00')
        """
    )
    conn.commit()
    conn.close()

    db = WalkDatabase(db_path)
    assert db.get_applied_migrations() == [1, 2, 3, 4, 5, 6]

    existing = db.get_session("s-006")
    assert existing is not None
    assert existing["title"] == "Legacy"
    assert existing["control_method"] == "external-read-only"
    assert existing["model"] == ""
    assert existing["execution_state"] == "idle"
    assert existing["current_turn_id"] == ""
    assert existing["controller_instance_id"] == ""

    direct = db.create_session(
        provider="codex",
        external_session_id="thread-direct-1",
        cwd="D:/work",
        title="Direct Codex",
        control_method="walk-app-server",
        model="gpt-5.4",
        execution_state="running",
        current_turn_id="turn-1",
        controller_instance_id="inst-1",
    )
    assert direct["control_method"] == "walk-app-server"
    assert direct["model"] == "gpt-5.4"
    assert direct["execution_state"] == "running"
    assert direct["current_turn_id"] == "turn-1"
    assert direct["controller_instance_id"] == "inst-1"

    updated = db.update_session(direct["id"], execution_state="idle", current_turn_id="")
    assert updated is not None
    assert updated["execution_state"] == "idle"
    assert updated["current_turn_id"] == ""


def test_outbox_claim_cas_and_state_transitions(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", external_session_id="ext-1", title="Outbox CAS")

    item = db.create_outbox_item(
        request_id="req-cas",
        session_id=sess["id"],
        expected_provider="codex",
        expected_external_session_id="ext-1",
        originating_message_id="m-0",
        pane_id="%5",
        binding_generation="g1",
        prompt_text="Check status",
        input_method="voice",
        cursor_offset_before=128,
    )
    assert item["status"] == "draft"
    assert item["input_method"] == "voice"
    assert item["cursor_offset_before"] == 128

    # Concurrent claim: only one caller wins draft -> submitting.
    results: list[bool] = []
    lock = threading.Lock()

    def _try_claim() -> None:
        won, _ = db.claim_outbox_for_submission("req-cas", pane_id="%5", binding_generation="g2")
        with lock:
            results.append(won)

    threads = [threading.Thread(target=_try_claim) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert results.count(True) == 1
    assert results.count(False) == 5

    missing_won, missing_row = db.claim_outbox_for_submission("does-not-exist")
    assert missing_won is False
    assert missing_row is None

    # Valid transitions: submitting -> unknown -> confirmed
    unk = db.transition_outbox_status("req-cas", "unknown", lpm_queue_id="q-9", error_text="timeout")
    assert unk["status"] == "unknown"
    assert unk["lpm_queue_id"] == "q-9"

    conf = db.transition_outbox_status(
        "req-cas",
        "confirmed",
        confirmed_source_message_id="src-turn-1",
    )
    assert conf["status"] == "confirmed"
    assert conf["confirmed_source_message_id"] == "src-turn-1"
    assert conf["confirmed_at"] is not None

    # Terminal confirmed cannot regress.
    with pytest.raises(ValueError, match="Invalid outbox status transition"):
        db.transition_outbox_status("req-cas", "failed", error_text="late")
    with pytest.raises(ValueError, match="Invalid outbox status transition"):
        db.transition_outbox_status("req-cas", "draft")

    # list_outbox_by_session filtering
    db.create_outbox_item(request_id="req-fail", session_id=sess["id"], prompt_text="Fail me")
    db.transition_outbox_status("req-fail", "failed", error_text="boom")
    assert [r["request_id"] for r in db.list_outbox_by_session(sess["id"], ["confirmed"])] == ["req-cas"]
    assert [r["request_id"] for r in db.list_outbox_by_session(sess["id"], ["failed"])] == ["req-fail"]
    assert db.list_outbox_by_session(sess["id"], []) == []


def test_authoritative_message_upgrade_and_auto_enqueue(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="codex", title="Authoritative Upgrade")

    # 1. Provisional assistant message + auto_enqueue_playback
    reconciled: list[dict] = []
    inserted = db.ingest_messages_and_advance_cursor(
        source_path="/tmp/codex.jsonl",
        session_id=sess["id"],
        provider="codex",
        messages=[
            {
                "role": "user",
                "markdown_text": "Hi",
                "source_message_id": "u1",
                "playback_eligible": True,
            },
            {
                "role": "assistant",
                "markdown_text": "Longer provisional draft text...",
                "speech_text": "Longer provisional draft text",
                "source_message_id": "codex:turn:t3",
                "is_authoritative": False,
                "playback_eligible": True,
            },
        ],
        byte_offset=100,
        file_size=100,
        mtime_ns=1,
        auto_enqueue_playback=True,
        reconciled_out=reconciled,
    )
    assert len(inserted) == 2
    assert reconciled == []
    a_msg = next(m for m in inserted if m["role"] == "assistant")
    u_msg = next(m for m in inserted if m["role"] == "user")
    assert db.get_playback_item(u_msg["id"]) is None
    pq = db.get_playback_item(a_msg["id"])
    assert pq is not None
    assert pq["content_version"] == 1

    db.apply_playback_ack(a_msg["id"], "progress", segment_index=1, offset_sec=5.5)

    # 2. Authoritative completion arrives with SHORTER text for same source_message_id.
    reconciled2: list[dict] = []
    inserted2, reconciled_ret, stale = db.ingest_messages_and_advance_cursor_with_reconciliation(
        source_path="/tmp/codex.jsonl",
        session_id=sess["id"],
        provider="codex",
        messages=[
            {
                "role": "assistant",
                "markdown_text": "Final short.",
                "speech_text": "Final short.",
                "source_message_id": "codex:turn:t3",
                "is_authoritative": True,
                "playback_eligible": True,
            }
        ],
        byte_offset=200,
        file_size=200,
        mtime_ns=2,
    )
    assert stale is False
    assert inserted2 == []
    assert len(reconciled_ret) == 1
    assert reconciled_ret[0]["id"] == a_msg["id"]
    assert reconciled_ret[0]["markdown_text"] == "Final short."
    assert reconciled_ret[0]["is_authoritative"] is True
    assert reconciled_ret[0]["content_version"] == 2

    pq_after = db.get_playback_item(a_msg["id"])
    assert pq_after is not None
    assert pq_after["content_version"] == 2
    assert pq_after["segment_index"] == 0
    assert pq_after["offset_sec"] == 0.0
    assert len(db.list_playback_queue()) == 1

    # 3. Old provisional representation arrives later -> MUST be ignored.
    inserted3, reconciled3, _ = db.ingest_messages_and_advance_cursor_with_reconciliation(
        source_path="/tmp/codex.jsonl",
        session_id=sess["id"],
        provider="codex",
        messages=[
            {
                "role": "assistant",
                "markdown_text": "Stale provisional overwrite attempt",
                "speech_text": "Stale provisional",
                "source_message_id": "codex:turn:t3",
                "is_authoritative": False,
                "playback_eligible": True,
            }
        ],
        byte_offset=300,
        file_size=300,
        mtime_ns=3,
    )
    assert inserted3 == []
    assert reconciled3 == []
    final_msg = db.get_message(a_msg["id"])
    assert final_msg is not None
    assert final_msg["markdown_text"] == "Final short."
    assert final_msg["content_version"] == 2


def test_playback_ack_manual_replay_segments_and_protected_paths(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sess = db.create_session(provider="claude", title="Playback & Segments")
    m1 = db.append_message(
        session_id=sess["id"],
        role="assistant",
        markdown_text="Answer 1",
        audio_path="/audio/m1_legacy.wav",
    )
    m2 = db.append_message(
        session_id=sess["id"],
        role="assistant",
        markdown_text="Answer 2",
        audio_path="/audio/m2_legacy.wav",
    )
    assert m1 is not None and m2 is not None

    # manual=False is INSERT OR IGNORE when already queued.
    q1 = db.enqueue_playback(m1["id"], manual=False)
    q1_dup = db.enqueue_playback(m1["id"], position=99, manual=False)
    assert q1_dup["position"] == q1["position"]

    # Non-completion acks must NOT set listened_at.
    for ev, kwargs in [
        ("started", {"segment_index": 0, "offset_sec": 0.0}),
        ("progress", {"segment_index": 0, "offset_sec": 2.5}),
        ("segment_completed", {"segment_index": 1, "offset_sec": 0.0}),
        ("interrupted", {"segment_index": 1, "offset_sec": 1.2}),
    ]:
        ack = db.apply_playback_ack(m1["id"], ev, **kwargs)
        assert ack is not None
        msg_now = db.get_message(m1["id"])
        assert msg_now is not None
        assert msg_now["listened_at"] is None
        if ev == "interrupted":
            assert ack["state"] == "paused"
            assert ack["interrupted_from_state"] == "playing"

    # Failed ack sets paused + error_text, no listened_at.
    failed_ack = db.apply_playback_ack(m1["id"], "failed", error_text="decode error")
    assert failed_ack is not None
    assert failed_ack["state"] == "paused"
    assert failed_ack["error_text"] == "decode error"
    assert db.get_message(m1["id"])["listened_at"] is None  # type: ignore[index]

    # answer_completed sets listened_at.
    done_ack = db.apply_playback_ack(m1["id"], "answer_completed", segment_index=1, offset_sec=4.0)
    assert done_ack is not None
    assert done_ack["state"] == "completed"
    assert db.get_message(m1["id"])["listened_at"] is not None  # type: ignore[index]

    # Segments & protected paths
    db.enqueue_playback(m2["id"], manual=False)
    db.upsert_playback_segment(
        message_id=m1["id"],
        content_version=1,
        mode="full",
        segment_index=0,
        segment_text="Completed seg",
        audio_path="/audio/m1_seg0.wav",
        duration_sec=3.0,
        status="ready",
    )
    db.upsert_playback_segment(
        message_id=m2["id"],
        content_version=1,
        mode="full",
        segment_index=0,
        segment_text="Old ver seg",
        audio_path="/audio/m2_v1_seg0.wav",
        status="ready",
    )
    db.upsert_playback_segment(
        message_id=m2["id"],
        content_version=2,
        mode="full",
        segment_index=0,
        segment_text="New ver seg",
        is_code=True,
        audio_path="/audio/m2_v2_seg0.wav",
        duration_sec=4.5,
        status="ready",
    )
    segs_v2 = db.list_playback_segments(m2["id"], 2, "full")
    assert len(segs_v2) == 1
    assert segs_v2[0]["is_code"] is True

    # Completed m1 paths are NOT protected; queued m2 paths ARE protected.
    protected = db.list_protected_audio_paths()
    assert "/audio/m2_v2_seg0.wav" in protected
    assert "/audio/m2_legacy.wav" in protected
    assert "/audio/m1_seg0.wav" not in protected
    assert "/audio/m1_legacy.wav" not in protected

    deleted = db.delete_stale_playback_segments(m2["id"], 2)
    assert deleted == 1
    assert len(db.list_playback_segments(m2["id"])) == 1

    # manual=True resets completed item back to queued with fresh position and incremented play_count.
    replayed = db.enqueue_playback(m1["id"], manual=True)
    assert replayed["state"] == "queued"
    assert replayed["segment_index"] == 0
    assert replayed["offset_sec"] == 0.0
    assert replayed["is_manual"] == 1
    assert replayed["play_count"] == 1
    assert replayed["position"] > q1["position"]
