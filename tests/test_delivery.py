"""Comprehensive offline synthetic tests for Task 1.4 Durable Pinned Reply Delivery."""

from __future__ import annotations

import json
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.database import WalkDatabase
from walk_bridge.delivery import DeliveryRequest, DeliveryService
from walk_bridge.lpm_client import LpmClient
from walk_bridge.session_registry import SessionRegistry


def _make_db(tmp_path: Path) -> WalkDatabase:
    cfg = BridgeConfig(data_dir=tmp_path / "data", db_path=tmp_path / "data" / "walk.db")
    cfg.ensure_dirs()
    db = WalkDatabase(cfg.db_path)
    db.init_schema()
    return db


def _write_layout(path: Path, projects: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"projects": projects}), encoding="utf-8-sig")


def _setup_verified_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pane_id: str = "pane-1",
    ext_id: str = "codex-A",
    send_handler=None,
    status_overrides: dict[str, Any] | None = None,
) -> tuple[WalkDatabase, dict[str, Any], SessionRegistry, LpmClient, list[list[str]]]:
    db = _make_db(tmp_path)
    session = db.create_session(
        provider="codex",
        external_session_id=ext_id,
        source="discovered",
        project="alpha",
        cwd="/alpha",
    )
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "alpha": {
                "tabs": [
                    {
                        "keptId": pane_id,
                        "historyKey": "hk-1",
                        "agentSession": {"provider": "codex", "sessionId": ext_id},
                    }
                ]
            }
        },
    )

    send_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        assert kwargs.get("shell", False) is False
        cmd_list = list(cmd)
        if len(cmd_list) >= 2 and cmd_list[1] == "status":
            st_entry: dict[str, Any] = {
                "key": f"codex_{pane_id}__{ext_id}",
                "value": "Running",
                "paneID": pane_id,
            }
            if status_overrides:
                st_entry.update(status_overrides)
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "appReachable": True,
                        "windowReady": True,
                        "projects": [{"name": "alpha", "statuses": [st_entry]}],
                    }
                ),
                stderr="",
            )
        if len(cmd_list) >= 2 and cmd_list[1] == "send":
            send_calls.append(cmd_list)
            if send_handler is not None:
                return send_handler(cmd_list, **kwargs)
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"ok": True, "queueId": f"q-{len(send_calls)}"}),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("walk_bridge.lpm_client.subprocess.run", fake_run)
    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=tmp_path / "lc",
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    return db, session, registry, client, send_calls


def test_create_pinned_request_idempotent_and_rejects_conflicting_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, session, registry, client, _ = _setup_verified_codex(tmp_path, monkeypatch)
    svc = DeliveryService(db, registry, client)

    req_id = str(uuid.uuid4())
    req = DeliveryRequest(
        request_id=req_id,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        originating_message_id="msg-0",
        expected_pane_id="pane-1",
        binding_generation="gen-1",
        prompt_text="Run pytest now",
        input_method="voice",
    )
    row1 = svc.create_pinned_request(req)
    assert row1["status"] == "draft"
    assert row1["input_method"] == "voice"

    # Idempotent on identical request_id
    row2 = svc.create_pinned_request(req)
    assert row2["request_id"] == req_id

    # Conflicting reuse (different prompt, session, provider, or external ID) raises ValueError
    with pytest.raises(ValueError, match="Conflicting reuse"):
        svc.create_pinned_request(
            request_id=req_id,
            session_id=session["id"],
            expected_provider="codex",
            expected_external_session_id="codex-A",
            expected_pane_id="pane-1",
            prompt_text="Different prompt!",
        )
    with pytest.raises(ValueError, match="Conflicting reuse"):
        svc.create_pinned_request(
            request_id=req_id,
            session_id=session["id"],
            expected_provider="claude",
            expected_external_session_id="codex-A",
            expected_pane_id="pane-1",
            prompt_text="Run pytest now",
        )
    with pytest.raises(ValueError, match="Conflicting reuse"):
        svc.create_pinned_request(
            request_id=req_id,
            session_id=session["id"],
            expected_provider="codex",
            expected_external_session_id="codex-OTHER",
            expected_pane_id="pane-1",
            prompt_text="Run pytest now",
        )


