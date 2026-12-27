"""Unit tests for Kokoro silence trimming, speech formatting, and Codex writer preflight/retry."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from walk_bridge.controllers.base import ControllerError
from walk_bridge.server import create_app


def _load_trim_fn():
    """Import _trim_and_join_chunks from kokoro_worker without requiring torch/kokoro."""
    fake_kokoro = types.ModuleType("kokoro")
    fake_kokoro.KPipeline = object  # type: ignore[attr-defined]
    fake_sf = types.ModuleType("soundfile")
    fake_sf.write = lambda *a, **kw: None  # type: ignore[attr-defined]

    saved = {k: sys.modules.get(k) for k in ("kokoro", "soundfile")}
    sys.modules["kokoro"] = fake_kokoro
    sys.modules["soundfile"] = fake_sf
    try:
        worker_path = Path(__file__).resolve().parent.parent / "walk_bridge" / "kokoro_worker.py"
        spec = importlib.util.spec_from_file_location("kokoro_worker_test", worker_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod._trim_and_join_chunks
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_kokoro_trim_and_join_removes_long_paragraph_gaps():
    np = pytest.importorskip("numpy")
    trim_and_join = _load_trim_fn()
    sr = 24000
    # Simulate two Kokoro chunks each with 360ms lead silence, 300ms speech, and 560ms trail silence.
    tone = np.full(int(0.30 * sr), 0.2, dtype=np.float32)
    chunk1 = np.concatenate([np.zeros(int(0.36 * sr), dtype=np.float32), tone, np.zeros(int(0.56 * sr), dtype=np.float32)])
    chunk2 = np.concatenate([np.zeros(int(0.36 * sr), dtype=np.float32), tone, np.zeros(int(0.56 * sr), dtype=np.float32)])

    joined = trim_and_join([chunk1, chunk2], sample_rate=sr)
    voiced = np.where(np.abs(joined) > 0.004)[0]
    assert voiced.size > 0
    # Gap between end of first voiced tone and start of second voiced tone: 60ms trail + 140ms inter + 40ms lead = 240ms.
    silent = np.abs(joined[voiced[0]:voiced[-1] + 1]) <= 0.004
    max_gap_samples = 0
    cur = 0
    for s in silent:
        if s:
            cur += 1
            if cur > max_gap_samples:
                max_gap_samples = cur
        else:
            cur = 0
    max_gap_ms = max_gap_samples / (sr / 1000.0)
    assert 200 <= max_gap_ms <= 280, f"Expected ~240ms gap, got {max_gap_ms:.1f}ms"
    trailing_ms = (len(joined) - 1 - int(voiced[-1])) / (sr / 1000.0)
    assert trailing_ms >= 800, f"Expected >=800ms trailing drain silence, got {trailing_ms:.1f}ms"


def test_wrist_speech_preserves_paragraphs_and_surfaces_503(isolated_config, monkeypatch):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg, mobile_password="test")
    captured = []

    def fake_synth(text):
        captured.append(text)
        out = cfg.audio_cache_dir / "fake.mp3"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"ID3fake")
        return out

    monkeypatch.setattr(app.state.router.tts, "synthesize_mp3", fake_synth)
    with TestClient(app) as c:
        c.auth = ("walk", "test")
        res = c.post(
            "/api/wrist/speech",
            json={"text": "# Heading\n\nFirst paragraph.\n\n- Bullet item"},
        )
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("audio/mpeg")
        assert captured == ["Heading.\nFirst paragraph.\nBullet item."]

        # Repeated identical formatted text hits cache without re-running synthesize_mp3.
        res_cached = c.post(
            "/api/wrist/speech",
            json={"text": "# Heading\n\nFirst paragraph.\n\n- Bullet item"},
        )
        assert res_cached.status_code == 200
        assert res_cached.content == res.content
        assert len(captured) == 1

        # Distinct text still triggers a new synthesis call.
        res_other = c.post("/api/wrist/speech", json={"text": "Second reply."})
        assert res_other.status_code == 200
        assert len(captured) == 2

        def fail_synth(_text):
            raise RuntimeError("kokoro offline")

        monkeypatch.setattr(app.state.router.tts, "synthesize_mp3", fail_synth)
        err = c.post("/api/wrist/speech", json={"text": "Hello"})
        assert err.status_code == 503
        assert "Kokoro" in err.json()["detail"]


def test_wrist_reply_preflight_writer_lock_and_idempotent_retry(isolated_config, monkeypatch):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg, mobile_password="test")
    codex = app.state.router.direct.app_server
    tid = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    turns = [dict(id="1", status="completed", items=[
        dict(type="agentMessage", phase="final_answer", text="hello")
    ])]
    monkeypatch.setattr(codex, "list_desktop_threads", lambda: [
        dict(id=tid, name="Test", cwd=str(cfg.default_cwd))
    ])
    monkeypatch.setattr(codex, "get_history", lambda t: turns)
    writer = app.state.router.direct._controller_for("walk-app-server", tid)

    locked = {"value": True}
    submitted = []

    def fake_resume(t, cwd=None, model=None):
        if locked["value"]:
            raise ControllerError(f"Codex RPC error (-32600) in thread/resume: thread {t} already has an active writer")
        return SimpleNamespace(external_session_id=t, state="idle")

    def fake_submit(t, prompt, **kw):
        fake_resume(t, cwd=kw.get("cwd"), model=kw.get("model"))
        submitted.append((t, prompt, kw.get("client_user_message_id")))
        turns.append(dict(id="2", items=[dict(type="agentMessage", phase="final_answer", text="world")]))
        return SimpleNamespace(external_session_id=t, status="completed")

    def fake_fork_writer(control_method, t, cwd=None, model=None):
        raise ControllerError("fork disabled")

    monkeypatch.setattr(writer, "resume_session", fake_resume)
    monkeypatch.setattr(writer, "submit_turn", fake_submit)
    monkeypatch.setattr(app.state.router.direct, "fork_writer", fake_fork_writer)

    with TestClient(app) as c:
        c.auth = ("walk", "test")
        opened = c.get(f"/api/desktop/codex/{tid}").json()
        sid = opened["session"]
        msg_id = c.get("/api/wrist").json()[0]["id"]

        # When Codex Desktop holds the writer lock and fork fails, /api/wrist rejects immediately with 409 (never fake 202).
        body = {"session_id": sid, "message_id": msg_id, "text": "Blue lantern check.", "request_id": rid}
        r_locked = c.post("/api/wrist", json=body)
        assert r_locked.status_code == 409
        assert "Codex desktop app" in r_locked.json()["detail"]
        assert submitted == []

        # Also verify Desktop.turn cleans up 'started' row if writer lock fails before dispatch.
        r_turn = c.post("/api/desktop/turn", json={"provider": "codex", "thread": tid, "prompt": "Blue lantern check.", "request_id": rid})
        assert r_turn.status_code in (409, 502)

        # Once unlocked, the exact same request_id succeeds cleanly.
        locked["value"] = False
        r_ok = c.post("/api/wrist", json=body)
        assert r_ok.status_code == 202
        # Immediate duplicate retry returns idempotent 202 without double-sending.
        r_dup = c.post("/api/wrist", json=body)
        assert r_dup.status_code == 202
        assert r_dup.json().get("duplicate") is True

    assert len(submitted) == 1
    assert submitted[0] == (tid, "Blue lantern check.", rid)


def test_wrist_reply_transparently_forks_when_codex_desktop_holds_lock(isolated_config, monkeypatch):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg, mobile_password="test")
    codex = app.state.router.direct.app_server
    orig_tid = str(uuid.uuid4())
    fork_tid = str(uuid.uuid4())
    rid = str(uuid.uuid4())

    orig_turns = [dict(id="orig-1", status="completed", items=[
        dict(type="agentMessage", phase="final_answer", text="Original greeting.")
    ])]
    fork_turns = [dict(id="copied-1", status="completed", items=[
        dict(type="agentMessage", phase="final_answer", text="Original greeting.")
    ])]
    threads = {
        orig_tid: dict(id=orig_tid, name="Locked Thread", cwd=str(cfg.default_cwd)),
    }

    monkeypatch.setattr(codex, "list_desktop_threads", lambda: list(threads.values()))
    monkeypatch.setattr(codex, "get_history", lambda t: fork_turns if t == fork_tid else orig_turns)
    writer = app.state.router.direct._controller_for("walk-app-server", orig_tid)
    submitted = []

    def fake_resume(t, cwd=None, model=None):
        if t == orig_tid:
            raise ControllerError(f"Codex RPC error (-32600) in thread/resume: thread {t} already has an active writer")
        return SimpleNamespace(external_session_id=t, state="idle")

    def fake_fork_writer(control_method, t, cwd=None, model=None):
        assert control_method == "walk-app-server"
        assert t == orig_tid
        threads[fork_tid] = dict(id=fork_tid, name="Locked Thread", cwd=cwd or str(cfg.default_cwd))
        return writer, SimpleNamespace(external_session_id=fork_tid, cwd=cwd or str(cfg.default_cwd), model="", state="idle")

    def fake_submit(t, prompt, **kw):
        submitted.append((t, prompt, kw.get("client_user_message_id")))
        assert t == fork_tid
        fork_turns.append(dict(id="new-2", status="completed", items=[
            dict(type="userMessage", content=[dict(type="text", text=prompt)]),
            dict(type="agentMessage", phase="final_answer", text="Forked reply received."),
        ]))
        return SimpleNamespace(external_session_id=fork_tid, status="completed")

    monkeypatch.setattr(writer, "resume_session", fake_resume)
    monkeypatch.setattr(app.state.router.direct, "fork_writer", fake_fork_writer)
    monkeypatch.setattr(writer, "submit_turn", fake_submit)

    with TestClient(app) as c:
        c.auth = ("walk", "test")
        opened = c.get(f"/api/desktop/codex/{orig_tid}").json()
        sid = opened["session"]
        msg_id = c.get("/api/wrist").json()[0]["id"]

        res = c.post("/api/wrist", json={
            "session_id": sid,
            "message_id": msg_id,
            "text": "Blue lantern check.",
            "request_id": rid,
        })
        assert res.status_code == 202

    # Wait briefly by inspecting DB after TestClient lifespan awaited background wrist_jobs.
    assert submitted == [(fork_tid, "Blue lantern check.", rid)]
    updated_sess = app.state.router.store.db.get_session(sid)
    assert updated_sess is not None
    assert updated_sess["external_session_id"] == fork_tid
    assert updated_sess["meta"].get("forked_from") == orig_tid

    msgs = app.state.router.store.get_messages(sid, limit=20, latest=True)
    # Original greeting must appear only once (no duplicate from copied-1 turn ID).
    assert [m["markdown_text"] for m in msgs] == [
        "Original greeting.",
        "Blue lantern check.",
        "Forked reply received.",
    ]


def test_mobile_history_includes_failed_error_field(isolated_config):
    cfg = replace(isolated_config, mobile_only=True)
    app = create_app(cfg, mobile_password="test")
    sess = app.state.router.store.db.create_session(
        provider="codex", source="bridge", title="T", external_session_id=str(uuid.uuid4()), control_method="walk-app-server"
    )
    with TestClient(app) as c:
        c.auth = ("walk", "test")
        hist = c.get(f"/api/mobile/history/{sess['id']}").json()
        assert "failed_request_id" in hist
        assert "failed_error" in hist
        assert hist["failed_error"] is None
