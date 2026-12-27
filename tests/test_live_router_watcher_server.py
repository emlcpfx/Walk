"""Offline baseline tests for live.py, router.py, watcher.py, and server.py.

These tests document current baseline behavior (including existing quirks/edge cases)
using purely synthetic fixtures and mocks, without modifying application code.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from walk_bridge import live
from walk_bridge.config import BridgeConfig
from walk_bridge.models import SessionRecord
from walk_bridge.router import WalkRouter
from walk_bridge.server import create_app
from walk_bridge.session_store import SessionStore
from walk_bridge.watcher import SessionWatcher, _extract_latest_reply

from conftest import FakeAdapter, FakeTTS


# ---------------------------------------------------------------------------
# walk_bridge/live.py
# ---------------------------------------------------------------------------


def test_live_tabs_flattens_nested_layout() -> None:
    tree = {
        "projects": [
            {"tabs": [{"keptId": "pane-1"}], "nested": {"tabs": [{"keptId": "pane-2"}]}},
            {"tabs": [{"keptId": "pane-3"}]},
        ]
    }
    assert [t["keptId"] for t in live.tabs(tree["projects"])] == ["pane-1", "pane-2", "pane-3"]


def test_live_resolve_matches_codex_antigravity_and_error_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import walk_bridge.lpm_client as lpm_client_mod

    fake_lpm = tmp_path / "lpm-cli.exe"
    fake_lpm.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    checkpoints_path = tmp_path / "agent-checkpoints.json"
    agy_bindings_dir = tmp_path / "agy-bindings"
    bindings_dir = tmp_path / "agy-tabs"
    agy_bindings_dir.mkdir()
    bindings_dir.mkdir()

    layout = {
        "projects": [
            {
                "tabs": [
                    {"keptId": "pane-codex", "agentSession": {"provider": "codex", "sessionId": "sid-codex"}},
                    {"keptId": "pane-agy", "actionName": "antigravity"},
                    {"keptId": "pane-dup-1", "agentSession": {"provider": "claude", "sessionId": "sid-dup"}},
                    {"keptId": "pane-dup-2", "agentSession": {"provider": "claude", "sessionId": "sid-dup"}},
                ]
            }
        ]
    }
    layout_path.write_text(json.dumps(layout), encoding="utf-8-sig")
    (agy_bindings_dir / "sid-agy.json").write_text(
        json.dumps(
            {
                "provider": "antigravity-cli",
                "conversationId": "sid-agy",
                "paneId": "pane-agy",
                "project": "demo",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(live, "LPM", fake_lpm)
    monkeypatch.setattr(live, "LAYOUT", layout_path)
    monkeypatch.setattr(live, "CHECKPOINTS", checkpoints_path)
    monkeypatch.setattr(live, "AGY_BINDINGS", agy_bindings_dir)
    monkeypatch.setattr(live, "BINDINGS", bindings_dir)
    monkeypatch.setattr(
        lpm_client_mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "appReachable": True,
                    "windowReady": True,
                    "projects": [
                        {
                            "name": "demo",
                            "statuses": [
                                {"key": "codex_pane-codex__sid-codex", "value": "Running", "paneID": "pane-codex"},
                                {"key": "agy_pane-agy", "value": "Ready", "paneID": "pane-agy"},
                            ],
                        }
                    ],
                }
            ),
            stderr="",
        ),
    )

    # Exact codex match
    codex_sess = SessionRecord(id="s1", backend="codex", title="Codex", cwd=".", external_session_id="sid-codex")
    assert live.resolve(codex_sess) == "pane-codex"

    # Antigravity CLI match via data/agy-bindings/<conversationId>.json
    agy_sess = SessionRecord(
        id="s2",
        backend="antigravity",
        provider="antigravity-cli",
        title="Agy",
        cwd=".",
        external_session_id="sid-agy",
    )
    assert live.resolve(agy_sess) == "pane-agy"

    # Ambiguous duplicate match raises RuntimeError
    dup_sess = SessionRecord(id="s3", backend="claude", title="Dup", cwd=".", external_session_id="sid-dup")
    with pytest.raises(RuntimeError, match="Ambiguous"):
        live.resolve(dup_sess)

    # Unmatched discovered or lpm_bound session raises RuntimeError (never silently falls back)
    disc_sess = SessionRecord(
        id="s4", backend="codex", title="Disc", cwd=".", external_session_id="sid-missing", source="discovered"
    )
    with pytest.raises(RuntimeError):
        live.resolve(disc_sess)

    bound_sess = SessionRecord(
        id="s4b",
        backend="codex",
        title="Bound",
        cwd=".",
        external_session_id="sid-missing",
        source="bridge",
        meta={"lpm_bound": True},
    )
    with pytest.raises(RuntimeError):
        live.resolve(bound_sess)

    # Unmatched bridge session (not lpm_bound) returns None
    bridge_sess = SessionRecord(
        id="s5", backend="codex", title="Bridge", cwd=".", external_session_id="sid-missing", source="bridge"
    )
    assert live.resolve(bridge_sess) is None

    # Missing terminals.json is handled gracefully without FileNotFoundError
    layout_path.unlink()
    assert live.resolve(bridge_sess) is None
    with pytest.raises(RuntimeError):
        live.resolve(disc_sess)


def test_live_send_success_timeout_and_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run_ok(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(live.subprocess, "run", fake_run_ok)
    live.send("pane-1", "hello world")
    assert calls[0][-4:] == ["--json", "--", "pane-1", "hello world"]

    def fake_run_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

    monkeypatch.setattr(live.subprocess, "run", fake_run_timeout)
    with pytest.raises(RuntimeError, match="Delivery unknown"):
        live.send("pane-1", "hello")

    def fake_run_fail(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="declined")

    monkeypatch.setattr(live.subprocess, "run", fake_run_fail)
    with pytest.raises(RuntimeError, match="lpm declined"):
        live.send("pane-1", "hello")


# ---------------------------------------------------------------------------
# walk_bridge/router.py
# ---------------------------------------------------------------------------


def test_router_voice_command_and_headless_turn(
    isolated_config: BridgeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = WalkRouter(isolated_config)
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    fake_codex = FakeAdapter("codex", reply="All tests pass.", ext_id="codex-ext-1")
    router.tts = fake_tts  # type: ignore[assignment]
    router.adapters["codex"] = fake_codex  # type: ignore[assignment]
    monkeypatch.setattr(live, "resolve", lambda _sess: None)

    # Empty input
    empty_out = asyncio.run(router.handle_text_turn("   ", speak=False))
    assert empty_out.reply_text == ""

    # Voice command
    cmd_out = asyncio.run(router.handle_text_turn("status", speak=True))
    assert cmd_out.is_command is True
    assert "Codex" in cmd_out.reply_text
    assert cmd_out.audio_url.startswith("/api/audio/fake_")

    # Headless adapter turn (unbound bridge session)
    turn_out = asyncio.run(router.handle_text_turn("run diagnostics", speak=True))
    assert turn_out.is_command is False
    assert turn_out.reply_text == "All tests pass."
    assert len(fake_codex.calls) == 1
    active = router.store.get_or_create_active()
    assert active.external_session_id == "codex-ext-1"
    assert len(active.history) == 2


def test_router_lpm_queued_turn_and_no_headless_fallback_on_error(
    isolated_config: BridgeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = WalkRouter(isolated_config)
    fake_codex = FakeAdapter("codex", reply="Should not run")
    router.adapters["codex"] = fake_codex  # type: ignore[assignment]

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(live, "resolve", lambda _sess: "pane-42")
    monkeypatch.setattr(live, "send", lambda pane, text: sent.append((pane, text)))

    out = asyncio.run(router.handle_text_turn("check build status", speak=False))
    assert out.reply_text == "Queued in lpm for Codex."
    assert sent == [("pane-42", "check build status")]
    assert fake_codex.calls == []
    active = router.store.get_or_create_active()
    assert active.meta.get("lpm_bound") is True
    # Persisted to SQLite without clobbering unrelated fields
    persisted = router.store.get(active.id)
    assert persisted is not None
    assert persisted.meta.get("lpm_bound") is True
    # Baseline quirk: lpm-queued turns do not record the user prompt in session.history.
    assert active.history == []

    # When live.resolve raises (e.g., missing tab for bound/discovered session),
    # router must return an error and NOT fall back to headless adapter.send.
    def raise_missing(_sess):
        raise RuntimeError("No matching lpm tab. Open this session in lpm or use Link.")

    monkeypatch.setattr(live, "resolve", raise_missing)
    err_out = asyncio.run(router.handle_text_turn("retry prompt", speak=False))
    assert "No matching lpm tab" in err_out.error
    assert fake_codex.calls == []


# ---------------------------------------------------------------------------
# walk_bridge/watcher.py
# ---------------------------------------------------------------------------


def test_watcher_extract_latest_reply_synthetic_formats(tmp_path: Path) -> None:
    # Antigravity skips PLANNER_RESPONSE with tool_calls
    agy_file = tmp_path / "agy.jsonl"
    agy_file.write_text(
        "\n".join(
            [
                json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Final agy answer."}),
                json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": "Calling tool...",
                        "tool_calls": [{"name": "read_file"}],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _extract_latest_reply("antigravity", agy_file) == "Final agy answer."

    # Claude extracts text blocks from list content
    claude_file = tmp_path / "claude.jsonl"
    claude_file.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "text": "hidden"},
                        {"type": "text", "text": "Part one."},
                        {"type": "text", "text": "Part two."},
                    ]
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert _extract_latest_reply("claude", claude_file) == "Part one. Part two."

    # Codex skips phase == "commentary"
    codex_file = tmp_path / "codex.jsonl"
    codex_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": "Real codex answer."}}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "agent_message", "phase": "commentary", "message": "Working on it..."},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert _extract_latest_reply("codex", codex_file) == "Real codex answer."


def test_watcher_scan_once_seeds_emits_and_documents_dedup_quirk(isolated_config: BridgeConfig) -> None:
    codex_uuid = "44444444-4444-4444-4444-444444444444"
    codex_file = isolated_config.codex_sessions_dir / f"rollout-{codex_uuid}.jsonl"
    codex_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": codex_uuid, "cwd": str(isolated_config.default_cwd)}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": "Initial answer."}})
        + "\n",
        encoding="utf-8",
    )

    store = SessionStore(isolated_config)
    active = store.create_session(backend="claude", title="Active Claude")
    fake_tts = FakeTTS(isolated_config.audio_cache_dir)
    watcher = SessionWatcher(isolated_config, store, fake_tts)  # type: ignore[arg-type]

    # First scan seeds hashes without emitting
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 0

    # Append a new assistant reply -> emits event without changing active_session_id
    with codex_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": "Done."}}) + "\n")
    asyncio.run(watcher._scan_once())
    events = watcher.get_events_since(0)
    assert len(events) == 1
    assert events[0]["type"] == "session_answered"
    assert events[0]["reply_text"] == "Done."
    assert store.active_session_id == active.id

    # Identical reply text on a separate turn IS emitted (no SHA-1 text dedupe drop)
    with codex_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": "Done."}}) + "\n")
    asyncio.run(watcher._scan_once())
    assert watcher.latest_event_id() == 2
    all_events = watcher.get_events_since(0)
    assert len(all_events) == 2
    assert all_events[1]["reply_text"] == "Done."


# ---------------------------------------------------------------------------
# walk_bridge/server.py
# ---------------------------------------------------------------------------


def test_server_auth_csrf_and_basic_endpoints(
    isolated_config: BridgeConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    app = create_app(isolated_config)
    captured = capsys.readouterr().out
    match = re.search(r"Password:\s+(\S+)", captured)
    assert match is not None, "Expected create_app to print generated Basic Auth password"
    password = match.group(1)
    auth_header = "Basic " + base64.b64encode(f"walk:{password}".encode()).decode()

    with TestClient(app) as client:
        # Unauthenticated request is rejected with 401 Basic challenge
        unauth = client.get("/api/health")
        assert unauth.status_code == 401
        assert "Basic" in unauth.headers.get("www-authenticate", "")

        # Authenticated GET succeeds with Cache-Control: no-store
        health = client.get("/api/health", headers={"Authorization": auth_header})
        assert health.status_code == 200
        assert health.json()["ok"] is True
        assert health.headers.get("cache-control") == "no-store"

        state = client.get("/api/state", headers={"Authorization": auth_header})
        assert state.status_code == 200
        assert "active_session" in state.json()

        # Cross-origin POST is rejected with 403
        csrf = client.post(
            "/api/sessions/new",
            json={"backend": "claude", "title": "Bad Origin"},
            headers={"Authorization": auth_header, "Origin": "https://evil.example"},
        )
        assert csrf.status_code == 403

        # Same-origin POST succeeds
        created = client.post(
            "/api/sessions/new",
            json={"backend": "claude", "title": "Test Session"},
            headers={"Authorization": auth_header, "Origin": "http://testserver"},
        )
        assert created.status_code == 200
        sid = created.json()["active_session"]["id"]

        # Select existing vs missing session
        ok_sel = client.post(
            "/api/sessions/select",
            json={"session_id": sid},
            headers={"Authorization": auth_header},
        )
        assert ok_sel.status_code == 200
        missing_sel = client.post(
            "/api/sessions/select",
            json={"session_id": "does-not-exist"},
            headers={"Authorization": auth_header},
        )
        assert missing_sel.status_code == 404

        # Offline voice command via /api/text-turn (speak=False)
        turn = client.post(
            "/api/text-turn",
            json={"text": "where am i", "speak": False},
            headers={"Authorization": auth_header},
        )
        assert turn.status_code == 200
        assert turn.json()["is_command"] is True

        # Missing audio clip returns 404
        missing_audio = client.get("/api/audio/nonexistent.mp3", headers={"Authorization": auth_header})
        assert missing_audio.status_code == 404