def test_concurrent_duplicate_request_id_claims_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, session, registry, client, send_calls = _setup_verified_codex(tmp_path, monkeypatch)
    svc = DeliveryService(db, registry, client)

    req_id = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_id,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="hello & echo $(whoami)\nline2",
    )

    barrier = threading.Barrier(2)
    results = []

    def worker():
        barrier.wait()
        results.append(svc.submit_request(req_id))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(send_calls) == 1
    assert send_calls[0][1:5] == ["send", "--json", "--", "pane-1"]
    assert send_calls[0][5] == "hello & echo $(whoami)\nline2"
    claimed_count = sum(1 for r in results if not r.already_claimed)
    dup_count = sum(1 for r in results if r.already_claimed)
    assert claimed_count == 1
    assert dup_count == 1
    # CLI exit 0 transitions to queued, NEVER confirmed
    assert db.get_outbox_item(req_id)["status"] == "queued"
    assert db.get_outbox_item(req_id)["lpm_queue_id"] == "q-1"


def test_cli_rejection_timeout_and_no_auto_retry_on_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. CLI rejection (e.g. lpm 0.8.4 notAgent) -> failed
    def reject_handler(cmd, **kwargs):
        return SimpleNamespace(
            returncode=2,
            stdout=json.dumps({"ok": False, "result": "notAgent"}),
            stderr="",
        )

    db, session, registry, client, send_calls = _setup_verified_codex(
        tmp_path, monkeypatch, send_handler=reject_handler
    )
    svc = DeliveryService(db, registry, client)
    r_fail = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=r_fail,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="hi",
    )
    res_fail = svc.submit_request(r_fail)
    assert res_fail.status == "failed"
    assert "notAgent" in res_fail.error_text
    assert db.get_outbox_item(r_fail)["status"] == "failed"

    # 2. Timeout -> unknown, and re-submitting NEVER auto-retries
    def timeout_handler(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 10)

    db2, session2, registry2, client2, send_calls2 = _setup_verified_codex(
        tmp_path / "t2", monkeypatch, send_handler=timeout_handler
    )
    svc2 = DeliveryService(db2, registry2, client2)
    r_unk = str(uuid.uuid4())
    svc2.create_pinned_request(
        request_id=r_unk,
        session_id=session2["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="hi",
    )
    res_unk = svc2.submit_request(r_unk)
    assert res_unk.status == "unknown"
    assert len(send_calls2) == 1

    res_retry = svc2.submit_request(r_unk)
    assert res_retry.already_claimed is True
    assert res_retry.status == "unknown"
    assert len(send_calls2) == 1


def test_astra_conflicting_session_id_and_target_change_block_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Astra repro: status on pane-1 carries sessionId="codex-B" while layout has codex-A
    db, session, registry, client, send_calls = _setup_verified_codex(
        tmp_path, monkeypatch, status_overrides={"sessionId": "codex-B"}
    )
    svc = DeliveryService(db, registry, client)
    req_id = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_id,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        expected_pane_id="pane-1",
        prompt_text="do not misroute",
    )
    res = svc.submit_request(req_id)
    assert res.status == "failed"
    assert send_calls == []
    assert "reused pane" in res.error_text.lower()

    # Target change during composition (expected_pane_id was pane-1, now resolved pane-2)
    db2, session2, registry2, client2, send_calls2 = _setup_verified_codex(
        tmp_path / "t2", monkeypatch, pane_id="pane-2"
    )
    svc2 = DeliveryService(db2, registry2, client2)
    req2 = str(uuid.uuid4())
    svc2.create_pinned_request(
        request_id=req2,
        session_id=session2["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        expected_pane_id="pane-1",
        prompt_text="pinned to pane-1",
    )
    res2 = svc2.submit_request(req2)
    assert res2.status == "failed"
    assert send_calls2 == []
    assert "pane-1" in res2.error_text


def test_no_headless_fallback_and_restart_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    # Antigravity Desktop session (never routes to lpm or headless)
    s_desk = db.create_session(
        provider="antigravity-desktop",
        external_session_id="agy-desk-1",
        source="discovered",
        project="alpha",
    )
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=tmp_path / "none.json",
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=tmp_path / "lc",
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"appReachable": True, "windowReady": True, "projects": []}),
            stderr="",
        ),
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    svc = DeliveryService(db, registry, client)

    r_desk = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=r_desk,
        session_id=s_desk["id"],
        expected_provider="antigravity-desktop",
        expected_external_session_id="agy-desk-1",
        prompt_text="hi desktop",
    )
    res = svc.submit_request(r_desk)
    assert res.status == "failed"

    # Simulate crash after claiming (status == 'submitting') -> recover_interrupted_submissions -> 'unknown'
    r_crash = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=r_crash,
        session_id=s_desk["id"],
        expected_provider="antigravity-desktop",
        expected_external_session_id="agy-desk-1",
        prompt_text="in flight at crash",
    )
    claimed, _ = db.claim_outbox_for_submission(r_crash)
    assert claimed is True

    recovered = svc.recover_interrupted_submissions()
    assert len(recovered) == 1
    assert recovered[0]["request_id"] == r_crash
    assert recovered[0]["status"] == "unknown"


