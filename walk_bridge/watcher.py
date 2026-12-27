"""Background watcher that incrementally ingests local Claude, Codex, and Antigravity transcripts."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from .adapters.base import clean_for_speech
from .config import BridgeConfig
from .models import BackendName, SessionRecord, backend_to_provider, utc_now_iso
from .playback import PlaybackService
from .session_store import SessionStore
from .speech_formatter import format_message_for_speech
from .transcripts import (
    AntigravityTranscriptReader,
    ClaudeTranscriptReader,
    CodexTranscriptReader,
    ParseResult,
    commit_incremental_ingestion,
    read_incremental_jsonl,
)
from .transcripts.incremental import source_lock
from .tts import LocalKokoroTTS

logger = logging.getLogger(__name__)


def _extract_latest_reply(backend: BackendName, path: Path) -> str:
    """Legacy helper retained for compatibility; returns the latest final assistant reply."""
    if not path.exists():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-40:]
    except OSError:
        return ""

    for raw in reversed(lines):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if backend == "antigravity":
            if str(obj.get("source", "")).upper() == "MODEL" and str(obj.get("type", "")).upper() == "PLANNER_RESPONSE":
                if obj.get("tool_calls"):
                    continue
                content = obj.get("content") or ""
                if isinstance(content, str) and content.strip():
                    return content.strip()

        elif backend == "claude":
            if obj.get("type") == "assistant":
                msg = obj.get("message") or {}
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
                if isinstance(content, list):
                    texts = [
                        c.get("text", "").strip()
                        for c in content
                        if isinstance(c, dict) and c.get("type") == "text" and c.get("text")
                    ]
                    if texts:
                        return " ".join(texts)

        elif backend == "codex":
            payload = obj.get("payload", obj)
            if isinstance(payload, dict):
                if payload.get("phase") == "commentary":
                    continue
                if obj.get("type") == "event_msg" and payload.get("type") == "agent_message" and payload.get("message"):
                    return str(payload["message"]).strip()
                if payload.get("role") == "assistant":
                    content = payload.get("content")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
                    if isinstance(content, list):
                        texts = [
                            c.get("text", "").strip()
                            for c in content
                            if isinstance(c, dict) and c.get("text")
                        ]
                        if texts:
                            return " ".join(texts)
    return ""


class SessionWatcher:
    """Watches local agent transcripts incrementally and persists full answers to SQLite."""

    def __init__(
        self,
        config: BridgeConfig,
        store: SessionStore,
        tts: LocalKokoroTTS,
        playback: Optional[PlaybackService] = None,
        delivery_service: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.tts = tts
        self.playback = playback or PlaybackService(
            store.db,
            tts,
            audio_dir=config.audio_cache_dir,
        )
        self.delivery_service = delivery_service
        self._task: Optional[asyncio.Task] = None
        self._tts_executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="walk-tts-prefetch",
        )
        self._suppress_until: dict[tuple[str, str], float] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=30)
        self._next_event_id: int = 1
        self._codex_reader = CodexTranscriptReader()
        self._claude_reader = ClaudeTranscriptReader()
        self._agy_reader = AntigravityTranscriptReader()

    def suppress(self, backend: str, external_session_id: str, seconds: float = 15.0) -> None:
        """Avoid double-announcing a reply we just generated directly in a voice turn."""
        if external_session_id:
            self._suppress_until[(backend, external_session_id)] = time.time() + seconds

    def get_events_since(self, since_id: int) -> list[dict[str, Any]]:
        return [e for e in self._events if e["event_id"] > since_id]

    def latest_event_id(self) -> int:
        return self._next_event_id - 1

    def start(self) -> None:
        if self._tts_executor is None:
            self._tts_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="walk-tts-prefetch",
            )
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._tts_executor is not None:
            self._tts_executor.shutdown(wait=False, cancel_futures=True)
            self._tts_executor = None

    def _submit_tts_prefetch(self, message_id: str, segment_index: int = 0) -> None:
        if self._tts_executor is None:
            self._tts_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="walk-tts-prefetch",
            )
        try:
            self._tts_executor.submit(self.playback.prepare_segment, message_id, segment_index)
        except RuntimeError:
            logger.debug("TTS prefetch executor unavailable during shutdown")

    async def _loop(self) -> None:
        while True:
            try:
                await self._scan_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("SessionWatcher scan failed")
            await asyncio.sleep(2.5)

    def _parse_chunk(
        self,
        *,
        provider: str,
        records: list[Any],
        source_path: str,
        external_session_id: str,
        cwd: str,
        is_subagent: bool = False,
        parser_state: Optional[dict[str, Any]] = None,
    ) -> ParseResult:
        if provider == "codex":
            return self._codex_reader.parse_records(
                records,
                source_path=source_path,
                external_session_id=external_session_id,
                cwd=cwd,
                is_subagent=is_subagent,
                include_user=True,
                parser_state=parser_state,
            )
        if provider == "claude":
            return self._claude_reader.parse_records(
                records,
                source_path=source_path,
                external_session_id=external_session_id,
                cwd=cwd,
                is_subagent=is_subagent,
                include_user=True,
                parser_state=parser_state,
            )
        return self._agy_reader.parse_records(
            records,
            source_path=source_path,
            provider=provider,  # type: ignore[arg-type]
            external_session_id=external_session_id,
            cwd=cwd,
            is_subagent=True if is_subagent else None,
            include_user=True,
            parser_state=parser_state,
        )

    def _process_source(self, item: dict[str, Any]) -> Optional[tuple[SessionRecord, list[dict[str, Any]]]]:
        backend: BackendName = item["backend"]
        ext_id: str = str(item["external_session_id"] or "").strip()
        allowed = {str(s).strip() for s in self.config.allowed_session_ids if str(s).strip()}
        if allowed and ext_id not in allowed:
            return None
        meta = dict(item.get("meta") or {})
        file_path_str = str(meta.get("jsonl_path") or meta.get("transcript_path") or "")
        if not file_path_str:
            return None

        provider = str(
            item.get("provider")
            or backend_to_provider(backend, meta=meta, title=item.get("title", ""))
        )

        with source_lock(file_path_str):
            cursor = self.store.db.get_source_cursor(file_path_str)
            is_first_discovery = cursor is None
            prev_offset = int(cursor["byte_offset"]) if cursor is not None else 0
            prev_file_size = int(cursor["file_size"]) if cursor is not None else 0
            prev_generation = int(cursor.get("generation") or 1) if cursor is not None else 1
            prev_file_id = str(cursor.get("file_id") or "") if cursor is not None else ""
            prev_prefix_sha256 = str(cursor.get("prefix_sha256") or "") if cursor is not None else ""
            prev_tail_sha256 = str(cursor.get("tail_sha256") or "") if cursor is not None else ""
            prev_parser_state = dict(cursor.get("parser_state") or {}) if cursor is not None else {}

            chunk = read_incremental_jsonl(
                file_path_str,
                byte_offset=prev_offset,
                prev_file_size=prev_file_size,
                prev_generation=prev_generation,
                prev_file_id=prev_file_id,
                prev_prefix_sha256=prev_prefix_sha256,
                prev_tail_sha256=prev_tail_sha256,
            )
            if chunk.io_error:
                return None

            if chunk.was_replaced:
                prev_parser_state = {}
                if provider == "claude":
                    self._claude_reader.clear_pending(file_path_str)

            if not chunk.records and cursor is not None and not chunk.was_replaced:
                return None

            known_subagent = (
                cursor is not None
                and cursor.get("session_id") is None
                and not chunk.was_replaced
            )
            parse_res = self._parse_chunk(
                provider=provider,
                records=chunk.records,
                source_path=file_path_str,
                external_session_id="" if chunk.was_replaced else ext_id,
                cwd=str(item.get("cwd") or ""),
                is_subagent=known_subagent,
                parser_state=prev_parser_state,
            )

            if parse_res.is_subagent:
                # Track cursor so we do not re-read subagent logs, without attaching a session.
                commit_incremental_ingestion(
                    self.store.db,
                    source_path=file_path_str,
                    session_id=None,
                    provider=provider,
                    messages=[],
                    expected_prev_offset=prev_offset,
                    byte_offset=chunk.end_offset,
                    file_size=chunk.file_size,
                    mtime_ns=chunk.mtime_ns,
                    last_source_id=parse_res.last_source_id,
                    was_truncated=chunk.was_replaced,
                    generation=chunk.generation,
                    expected_generation=prev_generation,
                    file_id=chunk.file_id,
                    prefix_sha256=chunk.prefix_sha256,
                    tail_sha256=chunk.tail_sha256,
                    parser_state={},
                )
                return None

            resolved_ext_id = parse_res.external_session_id or ext_id
            resolved_cwd = parse_res.cwd or str(item.get("cwd") or "")
            rec = self.store.attach_discovered(
                backend=backend,
                external_id=resolved_ext_id,
                title=item["title"],
                cwd=resolved_cwd,
                meta=meta,
                make_active=False,
            )

            now_iso = utc_now_iso()
            playback_mode = self.playback.get_default_mode()
            should_auto_enqueue = (not is_first_discovery) and (playback_mode != "silent")
            db_messages: list[dict[str, Any]] = []
            for msg in parse_res.messages:
                if is_first_discovery:
                    speech_text = (
                        format_message_for_speech(
                            msg.markdown_text,
                            mode="full",
                            include_announcement=False,
                        ).full_speech_text
                        if msg.role == "assistant"
                        else ""
                    )
                    db_messages.append(
                        msg.to_db_message(
                            speech_text=speech_text,
                            read_at=now_iso,
                            listened_at=now_iso,
                            playback_eligible=False,
                            auto_enqueue_playback=False,
                            source_generation=chunk.generation,
                        )
                    )
                elif msg.role == "assistant":
                    speech_text = format_message_for_speech(
                        msg.markdown_text,
                        mode="full",
                        include_announcement=False,
                    ).full_speech_text
                    db_messages.append(
                        msg.to_db_message(
                            speech_text=speech_text,
                            read_at=None,
                            listened_at=None,
                            playback_eligible=True,
                            auto_enqueue_playback=should_auto_enqueue,
                            source_generation=chunk.generation,
                        )
                    )
                else:
                    db_messages.append(
                        msg.to_db_message(
                            speech_text="",
                            read_at=now_iso,
                            listened_at=now_iso,
                            playback_eligible=False,
                            auto_enqueue_playback=False,
                            source_generation=chunk.generation,
                        )
                    )

            db_reconciliations: list[dict[str, Any]] = []
            for rec_item in parse_res.reconciliations:
                md_text = str(rec_item.get("markdown_text") or "")
                db_reconciliations.append(
                    {
                        "message_id": str(rec_item.get("message_id") or ""),
                        "provisional_source_message_id": str(
                            rec_item.get("provisional_source_message_id") or ""
                        ),
                        "canonical_source_message_id": str(
                            rec_item.get("canonical_source_message_id") or ""
                        ),
                        "markdown_text": md_text,
                        "speech_text": (
                            format_message_for_speech(
                                md_text,
                                mode="full",
                                include_announcement=False,
                            ).full_speech_text
                            if md_text
                            else None
                        ),
                    }
                )

            user_meta_by_source_id = {
                msg.source_message_id: msg
                for msg in parse_res.messages
                if msg.role == "user" and msg.source_message_id
            }

            inserted, reconciled, stale_skipped = (
                self.store.db.ingest_messages_and_advance_cursor_with_reconciliation(
                    source_path=file_path_str,
                    session_id=rec.id,
                    provider=provider,
                    messages=db_messages,
                    byte_offset=chunk.end_offset,
                    file_size=chunk.file_size,
                    mtime_ns=chunk.mtime_ns,
                    last_source_id=parse_res.last_source_id,
                    generation=chunk.generation,
                    file_id=chunk.file_id,
                    prefix_sha256=chunk.prefix_sha256,
                    tail_sha256=chunk.tail_sha256,
                    parser_state=parse_res.parser_state,
                    reconciliations=db_reconciliations,
                    expected_generation=prev_generation,
                    expected_byte_offset=prev_offset,
                    was_replaced=chunk.was_replaced,
                    auto_enqueue_playback=should_auto_enqueue,
                )
            )
            if stale_skipped:
                logger.warning(
                    "Skipping stale incremental commit for %s (expected_offset=%d, new_offset=%d, expected_gen=%s)",
                    Path(file_path_str).name,
                    prev_offset,
                    chunk.end_offset,
                    prev_generation,
                )
                return None

            if self.delivery_service is not None:
                user_provenance_list: list[dict[str, Any]] = []
                for row in inserted:
                    if row.get("role") != "user":
                        continue
                    src_id = str(row.get("source_message_id") or "")
                    orig = user_meta_by_source_id.get(src_id)
                    prov = orig.provenance if orig is not None else {}
                    user_provenance_list.append(
                        {
                            "role": "user",
                            "provider": provider,
                            "external_session_id": resolved_ext_id,
                            "session_id": rec.id,
                            "source_message_id": src_id,
                            "source_path": file_path_str,
                            "source_generation": chunk.generation,
                            "byte_offset": prov.get("byte_offset"),
                            "turn_id": (orig.turn_id if orig is not None else "") or prov.get("turn_id", ""),
                            "created_at": str(row.get("created_at") or (orig.created_at if orig is not None else "")),
                            "prompt_text": str(row.get("markdown_text") or ""),
                            "content": str(row.get("markdown_text") or ""),
                        }
                    )
                if user_provenance_list:
                    try:
                        self.delivery_service.reconcile_transcript_user_messages(
                            rec.id,
                            user_provenance_list,
                        )
                    except Exception:
                        logger.exception("Delivery reconciliation failed for session %s", rec.id)

            for rec_row in reconciled:
                self.store.db.delete_stale_playback_segments(
                    rec_row["id"],
                    int(rec_row.get("content_version") or 1),
                )
                if should_auto_enqueue and rec_row.get("role") == "assistant":
                    self.playback.ensure_segments(rec_row["id"])

            if is_first_discovery:
                return None

            new_assistant_rows = [
                row for row in inserted if row["role"] == "assistant"
            ]
            if should_auto_enqueue:
                for row in new_assistant_rows:
                    self.playback.ensure_segments(row["id"])

            if not new_assistant_rows:
                return None
            return rec, new_assistant_rows

    async def _scan_once(self) -> None:
        discovered = await asyncio.to_thread(self.store.discover_external_sessions, 20)
        allowed = {str(s).strip() for s in self.config.allowed_session_ids if str(s).strip()}
        if allowed:
            discovered = [
                item
                for item in discovered
                if str(item.get("external_session_id") or "").strip() in allowed
            ]
        now = time.time()
        ingested_batches: list[tuple[SessionRecord, dict[str, Any], list[dict[str, Any]]]] = []
        for item in discovered:
            result = await asyncio.to_thread(self._process_source, item)
            if result is None:
                continue
            rec, new_assistant_rows = result
            ingested_batches.append((rec, item, new_assistant_rows))

        for rec, item, new_assistant_rows in ingested_batches:
            ext_id = rec.external_session_id or item["external_session_id"]
            if (
                now < self._suppress_until.get((rec.backend, ext_id), 0.0)
                or now < self._suppress_until.get((rec.provider, ext_id), 0.0)
            ):
                continue

            folder = Path(rec.cwd).name or rec.cwd
            should_synth = self.playback.get_default_mode() != "silent"
            for row in new_assistant_rows:
                reply = row["markdown_text"]
                spoken = clean_for_speech(
                    f"{rec.backend.title()} in {folder} answered: {reply}",
                    max_chars=520,
                )
                audio_url = ""
                if should_synth:
                    self._submit_tts_prefetch(row["id"], 0)

                ev = {
                    "event_id": self._next_event_id,
                    "type": "session_answered",
                    "session_id": rec.id,
                    "backend": rec.backend,
                    "provider": rec.provider,
                    "message_id": row["id"],
                    "session_title": rec.title,
                    "cwd": rec.cwd,
                    "reply_text": reply,
                    "spoken_text": spoken,
                    "audio_url": audio_url,
                    "timestamp": now,
                }
                self._next_event_id += 1
                self._events.append(ev)
