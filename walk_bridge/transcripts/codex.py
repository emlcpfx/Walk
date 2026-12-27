"""Codex transcript reader (`~/.codex/sessions/**/rollout-*.jsonl`)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from .base import NormalizedTranscriptMessage, ParseResult, derive_project
from .incremental import IndexedJsonLine, read_incremental_jsonl

_UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
_INTERNAL_USER_PREFIXES = (
    "# AGENTS.md",
    "<environment_context",
    "<turn_aborted",
    "<codex_internal_context",
)


def _extract_codex_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            ctype = str(item.get("type") or "")
            if ctype in ("", "text", "output_text", "input_text"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    return ""


def _infer_session_id_from_path(source_path: str) -> str:
    stem = Path(source_path).stem
    match = _UUID_RE.search(stem)
    return match.group(1) if match else stem


class CodexTranscriptReader:
    """Incremental parser for Codex ``rollout-*.jsonl`` transcripts with cross-scan turn state."""

    provider = "codex"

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
        state = dict(parser_state or {})
        active_turn_id = str(state.get("active_turn_id") or "")
        raw_item_map = state.get("item_to_turn")
        item_to_turn: dict[str, str] = (
            {str(k): str(v) for k, v in raw_item_map.items()}
            if isinstance(raw_item_map, dict)
            else {}
        )
        raw_pending = state.get("pending_provisional")
        prior_pending_prov: Optional[dict[str, Any]] = (
            dict(raw_pending)
            if isinstance(raw_pending, dict) and raw_pending.get("source_message_id")
            else None
        )

        resolved_ext_id = external_session_id
        resolved_cwd = cwd
        resolved_subagent = is_subagent

        # Pass 1: extract session_meta and link item.id -> turn_id across representations.
        for rec in records:
            obj = rec.data
            rec_type = obj.get("type")
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                payload = obj

            if rec_type == "session_meta":
                if payload.get("id"):
                    resolved_ext_id = str(payload["id"])
                if payload.get("cwd"):
                    resolved_cwd = str(payload["cwd"])
                src = payload.get("source")
                if isinstance(src, dict) and "subagent" in src:
                    resolved_subagent = True
            elif rec_type == "event_msg" and payload.get("type") == "item_completed":
                item = payload.get("item")
                turn_id = str(payload.get("turn_id") or "")
                if isinstance(item, dict) and turn_id and item.get("id"):
                    item_to_turn[str(item["id"])] = turn_id

        if not resolved_ext_id and source_path:
            resolved_ext_id = _infer_session_id_from_path(source_path)

        project = derive_project(resolved_cwd)
        messages: list[NormalizedTranscriptMessage] = []
        seen_idx: dict[tuple[str, str], int] = {}
        reconciliations: list[dict[str, Any]] = []
        reconciled_by_turn: dict[str, int] = {}
        in_scan_provisional_idx: Optional[int] = None

        def _clear_provisional() -> None:
            nonlocal prior_pending_prov, in_scan_provisional_idx
            prior_pending_prov = None
            in_scan_provisional_idx = None

        def _emit(msg: NormalizedTranscriptMessage, priority: int) -> int:
            key = (msg.role, msg.source_message_id)
            existing_idx = seen_idx.get(key)
            if existing_idx is None:
                idx = len(messages)
                seen_idx[key] = idx
                messages.append(msg)
                return idx
            existing = messages[existing_idx]
            existing_prio = int(existing.provenance.get("_priority", 0))
            if priority > existing_prio or (
                priority == existing_prio and len(msg.markdown_text) > len(existing.markdown_text)
            ):
                messages[existing_idx] = msg
            return existing_idx

        def _handle_assistant_candidate(
            *,
            text: str,
            turn_id: str,
            item_id: str,
            rec: IndexedJsonLine,
            created_at: str,
            priority: int,
            completion_status: str,
            record_type: str,
            is_authoritative: bool = False,
        ) -> None:
            nonlocal active_turn_id, prior_pending_prov, in_scan_provisional_idx

            if turn_id:
                canon_id = f"codex:turn:{turn_id}"
                if in_scan_provisional_idx is not None:
                    prov_msg = messages[in_scan_provisional_idx]
                    seen_idx.pop((prov_msg.role, prov_msg.source_message_id), None)
                    prov_prio = int(prov_msg.provenance.get("_priority", 0))
                    if prov_msg.is_authoritative and not is_authoritative:
                        chosen_text = prov_msg.markdown_text
                    else:
                        chosen_text = (
                            text
                            if (
                                priority > prov_prio
                                or is_authoritative
                                or completion_status == "task_complete"
                                or len(text) >= len(prov_msg.markdown_text)
                            )
                            else prov_msg.markdown_text
                        )
                    prov_msg.source_message_id = canon_id
                    prov_msg.turn_id = turn_id
                    prov_msg.markdown_text = chosen_text
                    prov_msg.completion_status = completion_status
                    prov_msg.is_authoritative = prov_msg.is_authoritative or is_authoritative
                    prov_msg.provenance = {
                        "record_type": record_type,
                        "item_id": item_id,
                        "byte_offset": rec.byte_offset,
                        "_priority": max(priority, prov_prio),
                    }
                    seen_idx[("assistant", canon_id)] = in_scan_provisional_idx
                    in_scan_provisional_idx = None
                    prior_pending_prov = None
                elif prior_pending_prov is not None:
                    reconciled_by_turn[turn_id] = len(reconciliations)
                    reconciliations.append(
                        {
                            "message_id": str(prior_pending_prov.get("message_id") or ""),
                            "provisional_source_message_id": str(prior_pending_prov["source_message_id"]),
                            "canonical_source_message_id": canon_id,
                            "markdown_text": text,
                            "turn_id": turn_id,
                            "is_authoritative": is_authoritative,
                            "_priority": priority,
                        }
                    )
                    prior_pending_prov = None
                elif turn_id in reconciled_by_turn:
                    r_idx = reconciled_by_turn[turn_id]
                    prev_rec = reconciliations[r_idx]
                    prev_prio = int(prev_rec.get("_priority", 0))
                    prev_auth = bool(prev_rec.get("is_authoritative", False))
                    if not (prev_auth and not is_authoritative) and (
                        priority > prev_prio
                        or is_authoritative
                        or completion_status == "task_complete"
                        or len(text) > len(str(prev_rec.get("markdown_text") or ""))
                    ):
                        prev_rec["markdown_text"] = text
                        prev_rec["_priority"] = max(priority, prev_prio)
                        prev_rec["is_authoritative"] = prev_auth or is_authoritative
                else:
                    _emit(
                        NormalizedTranscriptMessage(
                            provider="codex",
                            external_session_id=resolved_ext_id,
                            source_message_id=canon_id,
                            turn_id=turn_id,
                            role="assistant",
                            markdown_text=text,
                            created_at=created_at,
                            is_final=True,
                            completion_status=completion_status,
                            source_path=source_path,
                            project=project,
                            cwd=resolved_cwd,
                            is_subagent=resolved_subagent,
                            is_authoritative=is_authoritative,
                            provenance={
                                "record_type": record_type,
                                "item_id": item_id,
                                "byte_offset": rec.byte_offset,
                                "_priority": priority,
                            },
                        ),
                        priority=priority,
                    )

                if completion_status == "task_complete":
                    _clear_provisional()
                    active_turn_id = ""
                else:
                    active_turn_id = turn_id
                return

            # No turn_id known yet -> provisional handling
            if in_scan_provisional_idx is not None:
                prov_msg = messages[in_scan_provisional_idx]
                prov_prio = int(prov_msg.provenance.get("_priority", 0))
                if priority > prov_prio or (
                    priority == prov_prio and len(text) > len(prov_msg.markdown_text)
                ):
                    prov_msg.markdown_text = text
                    prov_msg.completion_status = completion_status
                    prov_msg.provenance["_priority"] = priority
            elif prior_pending_prov is not None and completion_status == "task_complete":
                reconciliations.append(
                    {
                        "message_id": str(prior_pending_prov.get("message_id") or ""),
                        "provisional_source_message_id": str(prior_pending_prov["source_message_id"]),
                        "canonical_source_message_id": str(prior_pending_prov["source_message_id"]),
                        "markdown_text": text,
                        "turn_id": "",
                    }
                )
                prior_pending_prov = None
                active_turn_id = ""
            else:
                prov_id = f"codex:prov:{rec.byte_offset}"
                idx = _emit(
                    NormalizedTranscriptMessage(
                        provider="codex",
                        external_session_id=resolved_ext_id,
                        source_message_id=prov_id,
                        turn_id="",
                        role="assistant",
                        markdown_text=text,
                        created_at=created_at,
                        is_final=True,
                        completion_status=completion_status,
                        source_path=source_path,
                        project=project,
                        cwd=resolved_cwd,
                        is_subagent=resolved_subagent,
                        provenance={
                            "record_type": record_type,
                            "item_id": item_id,
                            "byte_offset": rec.byte_offset,
                            "_priority": priority,
                        },
                    ),
                    priority=priority,
                )
                in_scan_provisional_idx = idx
                prior_pending_prov = None

        def _emit_user_candidate(
            *,
            text: str,
            turn_id: str,
            item_id: str,
            rec: IndexedJsonLine,
            created_at: str,
            priority: int,
            record_type: str,
        ) -> None:
            nonlocal active_turn_id
            if not text or text.startswith(_INTERNAL_USER_PREFIXES):
                return
            if turn_id:
                src_msg_id = f"codex:user:turn:{turn_id}"
            elif item_id:
                src_msg_id = f"codex:user:item:{item_id}"
            else:
                src_msg_id = f"codex:user:offset:{rec.byte_offset}"

            msg = NormalizedTranscriptMessage(
                provider="codex",
                external_session_id=resolved_ext_id,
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
                    "record_type": record_type,
                    "byte_offset": rec.byte_offset,
                    "turn_id": turn_id,
                    "source_path": source_path,
                    "_priority": priority,
                },
            )

            # Deduplicate equivalent user representations in the same scan even if an
            # earlier representation lacked turn_id (e.g. event_msg:user_message before
            # event_msg:item_completed:UserMessage).
            key = ("user", src_msg_id)
            if key not in seen_idx and messages:
                for idx in range(len(messages) - 1, -1, -1):
                    prev = messages[idx]
                    if prev.role != "user":
                        continue
                    if not prev.turn_id and prev.markdown_text.strip() == text.strip():
                        prev_prio = int(prev.provenance.get("_priority", 0))
                        seen_idx.pop(("user", prev.source_message_id), None)
                        if priority >= prev_prio:
                            messages[idx] = msg
                            seen_idx[key] = idx
                        elif turn_id:
                            prev.source_message_id = src_msg_id
                            prev.turn_id = turn_id
                            prev.provenance["turn_id"] = turn_id
                            seen_idx[key] = idx
                        else:
                            seen_idx[("user", prev.source_message_id)] = idx
                        return

            _emit(msg, priority=priority)

        # Pass 2: extract completed user and final assistant messages with turn tracking.
        for rec in records:
            obj = rec.data
            rec_type = obj.get("type")
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                payload = obj
            created_at = str(obj.get("timestamp") or "")

            if rec_type == "turn_context":
                ctx_turn_id = str(payload.get("turn_id") or "")
                if payload.get("cwd") and not resolved_cwd:
                    resolved_cwd = str(payload["cwd"])
                    project = derive_project(resolved_cwd)
                if ctx_turn_id and ctx_turn_id != active_turn_id:
                    _clear_provisional()
                    active_turn_id = ctx_turn_id
                continue

            if rec_type == "event_msg" and payload.get("type") == "task_started":
                _clear_provisional()
                active_turn_id = str(payload.get("turn_id") or "")
                continue

            if rec_type == "event_msg" and payload.get("type") == "turn_aborted":
                _clear_provisional()
                active_turn_id = ""
                continue

            # User prompt 1 (preferred: event_msg item_completed UserMessage)
            if rec_type == "event_msg" and payload.get("type") == "item_completed":
                item = payload.get("item")
                if isinstance(item, dict) and item.get("type") == "UserMessage":
                    turn_id = str(payload.get("turn_id") or active_turn_id)
                    _clear_provisional()
                    active_turn_id = turn_id
                    if include_user:
                        text = _extract_codex_text(item.get("content"))
                        _emit_user_candidate(
                            text=text,
                            turn_id=turn_id,
                            item_id=str(item.get("id") or ""),
                            rec=rec,
                            created_at=created_at,
                            priority=3,
                            record_type="event_msg:item_completed:UserMessage",
                        )
                    continue

            # User prompt 2: event_msg user_message
            if rec_type == "event_msg" and payload.get("type") == "user_message":
                turn_id = str(payload.get("turn_id") or active_turn_id)
                _clear_provisional()
                if turn_id:
                    active_turn_id = turn_id
                if include_user:
                    raw_msg = payload.get("message")
                    if isinstance(raw_msg, str) and raw_msg.strip():
                        text = raw_msg.strip()
                    else:
                        text = _extract_codex_text(payload.get("content") or payload.get("text"))
                    _emit_user_candidate(
                        text=text,
                        turn_id=turn_id,
                        item_id=str(payload.get("id") or ""),
                        rec=rec,
                        created_at=created_at,
                        priority=2,
                        record_type="event_msg:user_message",
                    )
                continue

            # Assistant 1: event_msg task_complete (highest priority canonical turn completion)
            if rec_type == "event_msg" and payload.get("type") == "task_complete":
                text = payload.get("last_agent_message")
                if isinstance(text, str) and text.strip():
                    turn_id = str(
                        payload.get("turn_id") or payload.get("root_turn_id") or active_turn_id
                    )
                    _handle_assistant_candidate(
                        text=text.strip(),
                        turn_id=turn_id,
                        item_id="",
                        rec=rec,
                        created_at=created_at,
                        priority=3,
                        completion_status="task_complete",
                        record_type="event_msg:task_complete",
                        is_authoritative=True,
                    )
                else:
                    _clear_provisional()
                    active_turn_id = ""
                continue

            # Assistant 2: event_msg item_completed AgentMessage phase == final_answer
            if rec_type == "event_msg" and payload.get("type") == "item_completed":
                item = payload.get("item")
                if (
                    isinstance(item, dict)
                    and item.get("type") == "AgentMessage"
                    and item.get("phase") == "final_answer"
                ):
                    text = _extract_codex_text(item.get("content"))
                    if text:
                        item_id = str(item.get("id") or "")
                        turn_id = str(payload.get("turn_id") or active_turn_id)
                        _handle_assistant_candidate(
                            text=text,
                            turn_id=turn_id,
                            item_id=item_id,
                            rec=rec,
                            created_at=created_at,
                            priority=2,
                            completion_status="final_answer",
                            record_type="event_msg:item_completed:AgentMessage",
                            is_authoritative=False,
                        )
                continue

            # response_item message (assistant final_answer or clean non-injected user)
            if rec_type == "response_item":
                if (
                    payload.get("type") == "message"
                    and payload.get("role") == "user"
                    and include_user
                ):
                    text = _extract_codex_text(payload.get("content"))
                    if text and not text.startswith(_INTERNAL_USER_PREFIXES) and not text.startswith("<user_instructions"):
                        item_id = str(payload.get("id") or "")
                        turn_id = str(
                            payload.get("turn_id")
                            or obj.get("turn_id")
                            or item_to_turn.get(item_id, "")
                            or active_turn_id
                        )
                        _emit_user_candidate(
                            text=text,
                            turn_id=turn_id,
                            item_id=item_id,
                            rec=rec,
                            created_at=created_at,
                            priority=1,
                            record_type="response_item:message:user",
                        )
                elif (
                    payload.get("type") == "message"
                    and payload.get("role") == "assistant"
                    and payload.get("phase") == "final_answer"
                ):
                    text = _extract_codex_text(payload.get("content"))
                    if text:
                        item_id = str(payload.get("id") or "")
                        turn_id = str(
                            payload.get("turn_id")
                            or obj.get("turn_id")
                            or item_to_turn.get(item_id, "")
                            or active_turn_id
                        )
                        _handle_assistant_candidate(
                            text=text,
                            turn_id=turn_id,
                            item_id=item_id,
                            rec=rec,
                            created_at=created_at,
                            priority=1,
                            completion_status="final_answer",
                            record_type="response_item:message",
                            is_authoritative=False,
                        )
                continue

            # Assistant 4: legacy event_msg agent_message (excluding commentary)
            if rec_type == "event_msg" and payload.get("type") == "agent_message":
                if payload.get("phase") == "commentary":
                    continue
                text = payload.get("message")
                if isinstance(text, str) and text.strip():
                    turn_id = str(payload.get("turn_id") or active_turn_id)
                    _handle_assistant_candidate(
                        text=text.strip(),
                        turn_id=turn_id,
                        item_id="",
                        rec=rec,
                        created_at=created_at,
                        priority=1,
                        completion_status="agent_message",
                        record_type="event_msg:agent_message",
                        is_authoritative=False,
                    )

        next_pending_prov: Optional[dict[str, Any]] = None
        if in_scan_provisional_idx is not None:
            prov_msg = messages[in_scan_provisional_idx]
            next_pending_prov = {
                "message_id": "",
                "source_message_id": prov_msg.source_message_id,
                "turn_id": "",
                "markdown_text": prov_msg.markdown_text,
                "byte_offset": prov_msg.provenance.get("byte_offset", 0),
            }
        elif prior_pending_prov is not None:
            next_pending_prov = prior_pending_prov

        for msg in messages:
            msg.provenance.pop("_priority", None)
        for r_item in reconciliations:
            r_item.pop("_priority", None)

        last_source_id = messages[-1].source_message_id if messages else ""
        next_state = {
            "active_turn_id": active_turn_id,
            "item_to_turn": dict(list(item_to_turn.items())[-100:]),
            "pending_provisional": next_pending_prov,
        }
        return ParseResult(
            provider="codex",
            source_path=source_path,
            external_session_id=resolved_ext_id,
            cwd=resolved_cwd,
            project=project,
            is_subagent=resolved_subagent,
            messages=messages,
            last_source_id=last_source_id,
            parser_state=next_state,
            reconciliations=reconciliations,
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