def test_transcript_confirmation_offset_ordering_and_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, session, registry, client, _ = _setup_verified_codex(tmp_path, monkeypatch)
    # Seed source cursor at offset 500
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO source_cursors (
                source_path, session_id, provider, byte_offset, file_size, mtime_ns, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("/logs/codex-A.jsonl", session["id"], "codex", 500, 500, 1, "2026-12-27T00:00:00+00:00"),
        )

    svc = DeliveryService(db, registry, client)

    # Identical prompt text with two separate request_ids
    r1 = str(uuid.uuid4())
    r2 = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=r1,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="continue",
    )
    svc.create_pinned_request(
        request_id=r2,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="continue",
    )
    assert svc.submit_request(r1).status == "queued"
    assert svc.submit_request(r2).status == "queued"

    # 1. Historical identical prompt BEFORE cursor_offset_before=500 MUST be rejected
    confirmed_hist = svc.reconcile_transcript_user_messages(
        session["id"],
        [
            {
                "role": "user",
                "provider": "codex",
                "external_session_id": "codex-A",
                "content": "continue",
                "byte_offset": 200,
                "timestamp": "2099-01-01T00:00:00+00:00",
                "source_message_id": "hist-1",
            }
        ],
    )
    assert confirmed_hist == []

    # 2. Only ONE post-cursor message for TWO pending identical requests -> ambiguous, leave unconfirmed!
    confirmed_ambig = svc.reconcile_transcript_user_messages(
        session["id"],
        [
            {
                "role": "user",
                "provider": "codex",
                "external_session_id": "codex-A",
                "content": "continue",
                "byte_offset": 600,
                "timestamp": "2099-01-01T00:00:01+00:00",
                "source_message_id": "m-1",
            }
        ],
    )
    assert confirmed_ambig == []

    # 3. Both post-cursor messages observed in order -> both confirm 1-to-1
    confirmed_both = svc.reconcile_transcript_user_messages(
        session["id"],
        [
            {
                "role": "user",
                "provider": "codex",
                "external_session_id": "codex-A",
                "content": "continue",
                "byte_offset": 600,
                "timestamp": "2099-01-01T00:00:01+00:00",
                "source_message_id": "m-1",
            },
            {
                "role": "user",
                "provider": "codex",
                "external_session_id": "codex-A",
                "content": "continue",
                "byte_offset": 700,
                "timestamp": "2099-01-01T00:00:02+00:00",
                "source_message_id": "m-2",
            },
        ],
    )
    assert len(confirmed_both) == 2
    assert db.get_outbox_item(r1)["status"] == "confirmed"
    assert db.get_outbox_item(r1)["confirmed_source_message_id"] == "m-1"
    assert db.get_outbox_item(r2)["status"] == "confirmed"
    assert db.get_outbox_item(r2)["confirmed_source_message_id"] == "m-2"

    # 4. Provider without confirmation evidence leaves queued/unknown unconfirmed
    r3 = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=r3,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="unique prompt",
    )
    svc.submit_request(r3)
    assert svc.reconcile_transcript_user_messages(session["id"], []) == []
    assert db.get_outbox_item(r3)["status"] == "queued"


def test_astra_generic_pane_status_blocks_delivery_and_preserves_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, session, registry, client, send_calls = _setup_verified_codex(
        tmp_path,
        monkeypatch,
        ext_id="conversation-A",
        status_overrides={"key": "codex_pane-1", "value": "Running"},
    )
    svc = DeliveryService(db, registry, client)
    req_id = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_id,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="conversation-A",
        expected_pane_id="pane-1",
        prompt_text="preserve this prompt text",
    )
    res = svc.submit_request(req_id)
    assert res.status == "failed"
    assert send_calls == []
    assert "cannot be verified" in res.error_text.lower()
    saved = db.get_outbox_item(req_id)
    assert saved is not None
    assert saved["status"] == "failed"
    assert saved["prompt_text"] == "preserve this prompt text"


