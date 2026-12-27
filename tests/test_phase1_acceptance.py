"""Offline Phase 1 end-to-end acceptance test (CodeWalker Tasks 1.1-1.5).

Verifies the full 10-step multi-session scenario without live CLIs, models, or network:
1. Codex conversation A produces an answer (ingested via SessionWatcher -> SQLite + playback_queue).
2. Walk begins playing A (prepare_segment + ack_started).
3. Claude conversation B completes -> enters pending playback_queue behind A without interrupting A
   or changing selected_session_id.
4. User begins dictating a voice reply pinned to A (slow async STT).
5. During transcription, Codex conversation C becomes active (store.set_active(C.id)).
6. The user's reply remains pinned to A (NOT C).
7. Delivery occurs via DeliveryService ONLY if A is freshly verified:
   - verified A -> outbox 'queued' on A's pane
   - unverified A -> outbox 'failed', zero lpm send, zero headless fallback
8. B remains queued in playback_queue.
9. Zero answers lost, duplicated, or redirected; listened_at on A remains None until ack_answer_completed(A).
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import walk_bridge.lpm_client as lpm_client_mod
from walk_bridge.config import BridgeConfig
from walk_bridge.delivery import DeliveryService
from walk_bridge.lpm_client import LpmClient, LpmSendError
from walk_bridge.router import WalkRouter
from walk_bridge.server import create_app
from walk_bridge.session_registry import SessionRegistry

from conftest import FakeAdapter, FakeTTS


def _write_codex_line(path: Path, obj: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


def _write_claude_line(path: Path, obj: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


def _configure_fake_lpm(
    router: WalkRouter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_panes: list[dict[str, str]],
    sent_calls: list[tuple[str, str]],
) -> LpmClient:
    """Wire a deterministic offline LpmClient + SessionRegistry into router."""
    fake_lpm_exe = tmp_path / "lpm-cli.exe"
    fake_lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    checkpoints_path = tmp_path / "agent-checkpoints.json"
    agy_bindings_dir = tmp_path / "agy-bindings"
    lifecycle_dir = tmp_path / "lifecycle-bindings"
    legacy_dir = tmp_path / "agy-tabs"
    for d in (agy_bindings_dir, lifecycle_dir, legacy_dir):
        d.mkdir(parents=True, exist_ok=True)

    tabs_payload = [
        {
            "keptId": p["pane_id"],
            "agentSession": {"provider": p["provider"], "sessionId": p["external_id"]},
        }
        for p in live_panes
    ]
    layout_path.write_text(
        json.dumps({"projects": [{"name": "demo-project", "tabs": tabs_payload}]}),
        encoding="utf-8",
    )

    client = LpmClient(
        lpm_exe=fake_lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=checkpoints_path,
        agy_bindings_dir=agy_bindings_dir,
        lifecycle_bindings_dir=lifecycle_dir,
        legacy_agy_tabs_dir=legacy_dir,
    )

    def fake_fetch_status() -> dict[str, Any]:
        statuses = []
        for p in live_panes:
            prefix = "codex" if p["provider"] == "codex" else "claude_code"
            statuses.append(
                {
                    "key": f"{prefix}_{p['pane_id']}",
                    "value": "Waiting",
                    "paneID": p["pane_id"],
                    "provider": p["provider"],
                    "sessionId": p["external_id"],
                }
            )
        return {
            "appReachable": True,
            "windowReady": True,
            "projects": [{"name": "demo-project", "statuses": statuses}],
        }

    def fake_send_to_pane(pane_id: str, text: str, *, now: bool = False) -> dict[str, Any]:
        if not any(p["pane_id"] == pane_id for p in live_panes):
            raise LpmSendError(f"Pane {pane_id} not live")
        sent_calls.append((pane_id, text))
        return {"ok": True, "queueId": f"q-{len(sent_calls)}"}

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if "status" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps(fake_fetch_status()), stderr="")
        if "send" in cmd:
            sep_idx = cmd.index("--")
            pane_id = cmd[sep_idx + 1]
            text = cmd[sep_idx + 2]
            res = fake_send_to_pane(pane_id, text)
            return SimpleNamespace(returncode=0, stdout=json.dumps(res), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(lpm_client_mod.subprocess, "run", fake_subprocess_run)
    client.fetch_status = fake_fetch_status  # type: ignore[method-assign]
    client.send_to_pane = fake_send_to_pane  # type: ignore[method-assign]

    registry = SessionRegistry(db=router.store.db, lpm_client=client)
    router.live_registry = registry
    router.delivery = DeliveryService(router.store.db, registry, lpm_client=client)
    return client


def test_phase1_acceptance_scenario(
    isolated_config: BridgeConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = WalkRouter(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    fake_codex = FakeAdapter("codex", reply="Headless Codex should never run.")
    fake_claude = FakeAdapter("claude", reply="Headless Claude should never run.")
    router.tts = fake_tts  # type: ignore[assignment]
    router.playback.tts = fake_tts
    router.watcher.tts = fake_tts  # type: ignore[assignment]
    router.adapters["codex"] = fake_codex  # type: ignore[assignment]
    router.adapters["claude"] = fake_claude  # type: ignore[assignment]

    # Prepare synthetic transcripts for Codex A, Claude B, and Codex C.
    codex_a_ext = "aaaaaaaa-1111-1111-1111-111111111111"
    codex_c_ext = "cccccccc-3333-3333-3333-333333333333"
    claude_b_ext = "bbbbbbbb-2222-2222-2222-222222222222"

    codex_a_file = isolated_config.codex_sessions_dir / f"rollout-{codex_a_ext}.jsonl"
    codex_c_file = isolated_config.codex_sessions_dir / f"rollout-{codex_c_ext}.jsonl"
    claude_proj = isolated_config.claude_projects_dir / "demo-project"
    claude_proj.mkdir(parents=True, exist_ok=True)
    claude_b_file = claude_proj / f"{claude_b_ext}.jsonl"

    _write_codex_line(
        codex_a_file,
        {"type": "session_meta", "payload": {"id": codex_a_ext, "cwd": str(isolated_config.default_cwd)}},
    )
    _write_codex_line(
        codex_a_file,
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-a-0", "last_agent_message": "Seed A."}},
    )
    _write_codex_line(
        codex_c_file,
        {"type": "session_meta", "payload": {"id": codex_c_ext, "cwd": str(isolated_config.default_cwd)}},
    )
    _write_codex_line(
        codex_c_file,
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-c-0", "last_agent_message": "Seed C."}},
    )
    _write_claude_line(
        claude_b_file,
        {
            "type": "assistant",
            "uuid": "claude-seed-0",
            "sessionId": claude_b_ext,
            "cwd": str(isolated_config.default_cwd),
            "message": {
                "id": "msg-b-0",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Seed B."}],
            },
        },
    )

    # First discovery seeds cursors silently without auto-queueing historical turns.
    asyncio.run(router.watcher._scan_once())
    assert router.playback.list_queue() == []

    sess_a = router.store.db.get_session_by_external("codex", codex_a_ext)
    sess_b = router.store.db.get_session_by_external("claude", claude_b_ext)
    sess_c = router.store.db.get_session_by_external("codex", codex_c_ext)
    assert sess_a is not None and sess_b is not None and sess_c is not None

    # Set initial Walk selection to A.
    router.store.set_active(sess_a["id"])
    assert router.store.active_session_id == sess_a["id"]

    # Step 1: Codex conversation A produces an answer -> ingested into SQLite + auto-queued.
    _write_codex_line(
        codex_a_file,
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn-a-1",
                "last_agent_message": "Answer A is ready for playback.",
            },
        },
    )
    asyncio.run(router.watcher._scan_once())

    msgs_a = router.store.db.list_messages(sess_a["id"])
    msg_a = [m for m in msgs_a if "Answer A is ready" in m["markdown_text"]][0]
    assert msg_a["listened_at"] is None
    queue_after_a = router.playback.list_queue()
    assert [q["message_id"] for q in queue_after_a] == [msg_a["id"]]
    assert queue_after_a[0]["state"] == "queued"

    # Step 2: Walk begins playing A (prepare_segment + ack_started).
    seg_a0 = router.playback.prepare_segment(msg_a["id"], 0)
    assert seg_a0 is not None and seg_a0["status"] == "ready"
    assert Path(seg_a0["audio_path"]).exists()
    started_a = router.playback.ack_started(msg_a["id"], segment_index=0)
    assert started_a is not None and started_a["state"] == "playing"
    assert router.store.db.get_message(msg_a["id"])["listened_at"] is None  # type: ignore[index]

    # Step 3: Claude conversation B completes -> enters pending playback_queue behind A
    # without interrupting A or changing selected_session_id.
    _write_claude_line(
        claude_b_file,
        {
            "type": "assistant",
            "uuid": "claude-b-1",
            "sessionId": claude_b_ext,
            "cwd": str(isolated_config.default_cwd),
            "message": {
                "id": "msg-b-1",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Answer B completed in background."}],
            },
        },
    )
    asyncio.run(router.watcher._scan_once())

    assert router.store.active_session_id == sess_a["id"]
    msgs_b = router.store.db.list_messages(sess_b["id"])
    msg_b = [m for m in msgs_b if "Answer B completed" in m["markdown_text"]][0]

    queue_after_b = router.playback.list_queue()
    assert [q["message_id"] for q in queue_after_b] == [msg_a["id"], msg_b["id"]]
    assert queue_after_b[0]["state"] == "playing"
    assert queue_after_b[1]["state"] == "queued"

    # Steps 4-7 (Case 1: A is freshly verified):
    # User begins dictating a voice reply pinned to A (slow async STT).
    # During transcription, Codex conversation C becomes active (store.set_active(C.id)).
    sent_calls: list[tuple[str, str]] = []
    live_panes = [
        {"pane_id": "pane-A", "provider": "codex", "external_id": codex_a_ext},
        {"pane_id": "pane-C", "provider": "codex", "external_id": codex_c_ext},
    ]
    _configure_fake_lpm(router, tmp_path, monkeypatch, live_panes=live_panes, sent_calls=sent_calls)

    stt_entered = threading.Event()
    allow_stt_finish = threading.Event()

    class SlowFakeSTT:
        def transcribe_bytes(self, audio_bytes: bytes, filename: str = "clip.webm") -> str:
            stt_entered.set()
            assert allow_stt_finish.wait(timeout=3.0), "Timed out waiting for concurrent set_active(C)"
            return "Please run the follow-up check on A."

    router.stt = SlowFakeSTT()  # type: ignore[assignment]

    async def run_pinned_voice_while_c_becomes_active() -> Any:
        voice_task = asyncio.create_task(
            router.handle_voice_turn(
                b"FAKE_AUDIO",
                filename="clip.webm",
                session_id=None,  # relies on pinning active_session_id (A) BEFORE STT
                request_id="req-voice-pinned-a",
            )
        )
        # Wait until STT has started (after target_session_id was pinned to A)
        while not stt_entered.is_set():
            await asyncio.sleep(0.005)
        # Switch active session to C while STT is still running
        router.store.set_active(sess_c["id"])
        assert router.store.active_session_id == sess_c["id"]
        allow_stt_finish.set()
        return await voice_task

    out_verified = asyncio.run(run_pinned_voice_while_c_becomes_active())
    assert out_verified.error == ""
    assert out_verified.session_id == sess_a["id"]
    assert "Queued in lpm" in out_verified.reply_text
    assert sent_calls == [("pane-A", "Please run the follow-up check on A.")]
    assert fake_codex.calls == []
    assert fake_claude.calls == []

    outbox_verified = router.store.db.get_outbox_item("req-voice-pinned-a")
    assert outbox_verified is not None
    assert outbox_verified["session_id"] == sess_a["id"]
    assert outbox_verified["pane_id"] == "pane-A"
    assert outbox_verified["status"] == "queued"

    # Steps 4-7 (Case 2: A becomes unverified while C is active and verified):
    # DeliveryService must fail cleanly with zero lpm send and zero headless fallback.
    live_panes[:] = [
        {"pane_id": "pane-C", "provider": "codex", "external_id": codex_c_ext},
    ]
    _configure_fake_lpm(router, tmp_path, monkeypatch, live_panes=live_panes, sent_calls=sent_calls)

    stt_entered.clear()
    allow_stt_finish.clear()

    async def run_unverified_a_voice_turn() -> Any:
        voice_task = asyncio.create_task(
            router.handle_voice_turn(
                b"FAKE_AUDIO_2",
                filename="clip.webm",
                session_id=sess_a["id"],  # explicitly pinned to A even though active is C
                request_id="req-voice-unverified-a",
            )
        )
        while not stt_entered.is_set():
            await asyncio.sleep(0.005)
        allow_stt_finish.set()
        return await voice_task

    out_unverified = asyncio.run(run_unverified_a_voice_turn())
    assert out_unverified.session_id == sess_a["id"]
    assert out_unverified.error != ""
    # No new lpm send calls and no headless fallback
    assert len(sent_calls) == 1
    assert fake_codex.calls == []
    assert fake_claude.calls == []

    outbox_unverified = router.store.db.get_outbox_item("req-voice-unverified-a")
    assert outbox_unverified is not None
    assert outbox_unverified["session_id"] == sess_a["id"]
    assert outbox_unverified["status"] == "failed"

    # Steps 8-9: B remains queued in playback_queue; zero answers lost/duplicated;
    # listened_at on A remains None until ack_answer_completed(A).
    q_before_ack = router.playback.list_queue()
    assert [q["message_id"] for q in q_before_ack] == [msg_a["id"], msg_b["id"]]
    assert q_before_ack[1]["state"] == "queued"
    assert router.store.db.get_message(msg_a["id"])["listened_at"] is None  # type: ignore[index]

    # Partial progress does not mark A listened
    router.playback.ack_progress(msg_a["id"], 0, 2.5)
    assert router.store.db.get_message(msg_a["id"])["listened_at"] is None  # type: ignore[index]

    # Explicit completion ack marks A listened and leaves B queued as next item
    completed_a = router.playback.ack_answer_completed(msg_a["id"])
    assert completed_a is not None and completed_a["state"] == "completed"
    assert router.store.db.get_message(msg_a["id"])["listened_at"] is not None  # type: ignore[index]

    next_item = router.playback.next_item()
    assert next_item is not None and next_item["message_id"] == msg_b["id"]
    assert next_item["state"] == "queued"


def test_server_accepts_optional_session_id_and_request_id(
    isolated_config: BridgeConfig,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(isolated_config)
    captured = capsys.readouterr().out
    match = re.search(r"Password:\s+(\S+)", captured)
    assert match is not None
    auth_header = "Basic " + base64.b64encode(f"walk:{match.group(1)}".encode()).decode()

    with TestClient(app) as client:
        s1 = client.post(
            "/api/sessions/new",
            json={"backend": "codex", "title": "Session One"},
            headers={"Authorization": auth_header},
        ).json()["active_session"]["id"]
        s2 = client.post(
            "/api/sessions/new",
            json={"backend": "claude", "title": "Session Two"},
            headers={"Authorization": auth_header},
        ).json()["active_session"]["id"]

        # Active is s2, but /api/text-turn pins session_id=s1
        resp = client.post(
            "/api/text-turn",
            json={
                "text": "   ",
                "speak": False,
                "session_id": s1,
                "request_id": "req-http-1",
            },
            headers={"Authorization": auth_header},
        )
        assert resp.status_code == 200
        assert resp.json()["session_id"] == s1
        assert resp.json()["backend"] == "codex"

        # /api/voice-turn also accepts optional session_id and request_id Form fields
        resp_voice = client.post(
            "/api/voice-turn",
            files={"audio": ("clip.webm", b"not-real-audio", "audio/webm")},
            data={"session_id": s1, "request_id": "req-http-voice-1"},
            headers={"Authorization": auth_header},
        )
        assert resp_voice.status_code == 200
        assert resp_voice.json()["session_id"] == s1
        assert s2 != s1


def test_pre_live_end_to_end_acceptance_18_steps(
    isolated_config: BridgeConfig,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(isolated_config)
    captured = capsys.readouterr().out
    match = re.search(r"Password:\s+(\S+)", captured)
    assert match is not None
    auth_header = "Basic " + base64.b64encode(f"walk:{match.group(1)}".encode()).decode()

    router: WalkRouter = app.state.router
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    router.tts = fake_tts  # type: ignore[assignment]
    router.playback.tts = fake_tts
    router.watcher.tts = fake_tts  # type: ignore[assignment]
    # Prevent background polling loop from racing with deterministic _scan_once() steps.
    monkeypatch.setattr(router.watcher, "start", lambda: None)

    codex_a_ext = "aaaaaaaa-4444-4444-4444-444444444444"
    codex_a_file = isolated_config.codex_sessions_dir / f"rollout-{codex_a_ext}.jsonl"
    _write_codex_line(
        codex_a_file,
        {"type": "session_meta", "payload": {"id": codex_a_ext, "cwd": str(isolated_config.default_cwd)}},
    )
    _write_codex_line(
        codex_a_file,
        {
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "turn-seed", "last_agent_message": "Baseline seed."},
        },
    )

    with TestClient(app) as client:
        # 1. Baseline cursor seed
        asyncio.run(router.watcher._scan_once())
        sess_a = router.store.db.get_session_by_external("codex", codex_a_ext)
        assert sess_a is not None

        # 2-3. Append long completed answer (>1500 chars, multi-segment) and scan
        long_para_1 = "First detailed paragraph explaining the architecture and verification flow. " * 10
        long_para_2 = "Second detailed paragraph covering segmented audio caching and delivery confirmation. " * 10
        long_para_3 = "Third detailed paragraph confirming zero truncation across the full reply. " * 10
        long_answer = f"{long_para_1.strip()}\n\n{long_para_2.strip()}\n\n{long_para_3.strip()}"
        assert len(long_answer) > 1500

        _write_codex_line(
            codex_a_file,
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn-long-1",
                    "last_agent_message": long_answer,
                },
            },
        )
        asyncio.run(router.watcher._scan_once())

        msgs_after_answer = router.store.db.list_messages(sess_a["id"])
        answer_msgs = [m for m in msgs_after_answer if "First detailed paragraph" in m["markdown_text"]]
        assert len(answer_msgs) == 1
        msg_a = answer_msgs[0]
        msg_id = msg_a["id"]
        content_version = int(msg_a["content_version"])

        # 4. Unauthenticated GET /api/playback -> 401
        assert client.get("/api/playback").status_code == 401

        # 5. Authenticated GET /api/playback finds item
        pb_res = client.get("/api/playback", headers={"Authorization": auth_header})
        assert pb_res.status_code == 200
        pb_data = pb_res.json()
        assert pb_data["current"] is not None
        assert pb_data["current"]["message_id"] == msg_id
        total_segments = int(pb_data["current"]["total_segments"])
        assert total_segments > 1
        mode = pb_data["current"]["mode"]

        # 6-7. Fetch EVERY segment metadata & audio bytes via authenticated HTTP; listened_at stays None
        for idx in range(total_segments):
            seg_meta_res = client.get(
                f"/api/playback/{msg_id}/segments/{idx}",
                params={"content_version": content_version, "mode": mode},
                headers={"Authorization": auth_header},
            )
            assert seg_meta_res.status_code == 200
            seg_meta = seg_meta_res.json()
            assert seg_meta["status"] == "ready"
            assert seg_meta["segment_index"] == idx
            assert seg_meta["total_segments"] == total_segments

            audio_res = client.get(
                seg_meta["audio_url"],
                headers={"Authorization": auth_header},
            )
            assert audio_res.status_code == 200
            assert audio_res.headers["content-type"].startswith("audio/mpeg")
            assert audio_res.content == b"FAKE_MP3"

        assert router.store.db.get_message(msg_id)["listened_at"] is None  # type: ignore[index]

        # 8. Stale content_version ack returns 409
        stale_res = client.post(
            f"/api/playback/{msg_id}/ack",
            json={"event": "started", "segment_index": 0, "content_version": content_version + 99},
            headers={"Authorization": auth_header},
        )
        assert stale_res.status_code == 409

        # 9-11. Send started, segment_completed..., answer_completed in order; listened_at set ONLY at end
        ack_start = client.post(
            f"/api/playback/{msg_id}/ack",
            json={"event": "started", "segment_index": 0, "content_version": content_version},
            headers={"Authorization": auth_header},
        )
        assert ack_start.status_code == 200
        assert router.store.db.get_message(msg_id)["listened_at"] is None  # type: ignore[index]

        for idx in range(total_segments):
            ack_seg = client.post(
                f"/api/playback/{msg_id}/ack",
                json={"event": "segment_completed", "segment_index": idx, "content_version": content_version},
                headers={"Authorization": auth_header},
            )
            assert ack_seg.status_code == 200
            assert router.store.db.get_message(msg_id)["listened_at"] is None  # type: ignore[index]

        ack_done = client.post(
            f"/api/playback/{msg_id}/ack",
            json={"event": "answer_completed", "content_version": content_version},
            headers={"Authorization": auth_header},
        )
        assert ack_done.status_code == 200
        assert ack_done.json()["item"]["state"] == "completed"
        assert router.store.db.get_message(msg_id)["listened_at"] is not None  # type: ignore[index]

        # 12-13. Introduce active conversation B while pinning reply to A, with verified live identity for A
        sess_b = router.store.create_session(backend="claude", title="Active B")
        router.store.set_active(sess_b.id)
        assert router.store.active_session_id == sess_b.id

        sent_calls: list[tuple[str, str]] = []
        _configure_fake_lpm(
            router,
            tmp_path,
            monkeypatch,
            live_panes=[{"pane_id": "pane-A", "provider": "codex", "external_id": codex_a_ext}],
            sent_calls=sent_calls,
        )
        # Keep watcher wired to the updated DeliveryService
        router.watcher.delivery_service = router.delivery

        # 14. Submit unique reply pinned to A via /api/text-turn
        unique_prompt = "Verify pinned reply to A after full playback."
        turn_res = client.post(
            "/api/text-turn",
            json={
                "text": unique_prompt,
                "speak": False,
                "session_id": sess_a["id"],
                "request_id": "req-e2e-18-1",
            },
            headers={"Authorization": auth_header},
        )
        assert turn_res.status_code == 200
        turn_data = turn_res.json()
        assert turn_data["session_id"] == sess_a["id"]
        assert turn_data["error"] == ""
        assert sent_calls == [("pane-A", unique_prompt)]

        outbox_queued = router.store.db.get_outbox_item("req-e2e-18-1")
        assert outbox_queued is not None
        assert outbox_queued["status"] == "queued"

        # 15-17. Append matching event_msg:item_completed UserMessage to A's transcript and run watcher._scan_once()
        _write_codex_line(
            codex_a_file,
            {
                "type": "event_msg",
                "timestamp": "2099-01-01T00:00:00Z",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "turn-user-followup",
                    "item": {
                        "type": "UserMessage",
                        "id": "u-msg-e2e-1",
                        "content": [{"type": "text", "text": unique_prompt}],
                    },
                },
            },
        )
        asyncio.run(router.watcher._scan_once())

        outbox_confirmed = router.store.db.get_outbox_item("req-e2e-18-1")
        assert outbox_confirmed is not None
        assert outbox_confirmed["status"] == "confirmed"

        # 18. Zero duplicate outgoing or incoming messages
        assert len(sent_calls) == 1
        assert len(router.store.db.list_outbox(sess_a["id"])) == 1
        final_msgs = router.store.db.list_messages(sess_a["id"])
        assert len([m for m in final_msgs if "First detailed paragraph" in m["markdown_text"]]) == 1
        assert len([m for m in final_msgs if m["role"] == "user" and unique_prompt in m["markdown_text"]]) == 1
