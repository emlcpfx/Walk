"""Base adapter interface and speech-cleaning helpers."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

from ..config import BridgeConfig
from ..models import AdapterResponse, BackendName, SessionRecord


def clean_for_speech(text: str, max_chars: int | None = 900) -> str:
    """Strip markdown artifacts so Kokoro-82M reads cleanly and naturally."""
    s = text.strip()
    # Replace fenced code blocks with a brief spoken cue
    s = re.sub(r"```[\s\S]*?```", " (code snippet omitted for voice) ", s)
    # Remove inline backticks and markdown links [label](url) -> label
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = s.replace("`", "")
    # Remove markdown headings, bold/italic markers, bullet prefixes
    s = re.sub(r"^[#>*\-+]+\s*", "", s, flags=re.M)
    s = re.sub(r"[*_~]+", "", s)
    # Collapse whitespace
    s = re.sub(r"\s+", " ", s).strip()
    if max_chars is not None and len(s) > max_chars:
        cut = s[:max_chars].rsplit(".", 1)[0]
        s = (cut + ".") if len(cut) > 120 else (s[:max_chars].rstrip() + "...")
    return s


class AgentAdapter(ABC):
    name: BackendName

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config

    @abstractmethod
    async def send(self, session: SessionRecord, user_text: str) -> AdapterResponse:
        """Send a user turn to this backend and return spoken + full response."""

    async def close(self) -> None:
        """Optional cleanup hook on server shutdown."""
        return None