def test_pre_submission_message_and_generation_replacement_cannot_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, session, registry, client, _ = _setup_verified_codex(tmp_path, monkeypatch)
    # Cursor starts at generation=2, offset=300
    db.upsert_source_cursor(
        source_path="/logs/codex-A.jsonl",
        session_id=session["id"],
        provider="codex",
        byte_offset=300,
        file_size=300,
        mtime_ns=1,
        generation=2,
    )
    svc = DeliveryService(db, registry, client)

    req_id = str(uuid.uuid4())
    draft = svc.create_pinned_request(
        request_id=req_id,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="deploy now",
    )
    assert draft["cursor_offset_before"] == 300
    assert draft["cursor_generation_before"] == 2
    assert draft["submitted_at"] is None

    # Advance cursor to offset=450 before actual submission claim
    db.upsert_source_cursor(
        source_path="/logs/codex-A.jsonl",
        session_id=session["id"],
        provider="codex",
        byte_offset=450,
        file_size=450,
        mtime_ns=2,
        generation=2,
    )
    res = svc.submit_request(req_id)
    assert res.status == "queued"
    queued = db.get_outbox_item(req_id)
    assert queued is not None
    assert queued["cursor_offset_before"] == 450
    assert queued["cursor_generation_before"] == 2
    assert queued["submitted_at"] is not None

    # 1. Message created AFTER draft creation but BEFORE submitted_at -> CANNOT confirm!
    confirmed_early = svc.reconcile_transcript_user_messages(
        session["id"],
        [
            {
                "session_id": session["id"],
                "provider": "codex",
                "external_session_id": "codex-A",
                "role": "user",
                "prompt_text": "deploy now",
                "source_generation": 2,
                "byte_offset": 500,
                "created_at": draft["created_at"],
                "source_message_id": "early-msg",
            }
        ],
    )
    assert confirmed_early == []
    assert db.get_outbox_item(req_id)["status"] == "queued"

    # 2. Source generation replacement (source_generation=3 != cursor_generation_before=2) -> CANNOT confirm!
    confirmed_new_gen = svc.reconcile_transcript_user_messages(
        session["id"],
        [
            {
                "session_id": session["id"],
                "provider": "codex",
                "external_session_id": "codex-A",
                "role": "user",
                "prompt_text": "deploy now",
                "source_generation": 3,
                "byte_offset": 500,
                "created_at": "2099-01-01T00:00:00+00:00",
                "source_message_id": "new-gen-msg",
            }
        ],
    )
    assert confirmed_new_gen == []
    assert db.get_outbox_item(req_id)["status"] == "queued"

    # 3. Matching generation=2, byte_offset >= 450, created_at >= submitted_at -> confirms!
    confirmed_ok = svc.reconcile_transcript_user_messages(
        session["id"],
        [
            {
                "session_id": session["id"],
                "provider": "codex",
                "external_session_id": "codex-A",
                "role": "user",
                "prompt_text": "deploy now",
                "source_generation": 2,
                "byte_offset": 460,
                "created_at": "2099-01-01T00:00:01+00:00",
                "source_message_id": "ok-msg",
            }
        ],
    )
    assert len(confirmed_ok) == 1
    assert db.get_outbox_item(req_id)["status"] == "confirmed"
    assert db.get_outbox_item(req_id)["confirmed_source_message_id"] == "ok-msg"


