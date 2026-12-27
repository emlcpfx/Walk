"""Incremental, provider-specific transcript ingestion for Walk Voice Bridge."""

from .antigravity import AntigravityTranscriptReader
from .base import (
    NormalizedTranscriptMessage,
    ParseResult,
    derive_project,
    utc_now_iso,
)
from .claude import ClaudeTranscriptReader
from .codex import CodexTranscriptReader
from .incremental import (
    IncrementalReadResult,
    IndexedJsonLine,
    commit_incremental_ingestion,
    read_incremental_jsonl,
)

__all__ = [
    "AntigravityTranscriptReader",
    "ClaudeTranscriptReader",
    "CodexTranscriptReader",
    "IncrementalReadResult",
    "IndexedJsonLine",
    "NormalizedTranscriptMessage",
    "ParseResult",
    "commit_incremental_ingestion",
    "derive_project",
    "read_incremental_jsonl",
    "utc_now_iso",
]
