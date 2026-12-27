"""Agent backend adapters for Walk Voice Bridge."""

from .antigravity_adapter import AntigravityAdapter
from .base import AgentAdapter, clean_for_speech
from .claude_adapter import ClaudeAdapter
from .codex_adapter import CodexAdapter

__all__ = [
    "AgentAdapter",
    "AntigravityAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "clean_for_speech",
]
