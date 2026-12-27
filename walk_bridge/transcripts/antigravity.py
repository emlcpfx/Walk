"""Antigravity Desktop & CLI transcript reader (`transcript.jsonl` + `transcript_full.jsonl`)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlparse

from ..models import ProviderName
from .base import NormalizedTranscriptMessage, ParseResult, derive_project
from .incremental import IndexedJsonLine, read_incremental_jsonl


def infer_antigravity_provider(source_path: str | Path) -> ProviderName:
    """Distinguish ``antigravity-cli`` from ``antigravity-desktop`` by path."""
    lowered = str(source_path).lower()
    if "antigravity-cli" in lowered:
        return "antigravity-cli"
    return "antigravity-desktop"


def _uri_to_cwd(raw_uri: str) -> str:
    text = str(raw_uri or "").strip()
    if not text:
        return ""
    if text.startswith("file://"):
        parsed = urlparse(text)
        path_str = unquote(parsed.path or "")
        # On Windows, file:///D:/Work/... parses as /D:/Work/...
        if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        return path_str
    return text


def _parse_workspace_uris(raw: Any) -> str:
    if isinstance(raw, list) and raw:
        return _uri_to_cwd(str(raw[0]))
    if isinstance(raw, str) and raw.strip():
        stripped = raw.strip()
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
                if isinstance(loaded, list) and loaded:
                    return _uri_to_cwd(str(loaded[0]))
            except json.JSONDecodeError:
                pass
        return _uri_to_cwd(stripped)
    return ""


def _lookup_summary_metadata(transcript_path: Path, conv_id: str) -> dict[str, Any]:
    """Read-only lookup in optional ``conversation_summaries.db`` for nesting/cwd metadata."""
    if not conv_id:
        return {}
    candidates = [
        transcript_path.parents[4] / "conversation_summaries.db" if len(transcript_path.parents) > 4 else None,
        transcript_path.parents[3] / "conversation_summaries.db"
        if len(transcript_path.parents) > 3
        else None,
        transcript_path.parents[2] / "conversation_summaries.db"
        if len(transcript_path.parents) > 2
        else None,
    ]
    db_path = next((p for p in candidates if p is not None and p.exists()), None)
    if db_path is None:
        return {}

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        tables = [
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        ]
        for table in tables:
            safe_table = '"' + table.replace('"', '""') + '"'
            cols = {
                r["name"]
                for r in conn.execute(f"PRAGMA table_info({safe_table})").fetchall()
            }
            if "conversation_id" not in cols:
                continue
            row = conn.execute(
                f"SELECT * FROM {safe_table} WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
            if row is not None:
                d = dict(row)
                nesting = int(d.get("nesting_depth") or 0)
                parent_id = str(d.get("parent_conversation_id") or "")
                non_top = bool(d.get("non_top_level") or False)
                return {
                    "is_subagent": nesting > 0 or bool(parent_id) or non_top,
                    "cwd": _parse_workspace_uris(d.get("workspace_uris")),
                    "title": str(d.get("title") or ""),
                    "nesting_depth": nesting,
                    "parent_conversation_id": parent_id,
                }
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()
    return {}


def _load_full_steps(full_path: Path) -> dict[int, str]:
    """Load ``step_index -> content`` from sibling ``transcript_full.jsonl``."""
    steps: dict[int, str] = {}
    if not full_path.exists():
        return steps
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                step_idx = obj.get("step_index")
                content = obj.get("content")
                if isinstance(step_idx, int) and isinstance(content, str) and content.strip():
                    steps[step_idx] = content.strip()
    except OSError:
        return steps
    return steps


class AntigravityTranscriptReader:
    """Incremental parser for Antigravity Desktop and CLI ``transcript.jsonl`` files."""

    def parse_records(
        self,
        records: list[IndexedJsonLine],
        *,
        source_path: str,
        provider: Optional[ProviderName] = None,
        external_session_id: str = "",
        cwd: str = "",
        is_subagent: Optional[bool] = None,
        include_user: bool = True,
        full_transcript_path: Optional[Path] = None,
        parser_state: Optional[dict[str, Any]] = None,
    ) -> ParseResult:
        src_path = Path(source_path) if source_path else Path(".")
        resolved_provider: ProviderName = provider or infer_antigravity_provider(source_path)
        conv_id = external_session_id
        if not conv_id and len(src_path.parents) >= 3:
            conv_id = src_path.parents[2].name

        summary_meta = _lookup_summary_metadata(src_path, conv_id) if source_path else {}
        resolved_cwd = cwd or summary_meta.get("cwd", "")
        resolved_subagent = (
            is_subagent
            if is_subagent is not None
            else bool(summary_meta.get("is_subagent", False))
        )
        project = derive_project(resolved_cwd)

        needs_full = any(
            isinstance(rec.data.get("truncated_fields"), list)
            and "content" in rec.data.get("truncated_fields", [])
            for rec in records
        )
        full_steps: dict[int, str] = {}
        if needs_full:
            sibling_full = full_transcript_path or (src_path.parent / "transcript_full.jsonl")
            full_steps = _load_full_steps(sibling_full)

        messages: list[NormalizedTranscriptMessage] = []
        for rec in records:
            obj = rec.data
            source = str(obj.get("source") or "").upper()
            rec_type = str(obj.get("type") or "").upper()
            status = str(obj.get("status") or "").upper()
            step_idx = obj.get("step_index")
            created_at = str(obj.get("created_at") or "")

            if include_user and source == "USER_EXPLICIT" and rec_type == "USER_INPUT" and status == "DONE":
                content = obj.get("content")
                if isinstance(content, str) and content.strip():
                    src_msg_id = (
                        f"agy:user:step:{step_idx}"
                        if isinstance(step_idx, int)
                        else f"agy:user:offset:{rec.byte_offset}"
                    )
                    messages.append(
                        NormalizedTranscriptMessage(
                            provider=resolved_provider,
                            external_session_id=conv_id,
                            source_message_id=src_msg_id,
                            turn_id=str(step_idx) if isinstance(step_idx, int) else "",
                            role="user",
                            markdown_text=content.strip(),
                            created_at=created_at,
                            is_final=True,
                            completion_status="done",
                            source_path=source_path,
                            project=project,
                            cwd=resolved_cwd,
                            is_subagent=resolved_subagent,
                            truncated=False,
                            provenance={
                                "step_index": step_idx,
                                "byte_offset": rec.byte_offset,
                            },
                        )
                    )
                continue

            if source == "MODEL" and rec_type == "PLANNER_RESPONSE" and status == "DONE":
                if obj.get("tool_calls"):
                    continue
                content = obj.get("content")
                raw_text = content.strip() if isinstance(content, str) else ""
                trunc_fields = obj.get("truncated_fields") or []
                was_truncated = False

                if isinstance(trunc_fields, list) and "content" in trunc_fields:
                    if isinstance(step_idx, int) and step_idx in full_steps:
                        raw_text = full_steps[step_idx]
                        was_truncated = False
                    else:
                        was_truncated = True

                if not raw_text:
                    continue

                src_msg_id = (
                    f"agy:step:{step_idx}"
                    if isinstance(step_idx, int)
                    else f"agy:offset:{rec.byte_offset}"
                )
                messages.append(
                    NormalizedTranscriptMessage(
                        provider=resolved_provider,
                        external_session_id=conv_id,
                        source_message_id=src_msg_id,
                        turn_id=str(step_idx) if isinstance(step_idx, int) else "",
                        role="assistant",
                        markdown_text=raw_text,
                        created_at=created_at,
                        is_final=True,
                        completion_status="done",
                        source_path=source_path,
                        project=project,
                        cwd=resolved_cwd,
                        is_subagent=resolved_subagent,
                        truncated=was_truncated,
                        provenance={
                            "step_index": step_idx,
                            "model": obj.get("model", ""),
                            "byte_offset": rec.byte_offset,
                        },
                    )
                )

        last_source_id = messages[-1].source_message_id if messages else ""
        return ParseResult(
            provider=resolved_provider,
            source_path=source_path,
            external_session_id=conv_id,
            cwd=resolved_cwd,
            project=project,
            is_subagent=resolved_subagent,
            messages=messages,
            last_source_id=last_source_id,
            metadata=summary_meta,
        )

    def read_file(
        self,
        path: Path | str,
        *,
        byte_offset: int = 0,
        provider: Optional[ProviderName] = None,
        external_session_id: str = "",
        cwd: str = "",
        is_subagent: Optional[bool] = None,
        include_user: bool = True,
    ) -> ParseResult:
        """Read and parse complete lines from ``path`` starting at ``byte_offset``."""
        chunk = read_incremental_jsonl(path, byte_offset=byte_offset)
        result = self.parse_records(
            chunk.records,
            source_path=str(path),
            provider=provider,
            external_session_id=external_session_id,
            cwd=cwd,
            is_subagent=is_subagent,
            include_user=include_user,
        )
        result.byte_offset = chunk.end_offset
        result.file_size = chunk.file_size
        result.mtime_ns = chunk.mtime_ns
        result.warnings.extend(chunk.warnings)
        if chunk.io_error:
            result.warnings.append(f"io_error:{chunk.io_error}")
        return result