def test_reconcile_persisted_user_messages_restart_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, session, registry, client, _ = _setup_verified_codex(tmp_path, monkeypatch)
    svc = DeliveryService(db, registry, client)

    req_id = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_id,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="recover me",
    )
    assert svc.submit_request(req_id).status == "queued"

    # Simulate persisted user message ingested before crash (with durable provenance)
    db.append_message(
        session_id=session["id"],
        role="user",
        markdown_text="recover me",
        source_message_id="persisted-u-1",
        created_at="2099-01-01T00:00:05+00:00",
        source_path="/logs/codex-A.jsonl",
        source_generation=1,
        source_byte_offset=100,
        turn_id="turn-1",
    )

    # Simulate restart: new DeliveryService instance calls reconcile_persisted_user_messages()
    svc2 = DeliveryService(db, SessionRegistry(db=db, lpm_client=client), client)
    confirmed = svc2.reconcile_persisted_user_messages()
    assert len(confirmed) == 1
    assert confirmed[0]["request_id"] == req_id
    assert confirmed[0]["status"] == "confirmed"
    assert confirmed[0]["confirmed_source_message_id"] == "persisted-u-1"

    # Repeated restart recovery is idempotent (already confirmed -> no duplicate confirmations)
    assert svc2.reconcile_persisted_user_messages() == []


def test_reconcile_persisted_user_messages_generation_mismatch_and_provenance_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra repro + provenance guards for DeliveryService.reconcile_persisted_user_messages()."""
    db, session, registry, client, _ = _setup_verified_codex(tmp_path, monkeypatch)
    log_path = "/logs/codex-A.jsonl"
    db.upsert_source_cursor(
        source_path=log_path,
        session_id=session["id"],
        provider="codex",
        byte_offset=200,
        file_size=200,
        mtime_ns=1,
        generation=1,
    )
    svc = DeliveryService(db, registry, client)

    # 1. Astra repro: cursor at generation 1 -> queue request -> transcript replaced with generation 2
    req_gen = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_gen,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="generation check",
    )
    assert svc.submit_request(req_gen).status == "queued"

    db.ingest_messages_and_advance_cursor_with_status(
        source_path=log_path,
        session_id=session["id"],
        provider="codex",
        messages=[
            {
                "role": "user",
                "markdown_text": "generation check",
                "source_message_id": "gen2-msg",
                "created_at": "2099-01-01T00:00:05+00:00",
                "source_byte_offset": 250,
            }
        ],
        byte_offset=300,
        file_size=300,
        mtime_ns=2,
        generation=2,
        expected_generation=1,
        was_replaced=True,
    )
    svc_restart = DeliveryService(db, SessionRegistry(db=db, lpm_client=client), client)
    assert svc_restart.reconcile_persisted_user_messages() == []
    assert db.get_outbox_item(req_gen)["status"] == "queued"

    # 2. Historical identical prompt (offset < cursor_offset_before) must NOT confirm on restart
    req_hist = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_hist,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="historical prompt",
    )
    assert svc.submit_request(req_hist).status == "queued"
    db.append_message(
        session_id=session["id"],
        role="user",
        markdown_text="historical prompt",
        source_message_id="hist-persisted",
        created_at="2099-01-01T00:00:05+00:00",
        source_path=log_path,
        source_generation=2,
        source_byte_offset=100,
    )
    assert svc_restart.reconcile_persisted_user_messages() == []
    assert db.get_outbox_item(req_hist)["status"] == "queued"

    # 3. Missing provenance (source_generation=0 / source_byte_offset=-1 / empty source_path) must NOT confirm
    req_missing = str(uuid.uuid4())
    svc.create_pinned_request(
        request_id=req_missing,
        session_id=session["id"],
        expected_provider="codex",
        expected_external_session_id="codex-A",
        prompt_text="missing provenance",
    )
    assert svc.submit_request(req_missing).status == "queued"
    db.append_message(
        session_id=session["id"],
        role="user",
        markdown_text="missing provenance",
        source_message_id="no-prov-persisted",
        created_at="2099-01-01T00:00:05+00:00",
    )
    assert svc_restart.reconcile_persisted_user_messages() == []
    assert db.get_outbox_item(req_missing)["status"] == "queued"

    # 4. Valid matching generation=2, byte_offset >= 300, created_at >= submitted_at recovers on restart
    db.append_message(
        session_id=session["id"],
        role="user",
        markdown_text="missing provenance",
        source_message_id="valid-prov-persisted",
        created_at="2099-01-01T00:00:06+00:00",
        source_path=log_path,
        source_generation=2,
        source_byte_offset=350,
    )
    recovered = svc_restart.reconcile_persisted_user_messages()
    assert len(recovered) == 1
    assert recovered[0]["request_id"] == req_missing
    assert recovered[0]["status"] == "confirmed"
    assert recovered[0]["confirmed_source_message_id"] == "valid-prov-persisted"
