"""Claude Code transcript reader (`~/.claude/projects/<project>/<session>.jsonl`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .base import NormalizedTranscriptMessage, ParseResult, derive_project
from .incremental import IndexedJsonLine, normalize_source_key, read_incremental_jsonl

TERMINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "refusal"})


def _extract_claude_text(content: Any, *, allow_tool_result: bool = False) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "")
            if btype == "text":
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            elif allow_tool_result and btype == "tool_result":
                continue
        return "\n".join(parts).strip()
    return ""


def _is_claude_subagent_path(path: Path) -> bool:
    return path.name.startswith("agent-") or "subagents" in path.parts


@dataclass
class _PendingClaudeMessage:
    key: str
    msg_id: str
    uuid: str
    turn_id: str
    created_at: str
    first_offset: int
    text_parts: list[str] = field(default_factory=list)
    stop_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "msg_id": self.msg_id,
            "uuid": self.uuid,
            "turn_id": self.turn_id,
            "created_at": self.created_at,
            "first_offset": self.first_offset,
            "text_parts": list(self.text_parts),
            "stop_reason": self.stop_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "_PendingClaudeMessage":
        return cls(
            key=str(data.get("key") or ""),
            msg_id=str(data.get("msg_id") or ""),
            uuid=str(data.get("uuid") or ""),
            turn_id=str(data.get("turn_id") or ""),
            created_at=str(data.get("created_at") or ""),
            first_offset=int(data.get("first_offset") or 0),
            text_parts=[str(p) for p in (data.get("text_parts") or [])],
            stop_reason=data.get("stop_reason"),
        )


class ClaudeTranscriptReader:
    """Incremental parser for Claude Code JSONL transcripts with durable multi-block aggregation."""

    provider = "claude"

    def __init__(self) -> None:
        self._pending: dict[str, dict[str, _PendingClaudeMessage]] = {}

    def clear_pending(self, source_path: str | Path) -> None:
        """Drop any buffered partial ``message.id`` state (e.g. on file truncation)."""
        self._pending.pop(normalize_source_key(source_path), None)

    def parse_records(
        self,
        records: list[IndexedJsonLine],
        *,
        source_path: str,
        external_session_id: str = "",
        cwd: str = "",
        is_subagent: bool = False,
        include_user: bool = True,
        parser_state: Optional[dict[str, Any]] = None,
    ) -> ParseResult:
        src_path = Path(source_path) if source_path else Path(".")
        resolved_subagent = is_subagent or (bool(source_path) and _is_claude_subagent_path(src_path))
        resolved_ext_id = external_session_id
        resolved_cwd = cwd

        source_key = normalize_source_key(source_path) if source_path else "__memory__"
        if parser_state is not None:
            raw_pending = parser_state.get("pending_messages")
            pending_map: dict[str, _PendingClaudeMessage] = {}
            if isinstance(raw_pending, dict):
                for k, v in raw_pending.items():
                    if isinstance(v, dict):
                        pending_map[str(k)] = _PendingClaudeMessage.from_dict(v)
        else:
            pending_map = self._pending.setdefault(source_key, {})

        messages: list[NormalizedTranscriptMessage] = []

        for rec in records:
            obj = rec.data
            if obj.get("isSidechain"):
                resolved_subagent = True
            if obj.get("sessionId"):
                resolved_ext_id = str(obj["sessionId"])
            if obj.get("cwd"):
                resolved_cwd = str(obj["cwd"])

            rec_type = obj.get("type")
            created_at = str(obj.get("timestamp") or "")
            rec_uuid = str(obj.get("uuid") or "")
            turn_id = str(obj.get("promptId") or obj.get("turnPromptId") or "")

            if rec_type == "user" and include_user:
                if obj.get("isMeta") or obj.get("isSidechain") or obj.get("toolUseResult") is not None:
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                text = _extract_claude_text(msg.get("content"))
                if not text:
                    continue
                src_msg_id = (
                    f"claude:user:uuid:{rec_uuid}"
                    if rec_uuid
                    else f"claude:user:offset:{rec.byte_offset}"
                )
                project = derive_project(resolved_cwd)
                messages.append(
                    NormalizedTranscriptMessage(
                        provider="claude",
                        external_session_id=resolved_ext_id or (src_path.stem if source_path else ""),
                        source_message_id=src_msg_id,
                        turn_id=turn_id,
                        role="user",
                        markdown_text=text,
                        created_at=created_at,
                        is_final=True,
                        completion_status="completed",
                        source_path=source_path,
                        project=project,
                        cwd=resolved_cwd,
                        is_subagent=resolved_subagent,
                        provenance={
                            "record_type": "user",
                            "uuid": rec_uuid,
                            "byte_offset": rec.byte_offset,
                        },
                    )
                )
                continue

            if rec_type != "assistant":
                continue

            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue

            msg_id = str(msg.get("id") or "")
            key = msg_id or rec_uuid or f"offset:{rec.byte_offset}"
            pending = pending_map.get(key)
            if pending is None:
                pending = _PendingClaudeMessage(
                    key=key,
                    msg_id=msg_id,
                    uuid=rec_uuid,
                    turn_id=turn_id,
                    created_at=created_at,
                    first_offset=rec.byte_offset,
                )
                pending_map[key] = pending
            else:
                if turn_id and not pending.turn_id:
                    pending.turn_id = turn_id
                if created_at:
                    pending.created_at = created_at

            text_piece = _extract_claude_text(msg.get("content"))
            if text_piece:
                pending.text_parts.append(text_piece)

            stop_reason = msg.get("stop_reason")
            if isinstance(stop_reason, str) and stop_reason:
                pending.stop_reason = stop_reason

            if pending.stop_reason in TERMINAL_STOP_REASONS:
                pending_map.pop(key, None)
                combined_text = "\n".join(p for p in pending.text_parts if p).strip()
                if not combined_text:
                    continue
                if pending.msg_id:
                    src_msg_id = f"claude:msg:{pending.msg_id}"
                elif pending.uuid:
                    src_msg_id = f"claude:uuid:{pending.uuid}"
                else:
                    src_msg_id = f"claude:offset:{pending.first_offset}"
                project = derive_project(resolved_cwd)
                messages.append(
                    NormalizedTranscriptMessage(
                        provider="claude",
                        external_session_id=resolved_ext_id or (src_path.stem if source_path else ""),
                        source_message_id=src_msg_id,
                        turn_id=pending.turn_id,
                        role="assistant",
                        markdown_text=combined_text,
                        created_at=pending.created_at,
                        is_final=True,
                        completion_status=pending.stop_reason or "end_turn",
                        source_path=source_path,
                        project=project,
                        cwd=resolved_cwd,
                        is_subagent=resolved_subagent,
                        provenance={
                            "record_type": "assistant",
                            "message_id": pending.msg_id,
                            "uuid": pending.uuid,
                            "stop_reason": pending.stop_reason,
                            "byte_offset": pending.first_offset,
                        },
                    )
                )
            elif pending.stop_reason == "tool_use":
                # Intermediate pre-tool commentary must never be emitted as a final answer.
                pending_map.pop(key, None)

        if not resolved_ext_id and source_path:
            resolved_ext_id = src_path.stem

        project = derive_project(resolved_cwd)
        last_source_id = messages[-1].source_message_id if messages else ""
        next_state = {
            "pending_messages": {k: v.to_dict() for k, v in pending_map.items()}
        }
        return ParseResult(
            provider="claude",
            source_path=source_path,
            external_session_id=resolved_ext_id,
            cwd=resolved_cwd,
            project=project,
            is_subagent=resolved_subagent,
            messages=messages,
            last_source_id=last_source_id,
            parser_state=next_state,
        )

    def read_file(
        self,
        path: Path | str,
        *,
        byte_offset: int = 0,
        external_session_id: str = "",
        cwd: str = "",
        is_subagent: bool = False,
        include_user: bool = True,
        parser_state: Optional[dict[str, Any]] = None,
    ) -> ParseResult:
        """Read and parse complete lines from ``path`` starting at ``byte_offset``."""
        chunk = read_incremental_jsonl(path, byte_offset=byte_offset)
        if chunk.was_truncated:
            self.clear_pending(path)
        effective_state = {} if chunk.was_replaced else parser_state
        result = self.parse_records(
            chunk.records,
            source_path=str(path),
            external_session_id=external_session_id,
            cwd=cwd,
            is_subagent=is_subagent,
            include_user=include_user,
            parser_state=effective_state,
        )
        result.byte_offset = chunk.end_offset
        result.file_size = chunk.file_size
        result.mtime_ns = chunk.mtime_ns
        result.warnings.extend(chunk.warnings)
        if chunk.io_error:
            result.warnings.append(f"io_error:{chunk.io_error}")
        return result
