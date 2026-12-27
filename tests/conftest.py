"""Shared synthetic fixtures for offline Walk Voice Bridge baseline tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.models import AdapterResponse, SessionRecord


@pytest.fixture
def isolated_config(tmp_path: Path) -> BridgeConfig:
    """BridgeConfig with every filesystem path isolated inside tmp_path."""
    workspaces = tmp_path / "workspaces"
    default_proj = workspaces / "demo-project"
    default_proj.mkdir(parents=True)
    (workspaces / "other-app").mkdir(parents=True)

    claude_dir = tmp_path / "claude_projects"
    codex_dir = tmp_path / "codex_sessions"
    agy_dir = tmp_path / "agy_brain"
    agy_cli_dir = tmp_path / "agy_cli_brain"
    web_dir = tmp_path / "web"
    for d in (claude_dir, codex_dir, agy_dir, agy_cli_dir, web_dir):
        d.mkdir(parents=True)
    (web_dir / "index.html").write_text("<html><body>Walk Test</body></html>", encoding="utf-8")

    return BridgeConfig(
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        audio_cache_dir=tmp_path / "data" / "audio",
        sessions_file=tmp_path / "data" / "sessions.json",
        web_dir=web_dir,
        kokoro_python=tmp_path / "nonexistent_kokoro_python.exe",
        default_cwd=default_proj,
        workspaces_root=workspaces,
        claude_projects_dir=claude_dir,
        codex_sessions_dir=codex_dir,
        antigravity_brain_dir=agy_dir,
        antigravity_cli_brain_dir=agy_cli_dir,
    )


class FakeTTS:
    """Offline stub replacing LocalKokoroTTS so no speech models or ffmpeg run."""

    def __init__(self, audio_dir: Path) -> None:
        self.audio_dir = audio_dir
        self.calls: list[str] = []

    def synthesize_mp3(self, text: str, voice=None, speed=None) -> Path:
        self.calls.append(text)
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        out = self.audio_dir / f"fake_{len(self.calls)}.mp3"
        out.write_bytes(b"FAKE_MP3")
        return out

    def warmup(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


class FakeAdapter:
    """Offline stub replacing CLI/SDK agent adapters."""

    def __init__(self, name: str, reply: str = "Synthetic reply.", ext_id: str = "ext-123") -> None:
        self.name = name
        self.reply = reply
        self.ext_id = ext_id
        self.calls: list[tuple[str, str]] = []

    async def send(self, session: SessionRecord, user_text: str) -> AdapterResponse:
        self.calls.append((session.id, user_text))
        return AdapterResponse(
            spoken_text=self.reply,
            full_text=self.reply,
            external_session_id=self.ext_id,
        )

    async def close(self) -> None:
        return None
