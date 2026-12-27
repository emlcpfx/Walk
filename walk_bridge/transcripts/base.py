"""Normalized transcript message models and shared helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from ..models import ProviderName


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def derive_project(cwd: str) -> str:
    """Derive a human-readable project folder name from ``cwd``."""
    if not cwd:
        return ""
    name = Path(cwd).name
    return name or cwd


@dataclass
class NormalizedTranscriptMessage:
    """Provider-normalized message extracted from a local agent transcript."""

    provider: ProviderName
    external_session_id: str
    source_message_id: str
    role: Literal["user", "assistant", "system"]
    markdown_text: str
    turn_id: str = ""
    created_at: str = ""
    is_final: bool = True
    completion_status: str = "completed"
    source_path: str = ""
    project: str = ""
    cwd: str = ""
    is_subagent: bool = False
    truncated: bool = False
    is_authoritative: bool = False
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_db_message(
        self,
        *,
        speech_text: str = "",
        read_at: Optional[str] = None,
        listened_at: Optional[str] = None,
        playback_eligible: Optional[bool] = None,
        auto_enqueue_playback: Optional[bool] = None,
        source_generation: Optional[int] = None,
    ) -> dict[str, Any]:
        """Convert to the dictionary payload accepted by ``WalkDatabase``."""
        raw_offset = self.provenance.get("byte_offset")
        source_byte_offset = int(raw_offset) if raw_offset is not None else -1
        payload: dict[str, Any] = {
            "role": self.role,
            "markdown_text": self.markdown_text,
            "speech_text": speech_text,
            "source_message_id": self.source_message_id,
            "created_at": self.created_at or utc_now_iso(),
            "read_at": read_at,
            "listened_at": listened_at,
            "is_authoritative": self.is_authoritative,
            "source_path": self.source_path,
            "source_byte_offset": source_byte_offset,
            "turn_id": self.turn_id or str(self.provenance.get("turn_id") or ""),
        }
        if source_generation is not None:
            payload["source_generation"] = int(source_generation)
        if playback_eligible is not None:
            payload["playback_eligible"] = bool(playback_eligible)
        if auto_enqueue_playback is not None:
            payload["auto_enqueue_playback"] = bool(auto_enqueue_playback)
        return payload


@dataclass
class ParseResult:
    """Result of parsing an incremental slice (or full file) of a transcript."""

    provider: ProviderName
    source_path: str
    external_session_id: str = ""
    cwd: str = ""
    project: str = ""
    is_subagent: bool = False
    messages: list[NormalizedTranscriptMessage] = field(default_factory=list)
    last_source_id: str = ""
    byte_offset: int = 0
    file_size: int = 0
    mtime_ns: int = 0
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    parser_state: dict[str, Any] = field(default_factory=dict)
    reconciliations: list[dict[str, Any]] = field(default_factory=list)
