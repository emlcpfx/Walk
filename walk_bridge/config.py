"""Centralized configuration and paths for Walk Voice Bridge."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def _parse_allowed_session_ids(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        parts = []
        for item in raw:
            parts.extend(part.strip() for part in str(item or "").split(","))
    else:
        return ()
    return tuple(dict.fromkeys(part for part in parts if part))


def _default_allowed_session_ids() -> tuple[str, ...]:
    return _parse_allowed_session_ids(os.environ.get("WALK_ALLOWED_SESSION_IDS", ""))


def _default_data_dir() -> Path:
    env_dir = os.environ.get("WALK_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path(__file__).resolve().parent.parent / "data"


@dataclass(frozen=True)
class BridgeConfig:
    mobile_only: bool = False
    root_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    data_dir: Path = field(default_factory=_default_data_dir)
    audio_cache_dir: Path = None  # type: ignore[assignment]
    sessions_file: Path = None  # type: ignore[assignment]
    db_path: Path = None  # type: ignore[assignment]
    web_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent / "web")

    # Local tool paths (never modifies conda)
    kokoro_python: Path = field(
        default_factory=lambda: Path(
            os.environ.get(
                "WALK_KOKORO_PYTHON",
                Path.cwd() / ".kokoro-venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
            )
        )
    )
    kokoro_voice: str = os.environ.get("WALK_KOKORO_VOICE", "am_michael")
    kokoro_speed: float = float(os.environ.get("WALK_KOKORO_SPEED", "1.12"))

    # Whisper STT settings (local, zero API keys)
    whisper_model: str = os.environ.get("WALK_WHISPER_MODEL", "base.en")
    whisper_device: str = os.environ.get("WALK_WHISPER_DEVICE", "auto")
    whisper_compute_type: str = os.environ.get("WALK_WHISPER_COMPUTE", "int8")

    # Default workspace roots for quick voice switching
    default_cwd: Path = field(
        default_factory=lambda: Path(os.environ.get("WALK_DEFAULT_CWD", Path.cwd()))
    )
    workspaces_root: Path = field(
        default_factory=lambda: Path(os.environ.get("WALK_WORKSPACES_ROOT", Path.home() / "Developer"))
    )

    # External session discovery paths
    claude_projects_dir: Path = field(default_factory=lambda: Path.home() / ".claude" / "projects")
    codex_sessions_dir: Path = field(default_factory=lambda: Path.home() / ".codex" / "sessions")
    antigravity_brain_dir: Path = field(default_factory=lambda: Path.home() / ".gemini" / "antigravity" / "brain")
    antigravity_cli_brain_dir: Path = field(default_factory=lambda: Path.home() / ".gemini" / "antigravity-cli" / "brain")

    # Voice instruction appended to subscription agent prompts so no paid summarizer API is needed
    voice_style_instruction: str = (
        "[Voice Walk Mode: Reply in 1 to 2 short, natural spoken sentences (under 35 words) "
        "for AirPods playback while walking. No markdown, file paths, or code blocks unless asked.]"
    )

    host: str = os.environ.get("WALK_HOST", "127.0.0.1")
    port: int = int(os.environ.get("WALK_PORT", "8766"))
    allowed_session_ids: tuple[str, ...] = field(default_factory=_default_allowed_session_ids)

    def __post_init__(self) -> None:
        if self.audio_cache_dir is None:
            object.__setattr__(self, "audio_cache_dir", self.data_dir / "audio")
        if self.sessions_file is None:
            object.__setattr__(self, "sessions_file", self.data_dir / "sessions.json")
        if self.db_path is None:
            object.__setattr__(self, "db_path", self.data_dir / "walk.db")
        object.__setattr__(
            self,
            "allowed_session_ids",
            _parse_allowed_session_ids(self.allowed_session_ids),
        )

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.audio_cache_dir, self.db_path.parent):
            path.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
