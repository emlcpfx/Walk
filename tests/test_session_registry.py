"""Comprehensive offline synthetic tests for Task 1.2 Live Session Registry."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from walk_bridge import live
from walk_bridge.config import BridgeConfig
from walk_bridge.database import WalkDatabase
from walk_bridge.hooks import lpm_agy_hook, walk_lifecycle_hook
from walk_bridge.lpm_client import LpmClient
from walk_bridge.models import SessionRecord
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


def _fake_lpm_status_runner(payload: dict[str, Any] | Exception):
    def _runner(cmd, **kwargs):
        if isinstance(payload, Exception):
            raise payload
        if len(cmd) >= 2 and cmd[1] == "status":
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr="")

    return _runner


def test_exact_codex_and_claude_matches_verified_in_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    s_codex = db.create_session(
        provider="codex", external_session_id="codex-uuid-1", source="discovered", project="alpha", cwd="/alpha"
    )
    s_claude = db.create_session(
        provider="claude", external_session_id="claude-uuid-1", source="discovered", project="alpha", cwd="/alpha"
    )

    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "alpha": {
                "panes": {
                    "tabs": [
                        {
                            "keptId": "alpha-1001",
                            "historyKey": "hk-1",
                            "label": "Codex",
                            "agentSession": {"provider": "codex", "sessionId": "codex-uuid-1"},
                        },
                        {
                            "keptId": "alpha-1002",
                            "historyKey": "hk-2",
                            "label": "Claude",
                            "agentSession": {"provider": "claude", "sessionId": "claude-uuid-1"},
                        },
                    ]
                }
            }
        },
    )

    status_payload = {
        "appReachable": True,
        "windowReady": True,
        "projects": [
            {
                "name": "alpha",
                "statuses": [
                    {"key": "codex_alpha-1001__codex-uuid-1", "value": "Running", "paneID": "alpha-1001"},
                    {"key": "claude_code_claude-uuid-1", "value": "Waiting", "paneID": "alpha-1002"},
                ],
            }
        ],
    }
    monkeypatch.setattr("walk_bridge.lpm_client.subprocess.run", _fake_lpm_status_runner(status_payload))

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "checkpoints.json",
        agy_bindings_dir=tmp_path / "agy-bindings",
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    registry.refresh()

    b_codex = registry.resolve(s_codex, auto_refresh=False)
    assert b_codex.pane_id == "alpha-1001"
    assert b_codex.history_key == "hk-1"
    assert b_codex.state == "working"
    assert b_codex.agent_status == "working"
    assert b_codex.identity_confidence == "verified"
    assert b_codex.verified_at is not None

    b_claude = registry.resolve(s_claude, auto_refresh=False)
    assert b_claude.pane_id == "alpha-1002"
    assert b_claude.state == "waiting"
    assert b_claude.identity_confidence == "verified"

    db_row = db.get_live_binding(s_codex["id"])
    assert db_row is not None
    assert db_row["pane_id"] == "alpha-1001"
    assert db_row["state"] == "working"


def test_multiple_same_provider_tabs_and_identical_labels_across_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    c1 = db.create_session(provider="codex", external_session_id="cx-1", source="discovered", project="projA")
    c2 = db.create_session(provider="codex", external_session_id="cx-2", source="discovered", project="projA")
    c3 = db.create_session(provider="codex", external_session_id="cx-3", source="discovered", project="projB")

    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "projA": {
                "panes": {
                    "tabs": [
                        {"keptId": "projA-1", "label": "Codex", "agentSession": {"provider": "codex", "sessionId": "cx-1"}},
                        {"keptId": "projA-2", "label": "Codex", "agentSession": {"provider": "codex", "sessionId": "cx-2"}},
                    ]
                }
            },
            "projB": {
                "panes": {
                    "tabs": [
                        {"keptId": "projB-1", "label": "Codex", "agentSession": {"provider": "codex", "sessionId": "cx-3"}},
                    ]
                }
            },
        },
    )
    status_payload = {
        "appReachable": True,
        "windowReady": True,
        "projects": [
            {
                "name": "projA",
                "statuses": [
                    {"key": "codex_projA-1", "value": "Ready", "paneID": "projA-1"},
                    {"key": "codex_projA-2", "value": "Running", "paneID": "projA-2"},
                ],
            },
            {
                "name": "projB",
                "statuses": [
                    {"key": "codex_projB-1", "value": "Done", "paneID": "projB-1"},
                ],
            },
        ],
    }
    monkeypatch.setattr("walk_bridge.lpm_client.subprocess.run", _fake_lpm_status_runner(status_payload))

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
    )
    registry = SessionRegistry(db=db, lpm_client=client)

    assert registry.resolve(c1).pane_id == "projA-1"
    assert registry.resolve(c2).pane_id == "projA-2"
    assert registry.resolve(c3).pane_id == "projB-1"


def test_missing_session_identity_never_guesses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "alpha-1", "label": "Codex", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}},
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )

    client = LpmClient(lpm_exe=lpm_exe, terminals_path=layout_path, agy_bindings_dir=tmp_path / "agy")
    registry = SessionRegistry(db=db, lpm_client=client)

    disc = SessionRecord(id="s-disc", backend="codex", title="Codex", cwd="/alpha", external_session_id="", source="discovered")
    b = registry.resolve(disc)
    assert b.pane_id == ""
    assert b.state == "unresolved"
    assert b.identity_confidence == "unverifiable"
    assert "Missing external_session_id" in b.diagnostic


def test_reused_pane_and_closed_terminal_invalidate_old_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    s1 = db.create_session(provider="codex", external_session_id="cx-old", source="discovered", project="alpha")
    s2 = db.create_session(provider="codex", external_session_id="cx-closed", source="discovered", project="alpha")

    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "alpha": {
                "tabs": [
                    {"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-old"}},
                    {"keptId": "pane-2", "agentSession": {"provider": "codex", "sessionId": "cx-closed"}},
                ]
            }
        },
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {"key": "codex_pane-1__cx-old", "value": "Ready", "paneID": "pane-1"},
                            {"key": "codex_pane-2__cx-closed", "value": "Ready", "paneID": "pane-2"},
                        ],
                    }
                ],
            }
        ),
    )

    client = LpmClient(lpm_exe=lpm_exe, terminals_path=layout_path, agy_bindings_dir=tmp_path / "agy")
    registry = SessionRegistry(db=db, lpm_client=client)
    assert registry.resolve(s1).state == "live"
    assert registry.resolve(s2).state == "live"

    # Now pane-1 is reused by a Claude session, and pane-2 is closed/removed.
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "claude", "sessionId": "cl-new"}}]}},
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [{"key": "claude_code_cl-new", "value": "Running", "paneID": "pane-1"}],
                    }
                ],
            }
        ),
    )

    registry.refresh()
    row1 = db.get_live_binding(s1["id"])
    row2 = db.get_live_binding(s2["id"])
    assert row1 is not None and row1["state"] == "unresolved" and row1["pane_id"] == ""
    assert row2 is not None and row2["state"] == "unresolved" and row2["pane_id"] == ""


def test_restart_requires_fresh_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _make_db(tmp_path)
    s1 = db.create_session(provider="codex", external_session_id="cx-1", source="discovered", project="alpha")

    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(layout_path, {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}})
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {"appReachable": True, "windowReady": True, "projects": [{"name": "alpha", "statuses": [{"key": "codex_pane-1__cx-1", "value": "Ready", "paneID": "pane-1"}]}]}
        ),
    )

    client = LpmClient(lpm_exe=lpm_exe, terminals_path=layout_path, agy_bindings_dir=tmp_path / "agy")
    reg1 = SessionRegistry(db=db, lpm_client=client)
    assert reg1.resolve(s1).state == "live"

    # Simulate Walk bridge restart: new SessionRegistry instance on same SQLite DB
    reg2 = SessionRegistry(db=db, lpm_client=client)
    persisted = db.get_live_binding(s1["id"])
    assert persisted is not None
    assert persisted["state"] == "offline"
    assert persisted["verified_at"] is None
    listed = reg2.list_bindings()
    assert listed[0].identity_confidence == "stale"


def test_empty_status_is_hint_only_and_graceful_degradation_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    s1 = db.create_session(provider="codex", external_session_id="cx-1", source="discovered", project="alpha")

    # 1. Missing CLI
    missing_client = LpmClient(
        lpm_exe=tmp_path / "missing-lpm.exe",
        terminals_path=tmp_path / "missing.json",
        agy_bindings_dir=tmp_path / "agy",
    )
    reg_missing = SessionRegistry(db=db, lpm_client=missing_client)
    b_missing = reg_missing.resolve(s1)
    assert b_missing.state == "offline"
    assert b_missing.identity_confidence == "unverifiable"

    # 2. Malformed / partial terminals.json + CLI timeout
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    layout_path.write_text('{"projects": {"alpha": ', encoding="utf-8")
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(subprocess.TimeoutExpired(cmd=["lpm"], timeout=4)),
    )
    bad_client = LpmClient(lpm_exe=lpm_exe, terminals_path=layout_path, agy_bindings_dir=tmp_path / "agy")
    reg_bad = SessionRegistry(db=db, lpm_client=bad_client)
    b_bad = reg_bad.resolve(s1)
    assert b_bad.state == "unresolved"
    assert "timed out" in b_bad.diagnostic

    # 3. Valid layout + empty status (`projects: []`) -> hint_only, NOT verified
    _write_layout(layout_path, {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}})
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )
    b_empty = reg_bad.resolve(s1)
    assert b_empty.pane_id == "pane-1"
    assert b_empty.identity_confidence == "hint_only"
    assert b_empty.verified_at is None
    assert b_empty.state == "unresolved"


def test_ambiguous_bindings_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _make_db(tmp_path)
    s_dup = db.create_session(provider="claude", external_session_id="dup-1", source="discovered", project="alpha")

    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "alpha": {
                "tabs": [
                    {"keptId": "pane-a", "agentSession": {"provider": "claude", "sessionId": "dup-1"}},
                    {"keptId": "pane-b", "agentSession": {"provider": "claude", "sessionId": "dup-1"}},
                ]
            }
        },
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )
    client = LpmClient(lpm_exe=lpm_exe, terminals_path=layout_path, agy_bindings_dir=tmp_path / "agy")
    reg = SessionRegistry(db=db, lpm_client=client)
    b = reg.resolve(s_dup)
    assert b.state == "unresolved"
    assert b.identity_confidence == "ambiguous"
    assert b.pane_id == ""


def test_concurrent_registry_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _make_db(tmp_path)
    s1 = db.create_session(provider="codex", external_session_id="cx-1", source="discovered", project="alpha")
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(layout_path, {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}})
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {"appReachable": True, "windowReady": True, "projects": [{"name": "alpha", "statuses": [{"key": "codex_pane-1", "value": "Running", "paneID": "pane-1"}]}]}
        ),
    )
    client = LpmClient(lpm_exe=lpm_exe, terminals_path=layout_path, agy_bindings_dir=tmp_path / "agy")
    reg = SessionRegistry(db=db, lpm_client=client)

    errors: list[Exception] = []

    def _worker() -> None:
        try:
            for _ in range(5):
                reg.refresh()
                b = reg.resolve(s1, auto_refresh=False)
                assert b.pane_id == "pane-1"
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_agy_hook_script_cli_vs_desktop_and_registry_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindings_dir = tmp_path / "agy-bindings"
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")

    status_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        status_calls.append(cmd)
        if len(cmd) >= 2 and cmd[1] == "status":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "appReachable": True,
                        "windowReady": True,
                        "projects": [
                            {
                                "name": "walk",
                                "statuses": [
                                    {"key": "agy_walk-111", "value": "Running", "paneID": "walk-111"},
                                    {"key": "agy_walk-222", "value": "Done", "paneID": "walk-222"},
                                ],
                            }
                        ],
                    }
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("walk_bridge.hooks.lpm_agy_hook.subprocess.run", fake_run)
    monkeypatch.setattr("walk_bridge.lpm_client.subprocess.run", fake_run)

    # 1. Two separate antigravity-cli tabs in the same project
    for cid, pane in [("agy-conv-1", "walk-111"), ("agy-conv-2", "walk-222")]:
        rc = lpm_agy_hook.main(
            ["--bindings-dir", str(bindings_dir), "--lpm-exe", str(lpm_exe)],
            stdin_text=json.dumps(
                {
                    "conversationId": cid,
                    "transcriptPath": f"C:/Users/test/.gemini/antigravity-cli/brain/{cid}/transcript.jsonl",
                    "cwd": "D:/Work/Coding/walk-voice-bridge",
                    "hookEventName": "PreInvocation",
                }
            ),
            env={"LPM_PANE_ID": pane, "LPM_PROJECT_NAME": "walk"},
        )
        assert rc == 0

    assert any(c[1:4] == ["set-status", "agy_walk-111", "Running"] for c in status_calls)
    assert any(c[1:4] == ["set-status", "agy_walk-222", "Running"] for c in status_calls)

    # 2. Desktop Antigravity must NEVER bind to an lpm pane
    rc_desk = lpm_agy_hook.main(
        ["--bindings-dir", str(bindings_dir), "--lpm-exe", str(lpm_exe)],
        stdin_text=json.dumps(
            {
                "conversationId": "agy-desktop-1",
                "transcriptPath": "C:/Users/test/.gemini/antigravity/brain/agy-desktop-1/transcript.jsonl",
                "cwd": "D:/Work/Coding/walk-voice-bridge",
                "hookEventName": "PreInvocation",
            }
        ),
        env={},
    )
    assert rc_desk == 0
    assert not (bindings_dir / "agy-desktop-1.json").exists()

    # 3. Path traversal conversationId rejected
    rc_bad = lpm_agy_hook.main(
        ["--bindings-dir", str(bindings_dir), "--lpm-exe", str(lpm_exe)],
        stdin_text=json.dumps({"conversationId": "../escape", "transcriptPath": "antigravity-cli/x"}),
        env={"LPM_PANE_ID": "walk-999", "LPM_PROJECT_NAME": "walk"},
    )
    assert rc_bad == 0
    assert not (tmp_path / "escape.json").exists()

    # 4. Registry resolves both CLI tabs distinctly and rejects Desktop
    db = _make_db(tmp_path)
    s_cli_1 = db.create_session(provider="antigravity-cli", external_session_id="agy-conv-1", source="discovered")
    s_cli_2 = db.create_session(provider="antigravity-cli", external_session_id="agy-conv-2", source="discovered")
    s_desk = db.create_session(provider="antigravity-desktop", external_session_id="agy-desktop-1", source="discovered")

    client = LpmClient(lpm_exe=lpm_exe, terminals_path=tmp_path / "none.json", agy_bindings_dir=bindings_dir)
    reg = SessionRegistry(db=db, lpm_client=client)

    b1 = reg.resolve(s_cli_1)
    b2 = reg.resolve(s_cli_2)
    bd = reg.resolve(s_desk)
    assert b1.pane_id == "walk-111" and b1.state == "working" and b1.identity_confidence == "verified"
    assert b2.pane_id == "walk-222" and b2.state == "live" and b2.identity_confidence == "verified"
    assert bd.pane_id == "" and bd.state == "offline" and bd.identity_confidence == "unverifiable"


def test_live_module_no_silent_headless_fallback_and_graceful_missing_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(live, "LPM", lpm_exe)
    monkeypatch.setattr(live, "LAYOUT", tmp_path / "missing-terminals.json")
    monkeypatch.setattr(live, "AGY_BINDINGS", tmp_path / "agy-bindings")
    monkeypatch.setattr(live, "BINDINGS", tmp_path / "agy-tabs")
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )

    # Discovered session must raise RuntimeError (no FileNotFoundError, no silent None fallback)
    disc = SessionRecord(id="s1", backend="codex", title="Disc", cwd=".", external_session_id="cx-1", source="discovered")
    with pytest.raises(RuntimeError):
        live.resolve(disc)

    # Explicitly lpm_bound bridge session must also raise RuntimeError
    bound = SessionRecord(
        id="s2", backend="codex", title="Bound", cwd=".", external_session_id="cx-1", source="bridge", meta={"lpm_bound": True}
    )
    with pytest.raises(RuntimeError):
        live.resolve(bound)

    # Unbound bridge session returns None so headless adapter remains available
    bridge = SessionRecord(id="s3", backend="codex", title="Bridge", cwd=".", external_session_id="cx-1", source="bridge")
    assert live.resolve(bridge) is None


def test_hint_only_does_not_authorize_delivery_and_router_blocks_send_and_headless_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from walk_bridge.router import WalkRouter

    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}},
    )
    monkeypatch.setattr(live, "LPM", lpm_exe)
    monkeypatch.setattr(live, "LAYOUT", layout_path)
    monkeypatch.setattr(live, "CHECKPOINTS", tmp_path / "checkpoints.json")
    monkeypatch.setattr(live, "AGY_BINDINGS", tmp_path / "agy-bindings")
    monkeypatch.setattr(live, "BINDINGS", tmp_path / "agy-tabs")
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )

    disc = SessionRecord(
        id="s-disc", backend="codex", title="Disc", cwd=".", external_session_id="cx-1", source="discovered"
    )
    bound = SessionRecord(
        id="s-bound",
        backend="codex",
        title="Bound",
        cwd=".",
        external_session_id="cx-1",
        source="bridge",
        meta={"lpm_bound": True},
    )
    bridge = SessionRecord(
        id="s-bridge", backend="codex", title="Bridge", cwd=".", external_session_id="cx-1", source="bridge"
    )

    with pytest.raises(RuntimeError, match="hint only"):
        live.resolve(disc)
    with pytest.raises(RuntimeError, match="hint only"):
        live.resolve(bound)
    # Unbound bridge session still falls back cleanly to None (headless adapter)
    assert live.resolve(bridge) is None

    # Router must NEVER call live.send() and NEVER call headless adapter when hint_only fails
    cfg = BridgeConfig(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "walk.db",
        sessions_file=tmp_path / "data" / "sessions.json",
        workspaces_root=tmp_path,
    )
    cfg.ensure_dirs()
    router = WalkRouter(cfg)
    try:
        attached = router.store.attach_discovered(
            backend="codex",
            external_id="cx-1",
            title="Discovered Codex",
            cwd=".",
            make_active=True,
        )
        assert attached is not None

        send_calls: list[tuple[str, str]] = []
        adapter_calls: list[str] = []

        monkeypatch.setattr(live, "send", lambda pane, text: send_calls.append((pane, text)))

        async def fake_adapter_send(session, prompt):
            adapter_calls.append(prompt)
            raise AssertionError("Headless adapter must not be called")

        monkeypatch.setattr(router.adapters["codex"], "send", fake_adapter_send)

        out = asyncio.run(router.handle_text_turn("check status", speak=False))
        assert send_calls == []
        assert adapter_calls == []
        assert "hint only" in out.error
    finally:
        asyncio.run(router.shutdown())


def test_same_provider_terminal_reuse_rejected_via_status_key_and_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    checkpoints_path = tmp_path / "agent-checkpoints.json"

    # Case A: Claude layout says cl-A on pane-1, live status key says claude_code_cl-B
    s_cl_a = db.create_session(provider="claude", external_session_id="cl-A", source="discovered", project="alpha")
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "claude", "sessionId": "cl-A"}}]}},
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {"name": "alpha", "statuses": [{"key": "claude_code_cl-B", "value": "Running", "paneID": "pane-1"}]}
                ],
            }
        ),
    )
    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=checkpoints_path,
        agy_bindings_dir=tmp_path / "agy",
    )
    reg = SessionRegistry(db=db, lpm_client=client)
    b_cl_a = reg.resolve(s_cl_a)
    assert b_cl_a.identity_confidence == "stale"
    assert b_cl_a.state == "unresolved"
    assert b_cl_a.pane_id == ""

    monkeypatch.setattr(live, "LPM", lpm_exe)
    monkeypatch.setattr(live, "LAYOUT", layout_path)
    monkeypatch.setattr(live, "CHECKPOINTS", checkpoints_path)
    monkeypatch.setattr(live, "AGY_BINDINGS", tmp_path / "agy")
    monkeypatch.setattr(live, "BINDINGS", tmp_path / "agy-tabs")
    with pytest.raises(RuntimeError, match="reused pane"):
        live.resolve(s_cl_a)

    # Case B: Codex layout says cx-A on pane-1, newer checkpoint on pane-1 points to codex/cx-B
    s_cx_a = db.create_session(provider="codex", external_session_id="cx-A", source="discovered", project="alpha")
    s_cx_b = db.create_session(provider="codex", external_session_id="cx-B", source="discovered", project="alpha")
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-A"}}]}},
    )
    checkpoints_path.write_text(
        json.dumps(
            [
                {"pane": "pane-1", "session": "codex/cx-A", "project": "alpha", "at": 1000},
                {"pane": "pane-1", "session": "codex/cx-B", "project": "alpha", "at": 2000},
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {"name": "alpha", "statuses": [{"key": "codex_pane-1__cx-B", "value": "Running", "paneID": "pane-1"}]}
                ],
            }
        ),
    )
    b_cx_a = reg.resolve(s_cx_a)
    assert b_cx_a.identity_confidence == "stale"
    assert b_cx_a.state == "unresolved"
    assert b_cx_a.pane_id == ""
    with pytest.raises(RuntimeError, match="reused pane"):
        live.resolve(s_cx_a)

    # When layout is updated to cx-B, the older cx-A checkpoint must NOT block cx-B
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-B"}}]}},
    )
    b_cx_b = reg.resolve(s_cx_b)
    assert b_cx_b.identity_confidence == "verified"
    assert b_cx_b.pane_id == "pane-1"
    assert live.resolve(s_cx_b) == "pane-1"


def test_different_provider_reuse_offline_app_empty_status_and_lost_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}},
    )
    monkeypatch.setattr(live, "LPM", lpm_exe)
    monkeypatch.setattr(live, "LAYOUT", layout_path)
    monkeypatch.setattr(live, "CHECKPOINTS", tmp_path / "cp.json")
    monkeypatch.setattr(live, "AGY_BINDINGS", tmp_path / "agy")
    monkeypatch.setattr(live, "BINDINGS", tmp_path / "agy-tabs")

    s_codex = SessionRecord(
        id="s-cx", backend="codex", title="Codex", cwd=".", external_session_id="cx-1", source="discovered"
    )

    # 1. Different-provider terminal reuse via status key prefix (claude_code_pane-1 on codex layout)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {"name": "alpha", "statuses": [{"key": "claude_code_pane-1", "value": "Running", "paneID": "pane-1"}]}
                ],
            }
        ),
    )
    with pytest.raises(RuntimeError, match="reused pane"):
        live.resolve(s_codex)

    # 2. Offline app (appReachable: false / windowReady: false)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": False, "windowReady": False, "projects": []}),
    )
    with pytest.raises(RuntimeError):
        live.resolve(s_codex)

    # 3. Empty status stdout response
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    with pytest.raises(RuntimeError):
        live.resolve(s_codex)

    # 4. Previously verified binding that loses verification
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {"name": "alpha", "statuses": [{"key": "codex_pane-1__cx-1", "value": "Running", "paneID": "pane-1"}]}
                ],
            }
        ),
    )
    assert live.resolve(s_codex) == "pane-1"

    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )
    with pytest.raises(RuntimeError, match="hint only"):
        live.resolve(s_codex)


def test_contradictory_agy_hook_and_restart_persisted_binding_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    agy_dir = tmp_path / "agy-bindings"
    agy_dir.mkdir()

    s_cx = db.create_session(provider="codex", external_session_id="cx-1", source="discovered", project="alpha")
    s_agy = db.create_session(provider="antigravity-cli", external_session_id="agy-1", source="discovered", project="alpha")

    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "cx-1"}}]}},
    )
    (agy_dir / "agy-1.json").write_text(
        json.dumps({"provider": "antigravity-cli", "conversationId": "agy-1", "paneId": "pane-1", "project": "alpha"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [{"name": "alpha", "statuses": [{"key": "agy_pane-1", "value": "Running", "paneID": "pane-1"}]}],
            }
        ),
    )

    monkeypatch.setattr(live, "LPM", lpm_exe)
    monkeypatch.setattr(live, "LAYOUT", layout_path)
    monkeypatch.setattr(live, "CHECKPOINTS", tmp_path / "cp.json")
    monkeypatch.setattr(live, "AGY_BINDINGS", agy_dir)
    monkeypatch.setattr(live, "BINDINGS", tmp_path / "agy-tabs")

    # Contradictory agy hook + codex layout on pane-1 rejects both
    with pytest.raises(RuntimeError, match="reused pane"):
        live.resolve(s_cx)
    with pytest.raises(RuntimeError, match="reused pane"):
        live.resolve(s_agy)

    # Restart with persisted binding -> mark_startup_unverified() downgrades to offline/stale,
    # and live.resolve() rejects delivery until freshly verified
    (agy_dir / "agy-1.json").unlink()
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [{"name": "alpha", "statuses": [{"key": "codex_pane-1__cx-1", "value": "Ready", "paneID": "pane-1"}]}],
            }
        ),
    )
    reg1 = live.configure_registry(db=db)
    try:
        assert live.resolve(s_cx) == "pane-1"
        reg2 = live.configure_registry(db=db)
        assert reg2.list_bindings()[0].identity_confidence == "stale"

        monkeypatch.setattr(
            "walk_bridge.lpm_client.subprocess.run",
            _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
        )
        with pytest.raises(RuntimeError):
            live.resolve(s_cx)
    finally:
        live.configure_registry(None)


@pytest.mark.parametrize("field_name", ["sessionId", "session_id", "conversationId"])
def test_astra_conflicting_status_session_id_on_same_pane_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field_name: str
) -> None:
    """Astra repro: layout maps pane-1 -> conv A, status on pane-1 carries conv B -> MUST reject."""
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"

    s_a = db.create_session(provider="codex", external_session_id="codex-A", source="discovered", project="alpha")
    _write_layout(
        layout_path,
        {"alpha": {"tabs": [{"keptId": "pane-1", "agentSession": {"provider": "codex", "sessionId": "codex-A"}}]}},
    )
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-1",
                                "value": "Running",
                                "paneID": "pane-1",
                                field_name: "codex-B",
                            }
                        ],
                    }
                ],
            }
        ),
    )

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=tmp_path / "lc",
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    binding = registry.resolve(s_a)
    assert binding.identity_confidence == "stale"
    assert binding.state == "unresolved"
    assert binding.pane_id == ""
    assert "reused pane" in binding.diagnostic.lower()


def test_walk_lifecycle_hook_and_registry_verification_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    lc_dir = tmp_path / "lifecycle-bindings"
    layout_path = tmp_path / "terminals.json"
    _write_layout(layout_path, {})

    s_codex = db.create_session(provider="codex", external_session_id="cx-100", source="discovered", project="alpha")
    s_claude = db.create_session(provider="claude", external_session_id="cl-200", source="discovered", project="alpha")

    status_cmds: list[list[str]] = []

    def fake_hook_run(cmd, **kwargs):
        status_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("walk_bridge.hooks.walk_lifecycle_hook.subprocess.run", fake_hook_run)

    # 1. Codex SessionStart -> active=True, no lpm status report when flag omitted
    rc = walk_lifecycle_hook.main(
        ["--provider", "codex", "--bindings-dir", str(lc_dir), "--lpm-exe", str(lpm_exe)],
        stdin_text=json.dumps({"session_id": "cx-100", "event": "SessionStart"}),
        env={"LPM_PANE_ID": "pane-10", "LPM_PROJECT_NAME": "alpha", "LPM_SESSION_ID": "wt-10"},
    )
    assert rc == 0
    assert status_cmds == []
    lc_file = lc_dir / "codex_pane-10.json"
    assert lc_file.exists()
    lc_data = json.loads(lc_file.read_text(encoding="utf-8"))
    assert lc_data["active"] is True
    assert lc_data["agent_state"] == "idle"
    assert lc_data["terminal_instance_id"] == "wt-10"

    # 2. Claude SessionStart + SessionEnd with --report-lpm-status
    walk_lifecycle_hook.main(
        ["--provider", "claude", "--bindings-dir", str(lc_dir), "--lpm-exe", str(lpm_exe), "--report-lpm-status"],
        stdin_text=json.dumps({"session_id": "cl-200", "hook_event_name": "SessionStart"}),
        env={"LPM_PANE_ID": "pane-20", "LPM_PROJECT_NAME": "alpha", "LPM_SESSION_ID": "wt-20"},
    )
    assert any(c[1:4] == ["set-status", "claude_code_pane-20__cl-200", "Ready"] for c in status_cmds)

    # 3. Antigravity Desktop never writes lifecycle binding
    res_desk = walk_lifecycle_hook.process_lifecycle_event(
        {"conversationId": "agy-desk-1", "transcriptPath": "C:/Users/u/.gemini/antigravity/brain/agy-desk-1"},
        env={"LPM_PANE_ID": "pane-30", "LPM_PROJECT_NAME": "alpha"},
        bindings_dir=lc_dir,
        lpm_exe=lpm_exe,
    )
    assert res_desk["provider"] == "antigravity-desktop"
    assert res_desk["wrote_binding"] is False

    # 4. Old hook event alone NEVER proves liveness when lpm status has no entry for pane-10
    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=lc_dir,
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner({"appReachable": True, "windowReady": True, "projects": []}),
    )
    b_idle_unverified = registry.resolve(s_codex)
    assert b_idle_unverified.identity_confidence == "hint_only"
    assert b_idle_unverified.state == "unresolved"

    # 5. When live lpm status agrees with active lifecycle binding, binding is verified
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {"key": "codex_pane-10__cx-100", "value": "Ready", "paneID": "pane-10"},
                            {"key": "claude_code_pane-20__cl-200", "value": "Ready", "paneID": "pane-20"},
                        ],
                    }
                ],
            }
        ),
    )
    b_cx = registry.resolve(s_codex)
    assert b_cx.identity_confidence == "verified"
    assert b_cx.pane_id == "pane-10"
    assert b_cx.state == "live"
    b_cl = registry.resolve(s_claude)
    assert b_cl.identity_confidence == "verified"
    assert b_cl.pane_id == "pane-20"

    # 6. SessionEnd sets active=False and invokes clear-status; registry rejects ended session
    monkeypatch.setattr("walk_bridge.hooks.walk_lifecycle_hook.subprocess.run", fake_hook_run)
    walk_lifecycle_hook.main(
        ["--provider", "claude", "--bindings-dir", str(lc_dir), "--lpm-exe", str(lpm_exe), "--report-lpm-status"],
        stdin_text=json.dumps({"session_id": "cl-200", "hook_event_name": "SessionEnd"}),
        env={"LPM_PANE_ID": "pane-20", "LPM_PROJECT_NAME": "alpha"},
    )
    assert any(c[1:3] == ["clear-status", "claude_code_pane-20__cl-200"] for c in status_cmds)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {"key": "codex_pane-10__cx-100", "value": "Ready", "paneID": "pane-10"},
                            {"key": "claude_code_pane-20__cl-200", "value": "Ready", "paneID": "pane-20"},
                        ],
                    }
                ],
            }
        ),
    )
    b_cl_ended = registry.resolve(s_claude)
    assert b_cl_ended.identity_confidence == "stale"
    assert b_cl_ended.state == "unresolved"
    assert b_cl_ended.pane_id == ""


def test_astra_generic_pane_status_without_session_id_is_pane_live_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "alpha": {
                "tabs": [
                    {
                        "keptId": "pane-1",
                        "historyKey": "hk-1",
                        "agentSession": {"provider": "codex", "sessionId": "conversation-A"},
                    }
                ]
            }
        },
    )
    s_codex = db.create_session(
        provider="codex",
        external_session_id="conversation-A",
        source="discovered",
        project="alpha",
    )

    # Generic pane/provider activity with NO current conversation ID and NO active lifecycle hook
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {"key": "codex_pane-1", "value": "Running", "paneID": "pane-1"},
                        ],
                    }
                ],
            }
        ),
    )

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=tmp_path / "lc",
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    binding = registry.resolve(s_codex)
    assert binding.identity_confidence == "pane_live_unverified"
    assert binding.state == "unresolved"
    assert binding.verified_at is None
    assert "cannot be verified" in binding.diagnostic.lower()

    monkeypatch.setattr(live, "LPM", lpm_exe)
    monkeypatch.setattr(live, "LAYOUT", layout_path)
    monkeypatch.setattr(live, "CHECKPOINTS", tmp_path / "cp.json")
    monkeypatch.setattr(live, "AGY_BINDINGS", tmp_path / "agy")
    monkeypatch.setattr(live, "LIFECYCLE_BINDINGS", tmp_path / "lc")
    monkeypatch.setattr(live, "BINDINGS", tmp_path / "agy-tabs")
    live.configure_registry(db=db, lpm_client=client)
    try:
        with pytest.raises(RuntimeError, match="cannot be verified"):
            live.resolve(s_codex)
    finally:
        live.configure_registry(None)


def test_reused_terminal_instance_id_mismatch_blocks_lifecycle_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    lc_dir = tmp_path / "lc"
    layout_path = tmp_path / "terminals.json"
    _write_layout(layout_path, {})

    s_codex = db.create_session(
        provider="codex",
        external_session_id="cx-100",
        source="discovered",
        project="alpha",
    )
    walk_lifecycle_hook.main(
        ["--provider", "codex", "--bindings-dir", str(lc_dir), "--lpm-exe", str(lpm_exe)],
        stdin_text=json.dumps({"session_id": "cx-100", "event": "SessionStart"}),
        env={"LPM_PANE_ID": "pane-10", "LPM_PROJECT_NAME": "alpha", "LPM_SESSION_ID": "wt-old"},
    )

    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-10__cx-100",
                                "value": "Ready",
                                "paneID": "pane-10",
                                "terminalInstanceId": "wt-new",
                            }
                        ],
                    }
                ],
            }
        ),
    )

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=lc_dir,
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    binding = registry.resolve(s_codex)
    assert binding.identity_confidence == "stale"
    assert binding.state == "unresolved"
    assert binding.pane_id == ""
    assert "terminal_instance_id mismatch" in binding.diagnostic.lower()


def test_lifecycle_hook_verifies_idle_codex_with_ready_status_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    lc_dir = tmp_path / "lc"
    layout_path = tmp_path / "terminals.json"
    _write_layout(layout_path, {})

    s_codex = db.create_session(
        provider="codex",
        external_session_id="cx-idle",
        source="discovered",
        project="alpha",
    )
    walk_lifecycle_hook.main(
        ["--provider", "codex", "--bindings-dir", str(lc_dir), "--lpm-exe", str(lpm_exe)],
        stdin_text=json.dumps({"session_id": "cx-idle", "event": "Stop"}),
        env={"LPM_PANE_ID": "pane-1", "LPM_PROJECT_NAME": "alpha", "LPM_SESSION_ID": "wt-1"},
    )

    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-1__cx-idle",
                                "value": "Ready",
                                "paneID": "pane-1",
                                "terminalInstanceId": "wt-1",
                            }
                        ],
                    }
                ],
            }
        ),
    )

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=lc_dir,
    )
    registry = SessionRegistry(db=db, lpm_client=client)
    binding = registry.resolve(s_codex)
    assert binding.identity_confidence == "verified"
    assert binding.state == "live"
    assert binding.agent_status == "idle"
    assert binding.pane_id == "pane-1"


def test_correction_a_stale_lifecycle_registration_and_corroboration_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify all 6 Correction A cases for lifecycle registration corroboration."""
    db = _make_db(tmp_path)
    lpm_exe = tmp_path / "lpm-cli.exe"
    lpm_exe.write_text("", encoding="utf-8")
    lc_dir = tmp_path / "lc"
    lc_dir.mkdir(parents=True, exist_ok=True)
    layout_path = tmp_path / "terminals.json"
    _write_layout(
        layout_path,
        {
            "alpha": {
                "tabs": [
                    {
                        "keptId": "pane-1",
                        "historyKey": "hk-1",
                        "agentSession": {"provider": "codex", "sessionId": "conversation-A"},
                    }
                ]
            }
        },
    )
    sess = db.create_session(
        provider="codex",
        external_session_id="conversation-A",
        source="discovered",
        project="alpha",
    )

    def _write_lc(
        *,
        ext_sid: str = "conversation-A",
        pane_id: str = "pane-1",
        term_id: str = "expired",
        recorded_at: str = "2020-01-01T00:00:00Z",
        active: bool = True,
    ) -> None:
        (lc_dir / f"codex_{pane_id}.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": "codex",
                    "external_session_id": ext_sid,
                    "pane_id": pane_id,
                    "project": "alpha",
                    "terminal_instance_id": term_id,
                    "event_type": "SessionStart",
                    "agent_state": "idle",
                    "recorded_at": recorded_at,
                    "active": active,
                }
            ),
            encoding="utf-8",
        )

    client = LpmClient(
        lpm_exe=lpm_exe,
        terminals_path=layout_path,
        checkpoints_path=tmp_path / "cp.json",
        agy_bindings_dir=tmp_path / "agy",
        lifecycle_bindings_dir=lc_dir,
    )
    registry = SessionRegistry(db=db, lpm_client=client)

    # Case 1: Stale registration (terminal_instance_id="expired", old recorded_at) + generic pane status -> unresolved
    _write_lc(term_id="expired", recorded_at="2020-01-01T00:00:00Z", active=True)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [{"key": "codex_pane-1", "value": "Running", "paneID": "pane-1"}],
                    }
                ],
            }
        ),
    )
    b1 = registry.resolve(sess)
    assert b1.identity_confidence == "pane_live_unverified"
    assert b1.state == "unresolved"
    assert b1.verified_at is None
    assert "corroborated" in b1.diagnostic.lower()

    # Case 2: Mismatched terminal_instance_id -> stale / unresolved
    _write_lc(term_id="wt-old", active=True)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-1",
                                "value": "Running",
                                "paneID": "pane-1",
                                "terminalInstanceId": "wt-new",
                            }
                        ],
                    }
                ],
            }
        ),
    )
    b2 = registry.resolve(sess)
    assert b2.identity_confidence == "stale"
    assert b2.state == "unresolved"
    assert b2.pane_id == ""

    # Case 3: Matching independently corroborated non-empty terminal_instance_id -> verified
    _write_lc(term_id="wt-current-42", recorded_at="2020-01-01T00:00:00Z", active=True)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-1",
                                "value": "Running",
                                "paneID": "pane-1",
                                "terminalInstanceId": "wt-current-42",
                            }
                        ],
                    }
                ],
            }
        ),
    )
    b3 = registry.resolve(sess)
    assert b3.identity_confidence == "verified"
    assert b3.state == "working"
    assert b3.pane_id == "pane-1"
    assert b3.verified_at is not None

    # Case 4: Matching current conversation UUID in live status -> verified
    _write_lc(term_id="", active=True)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-1__conversation-A",
                                "value": "Waiting",
                                "paneID": "pane-1",
                            }
                        ],
                    }
                ],
            }
        ),
    )
    b4 = registry.resolve(sess)
    assert b4.identity_confidence == "verified"
    assert b4.state == "waiting"
    assert b4.pane_id == "pane-1"

    # Case 5: Closed and reused pane (different session on pane-1) -> stale / unresolved
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [
                            {
                                "key": "codex_pane-1__conversation-B",
                                "value": "Running",
                                "paneID": "pane-1",
                            }
                        ],
                    }
                ],
            }
        ),
    )
    b5 = registry.resolve(sess)
    assert b5.identity_confidence == "stale"
    assert b5.state == "unresolved"
    assert b5.pane_id == ""

    # Case 6: Missing SessionEnd event (old active=True hook after pane restarted without corroborating instance ID)
    _write_lc(term_id="", recorded_at="2026-12-27T01:00:00Z", active=True)
    monkeypatch.setattr(
        "walk_bridge.lpm_client.subprocess.run",
        _fake_lpm_status_runner(
            {
                "appReachable": True,
                "windowReady": True,
                "projects": [
                    {
                        "name": "alpha",
                        "statuses": [{"key": "codex_pane-1", "value": "Ready", "paneID": "pane-1"}],
                    }
                ],
            }
        ),
    )
    b6 = registry.resolve(sess)
    assert b6.identity_confidence == "pane_live_unverified"
    assert b6.state == "unresolved"
    assert b6.verified_at is None
