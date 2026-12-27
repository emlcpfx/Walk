"""Shared data models for sessions, turns, and voice commands."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

BackendName = Literal["claude", "codex", "antigravity"]
ProviderName = Literal["codex", "claude", "antigravity-desktop", "antigravity-cli"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def provider_to_backend(provider: str) -> BackendName:
    raw = str(provider or "").strip().lower()
    if raw == "claude":
        return "claude"
    if raw == "codex":
        return "codex"
    return "antigravity"


def backend_to_provider(
    backend: str,
    meta: dict[str, Any] | None = None,
    title: str = "",
) -> ProviderName:
    raw = str(backend or "").strip().lower()
    if raw == "claude":
        return "claude"
    if raw == "codex":
        return "codex"
    if raw == "antigravity-cli":
        return "antigravity-cli"
    if raw == "antigravity-desktop":
        return "antigravity-desktop"
    meta_dict = meta or {}
    transcript_path = str(meta_dict.get("transcript_path", "")).lower()
    explicit_provider = str(meta_dict.get("provider", "")).lower()
    if (
        "antigravity-cli" in transcript_path
        or explicit_provider == "antigravity-cli"
        or "antigravity cli" in title.lower()
    ):
        return "antigravity-cli"
    return "antigravity-desktop"


@dataclass
class HistoryEntry:
    role: Literal["user", "assistant"]
    text: str
    timestamp: str = field(default_factory=utc_now_iso)


@dataclass
class SessionRecord:
    id: str
    backend: BackendName
    title: str
    cwd: str
    external_session_id: str = ""
    source: Literal["bridge", "discovered"] = "bridge"
    updated_at: str = field(default_factory=utc_now_iso)
    history: list[HistoryEntry] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    provider: str = ""
    created_at: str = ""
    project: str = ""

    def __post_init__(self) -> None:
        if not self.provider:
            self.provider = backend_to_provider(self.backend, meta=self.meta, title=self.title)
        if not self.created_at:
            self.created_at = self.updated_at
        if not self.project and self.cwd:
            self.project = Path(self.cwd).name or self.cwd

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "backend": self.backend,
            "title": self.title,
            "cwd": self.cwd,
            "external_session_id": self.external_session_id,
            "source": self.source,
            "updated_at": self.updated_at,
            "history": [asdict(h) for h in self.history[-20:]],
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionRecord":
        history = [
            HistoryEntry(
                role=h.get("role", "user"),
                text=h.get("text", ""),
                timestamp=h.get("timestamp", utc_now_iso()),
            )
            for h in data.get("history", [])
        ]
        return cls(
            id=data["id"],
            backend=data["backend"],
            title=data.get("title", "Untitled session"),
            cwd=data.get("cwd", ""),
            external_session_id=data.get("external_session_id", ""),
            source=data.get("source", "bridge"),
            updated_at=data.get("updated_at", utc_now_iso()),
            history=history,
            meta=data.get("meta", {}),
        )


@dataclass
class AdapterResponse:
    spoken_text: str
    full_text: str
    external_session_id: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TurnOutput:
    transcript: str
    reply_text: str
    spoken_text: str
    backend: BackendName
    session_id: str
    session_title: str
    cwd: str
    audio_url: str = ""
    is_command: bool = False
    error: str = ""
    timing_ms: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
