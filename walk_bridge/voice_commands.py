"""Voice command parser for hands-free backend, session, and project switching."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .models import BackendName


@dataclass
class ParsedCommand:
    action: str  # "switch_backend", "new_session", "list_sessions", "switch_session_index", "status", "switch_project"
    backend: Optional[BackendName] = None
    index: Optional[int] = None
    query: str = ""


_BACKEND_PATTERNS: list[tuple[re.Pattern[str], BackendName]] = [
    (re.compile(r"\bclaude(?:\s+code)?\b", re.I), "claude"),
    (re.compile(r"\b(?:codex|chat\s*gpt|chatgpt|open\s*ai)\b", re.I), "codex"),
    (re.compile(r"\b(?:anti[\s-]*gravity|antigravity|agy)\b", re.I), "antigravity"),
]

_WORD_NUMBERS = {
    "one": 1,
    "first": 1,
    "two": 2,
    "second": 2,
    "three": 3,
    "third": 3,
    "four": 4,
    "fourth": 4,
    "five": 5,
    "fifth": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}


def _extract_backend(text: str) -> Optional[BackendName]:
    for pat, name in _BACKEND_PATTERNS:
        if pat.search(text):
            return name
    return None


def parse_voice_command(transcript: str) -> Optional[ParsedCommand]:
    """Return a ParsedCommand if the utterance is a walk-bridge control command, else None."""
    cleaned = transcript.strip().rstrip(".!?")
    lower = cleaned.lower()

    if not lower:
        return None

    # Status / where am I
    if re.match(r"^(?:where am i|status|what session|which session|current session|who am i talking to)$", lower):
        return ParsedCommand(action="status")

    # List sessions
    if re.match(r"^(?:list|show|what are my)\s+(?:the\s+)?sessions?\b", lower):
        return ParsedCommand(action="list_sessions", backend=_extract_backend(lower))

    # Resume / switch to session number N
    m_num = re.match(
        r"^(?:switch to|resume|open|use|load)\s+session\s+(?:number\s+)?(\d+|one|two|three|four|five|six|seven|eight|nine|ten|first|second|third|fourth|fifth)$",
        lower,
    )
    if m_num:
        raw = m_num.group(1)
        idx = int(raw) if raw.isdigit() else _WORD_NUMBERS[raw]
        return ParsedCommand(action="switch_session_index", index=idx)

    # New session (optionally specifying backend and/or project)
    m_new = re.match(r"^(?:start\s+(?:a\s+)?|create\s+(?:a\s+)?)?new\s+(?:(?P<rest>.+?)\s+)?session(?:\s+(?:in|on|for)\s+(?P<proj>.+))?$", lower)
    if m_new:
        rest = m_new.group("rest") or ""
        proj = (m_new.group("proj") or "").strip()
        backend = _extract_backend(rest) or _extract_backend(lower)
        return ParsedCommand(action="new_session", backend=backend, query=proj)

    # Switch backend (e.g. "switch to claude", "use codex", "talk to antigravity")
    if re.match(r"^(?:switch to|use|talk to|change to|go to)\s+", lower):
        backend = _extract_backend(lower)
        if backend:
            m_proj = re.search(r"\b(?:in|on|for)\s+(?:project\s+|repo\s+)?([a-zA-Z0-9_\-\s]+)$", cleaned, re.I)
            proj = m_proj.group(1).strip() if m_proj else ""
            return ParsedCommand(action="switch_backend", backend=backend, query=proj)

        m_proj_only = re.match(r"^(?:switch to|use|open|go to)\s+(?:project|repo|folder)\s+(.+)$", lower)
        if m_proj_only:
            return ParsedCommand(action="switch_project", query=m_proj_only.group(1).strip())

    return None
