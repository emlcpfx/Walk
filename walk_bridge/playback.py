"""Persistent SQLite-backed playback queue and segmented TTS synthesis service."""

from __future__ import annotations

import inspect
import logging
import threading
from pathlib import Path
from typing import Any, Optional

from .database import WalkDatabase
from .speech_formatter import (
    PlaybackMode,
    format_message_for_speech,
    normalize_playback_mode,
)

logger = logging.getLogger(__name__)

VALID_CLIENT_MODES = frozenset({"full", "brief", "announcement", "silent"})


class StaleContentVersionError(ValueError):
    """Raised when a client or segment request references an outdated content_version."""


class PlaybackService:
    """Manages persistent playback queue state, client acks, and segmented TTS synthesis."""

    def __init__(
        self,
        db: WalkDatabase,
        tts: Any,
        audio_dir: Optional[Path] = None,
    ) -> None:
        self.db = db
        self.tts = tts
        if audio_dir is not None:
            self.audio_dir = audio_dir
        elif getattr(tts, "config", None) is not None and getattr(tts.config, "audio_cache_dir", None) is not None:
            self.audio_dir = Path(tts.config.audio_cache_dir)
        elif getattr(tts, "audio_dir", None) is not None:
            self.audio_dir = Path(tts.audio_dir)
        else:
            self.audio_dir = None
        self._synth_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Preferences & Mode
    # ------------------------------------------------------------------

    def get_default_mode(self) -> PlaybackMode:
        raw = self.db.get_preference("playback_mode", "full")
        return normalize_playback_mode(str(raw) if raw is not None else "full")

    def set_default_mode(self, mode: str) -> PlaybackMode:
        norm = normalize_playback_mode(mode)
        self.db.set_preference("playback_mode", norm)
        return norm

    def _resolve_mode(self, message_id: str, mode: Optional[str] = None, *, read_code: bool = False) -> str:
        if read_code:
            return "read_code"
        if mode is not None:
            return normalize_playback_mode(mode)
        pq = self.db.get_playback_item(message_id)
        if pq is not None and pq.get("mode"):
            raw = str(pq["mode"])
            if raw == "read_code":
                return "read_code"
            return normalize_playback_mode(raw)
        return self.get_default_mode()

    # ------------------------------------------------------------------
    # Queue & State Machine
    # ------------------------------------------------------------------

    def enqueue_auto(
        self,
        message_id: str,
        *,
        mode: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Automatically queue a new eligible assistant message unless silent or already listened."""
        msg = self.db.get_message(message_id)
        if msg is None or msg["role"] != "assistant":
            return None
        if msg.get("listened_at") is not None:
            return None

        effective_mode = normalize_playback_mode(mode or self.get_default_mode())
        if effective_mode == "silent":
            return None

        item = self.db.enqueue_playback(
            message_id,
            mode=effective_mode,
            manual=False,
            content_version=int(msg.get("content_version") or 1),
        )
        self.ensure_segments(message_id, mode=effective_mode)
        return self.db.get_playback_item(message_id) or item

    def play_message(
        self,
        message_id: str,
        *,
        manual: bool = True,
        mode: Optional[str] = None,
        read_code: bool = False,
    ) -> dict[str, Any]:
        """Queue or replay ``message_id`` (including completed/skipped or historical messages)."""
        msg = self.db.get_message(message_id)
        if msg is None:
            raise ValueError(f"Unknown message_id: {message_id}")

        effective_mode = "read_code" if read_code else normalize_playback_mode(mode or self.get_default_mode())

        if manual:
            # Pause any currently playing item so two answers never overlap.
            for active in self.db.list_playback_queue(states=("playing",)):
                if active["message_id"] != message_id:
                    self.db.apply_playback_ack(
                        active["message_id"],
                        "paused",
                        segment_index=active["segment_index"],
                        offset_sec=active["offset_sec"],
                    )

        self.db.enqueue_playback(
            message_id,
            mode=effective_mode,
            manual=manual,
            content_version=int(msg.get("content_version") or 1),
        )
        self.ensure_segments(message_id, mode=effective_mode, read_code=read_code)
        item = self.db.get_playback_item(message_id)
        assert item is not None
        return item

    def list_queue(self, *, states: Optional[tuple[str, ...]] = None) -> list[dict[str, Any]]:
        return self.db.list_playback_queue(states=states)

    def next_item(self) -> Optional[dict[str, Any]]:
        playing = self.db.list_playback_queue(states=("playing",))
        if playing:
            return playing[0]
        queued = self.db.list_playback_queue(states=("queued",))
        if queued:
            return queued[0]
        return None

    def _require_message(
        self,
        message_id: str,
        *,
        expected_content_version: Optional[int] = None,
    ) -> dict[str, Any]:
        msg = self.db.get_message(message_id)
        if msg is None:
            raise KeyError(f"Unknown message_id: {message_id}")
        current_version = int(msg.get("content_version") or 1)
        if expected_content_version is not None and int(expected_content_version) != current_version:
            raise StaleContentVersionError(
                f"Stale content_version {expected_content_version} for message {message_id} (current={current_version})"
            )
        return msg

    @staticmethod
    def _validate_mode(mode: Optional[str], *, read_code: bool = False) -> None:
        if mode is not None and not read_code and mode not in VALID_CLIENT_MODES:
            raise ValueError(f"Invalid playback mode: {mode!r}")

    def _serialize_queue_item(self, item: dict[str, Any]) -> dict[str, Any]:
        msg = self.db.get_message(str(item["message_id"]))
        sess = self.db.get_session(str(msg["session_id"])) if msg else None
        return {
            "message_id": str(item["message_id"]),
            "session_id": str(msg["session_id"]) if msg else "",
            "provider": str(sess.get("provider") or "") if sess else "",
            "project": str(sess.get("project") or "") if sess else "",
            "content_version": int(
                (msg.get("content_version") if msg else None)
                or item.get("content_version")
                or 1
            ),
            "mode": str(item.get("mode") or self.get_default_mode()),
            "state": str(item.get("state") or "queued"),
            "segment_index": int(item.get("segment_index") or 0),
            "offset_sec": float(item.get("offset_sec") or 0.0),
            "total_segments": int(item.get("total_segments") or 0),
            "play_count": int(item.get("play_count") or 0),
            "interrupted_from_state": str(item.get("interrupted_from_state") or ""),
            "error_text": str(item.get("error_text") or ""),
            "is_manual": bool(item.get("is_manual")),
            "updated_at": str(item.get("updated_at") or ""),
        }

    def get_client_queue_state(self) -> dict[str, Any]:
        """Return JSON-serializable current item and ordered pending queue items for HTTP clients."""
        active_items = self.db.list_playback_queue(states=("playing", "paused", "queued"))
        serialized = [self._serialize_queue_item(item) for item in active_items]
        playing = [i for i in serialized if i["state"] == "playing"]
        paused = [i for i in serialized if i["state"] == "paused"]
        queued = [i for i in serialized if i["state"] == "queued"]
        current: Optional[dict[str, Any]] = None
        if playing:
            current = playing[0]
        elif paused:
            current = paused[0]
        elif queued:
            current = queued[0]
        return {
            "current": current,
            "queue": serialized,
            "mode": self.get_default_mode(),
        }

    def get_state(self) -> dict[str, Any]:
        all_items = self.db.list_playback_queue()
        playing = [i for i in all_items if i["state"] == "playing"]
        paused = [i for i in all_items if i["state"] == "paused"]
        queued = [i for i in all_items if i["state"] == "queued"]
        active_queue = [i for i in all_items if i["state"] in ("playing", "paused", "queued")]

        current: Optional[dict[str, Any]] = None
        if playing:
            current = playing[0]
        elif paused:
            current = paused[0]
        elif queued:
            current = queued[0]

        return {
            "status": current["state"] if current is not None else "idle",
            "current": current,
            "queue": active_queue,
            "queued_count": len(active_queue),
            "mode": self.get_default_mode(),
        }

    def _resolve_target_message_id(
        self,
        message_id: Optional[str],
        *,
        preferred_states: tuple[str, ...] = ("playing", "paused", "queued"),
    ) -> Optional[str]:
        if message_id:
            return message_id
        for st in preferred_states:
            items = self.db.list_playback_queue(states=(st,))
            if items:
                return str(items[0]["message_id"])
        return None

    def pause(
        self,
        message_id: Optional[str] = None,
        *,
        segment_index: Optional[int] = None,
        offset_sec: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        target = self._resolve_target_message_id(message_id, preferred_states=("playing", "queued"))
        if not target:
            return None
        return self.db.apply_playback_ack(
            target,
            "paused",
            segment_index=segment_index,
            offset_sec=offset_sec,
        )

    def resume(self, message_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        target = self._resolve_target_message_id(message_id, preferred_states=("paused", "queued", "playing"))
        if not target:
            return None
        item = self.db.get_playback_item(target)
        if item is None:
            return None
        return self.db.apply_playback_ack(
            target,
            "started",
            segment_index=int(item["segment_index"]),
            offset_sec=float(item["offset_sec"]),
        )

    def play_from_beginning(self, message_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        target = self._resolve_target_message_id(
            message_id,
            preferred_states=("playing", "paused", "queued", "completed", "skipped"),
        )
        if not target:
            return None
        return self.db.update_playback_progress(
            target,
            offset_sec=0.0,
            segment_index=0,
            state="queued",
        )

    def repeat(self, message_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        target = self._resolve_target_message_id(
            message_id,
            preferred_states=("playing", "paused", "queued"),
        )
        if not target:
            history = self.db.list_playback_queue(states=("completed", "skipped"))
            if history:
                history.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
                target = str(history[0]["message_id"])
        if not target:
            return None
        return self.play_message(target, manual=True)

    def skip(self, message_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        target = self._resolve_target_message_id(
            message_id,
            preferred_states=("playing", "paused", "queued"),
        )
        if not target:
            return None
        # Skip marks the queue item 'skipped' without setting messages.listened_at.
        self.db.update_playback_progress(
            target,
            offset_sec=0.0,
            state="skipped",
        )
        return self.next_item()

    def interrupt_for_reply(self) -> Optional[dict[str, Any]]:
        playing = self.db.list_playback_queue(states=("playing",))
        if not playing:
            return None
        item = playing[0]
        return self.db.apply_playback_ack(
            item["message_id"],
            "interrupted",
            segment_index=int(item["segment_index"]),
            offset_sec=float(item["offset_sec"]),
        )

    def resume_after_interrupt(self) -> Optional[dict[str, Any]]:
        all_items = self.db.list_playback_queue(states=("paused",))
        interrupted = [i for i in all_items if i.get("interrupted_from_state")]
        if not interrupted:
            return None
        item = interrupted[0]
        return self.db.apply_playback_ack(
            item["message_id"],
            "started",
            segment_index=int(item["segment_index"]),
            offset_sec=float(item["offset_sec"]),
        )

    # ------------------------------------------------------------------
    # Explicit Client Acknowledgement Contract
    # ------------------------------------------------------------------

    def ack_started(
        self,
        message_id: str,
        segment_index: int = 0,
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        if segment_index < 0:
            raise IndexError("segment_index must be >= 0")
        return self.db.apply_playback_ack(message_id, "started", segment_index=segment_index)

    def ack_progress(
        self,
        message_id: str,
        segment_index: int,
        offset_sec: float,
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        if segment_index < 0:
            raise IndexError("segment_index must be >= 0")
        return self.db.apply_playback_ack(
            message_id,
            "progress",
            segment_index=segment_index,
            offset_sec=offset_sec,
        )

    def ack_paused(
        self,
        message_id: str,
        segment_index: int,
        offset_sec: float,
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        if segment_index < 0:
            raise IndexError("segment_index must be >= 0")
        return self.db.apply_playback_ack(
            message_id,
            "paused",
            segment_index=segment_index,
            offset_sec=offset_sec,
        )

    def ack_segment_completed(
        self,
        message_id: str,
        segment_index: int,
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        if segment_index < 0:
            raise IndexError("segment_index must be >= 0")
        return self.db.apply_playback_ack(
            message_id,
            "segment_completed",
            segment_index=segment_index,
        )

    def ack_answer_completed(
        self,
        message_id: str,
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        return self.db.apply_playback_ack(message_id, "answer_completed")

    def ack_interrupted(
        self,
        message_id: str,
        segment_index: int = 0,
        offset_sec: float = 0.0,
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        if segment_index < 0:
            raise IndexError("segment_index must be >= 0")
        return self.db.apply_playback_ack(
            message_id,
            "interrupted",
            segment_index=segment_index,
            offset_sec=offset_sec,
        )

    def ack_failed(
        self,
        message_id: str,
        error_text: str = "",
        expected_content_version: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        self._require_message(message_id, expected_content_version=expected_content_version)
        return self.db.apply_playback_ack(message_id, "failed", error_text=error_text)

    # ------------------------------------------------------------------
    # Segmented Formatting & On-Demand TTS Synthesis
    # ------------------------------------------------------------------

    def _update_queue_total_segments(self, message_id: str, total_segments: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE playback_queue SET total_segments = ? WHERE message_id = ?",
                (int(total_segments), message_id),
            )

    def ensure_segments(
        self,
        message_id: str,
        *,
        mode: Optional[str] = None,
        read_code: bool = False,
    ) -> list[dict[str, Any]]:
        """Persist deterministic speech segments for ``(message_id, content_version, mode)``."""
        msg = self.db.get_message(message_id)
        if msg is None:
            raise ValueError(f"Unknown message_id: {message_id}")

        content_version = int(msg.get("content_version") or 1)
        effective_mode = self._resolve_mode(message_id, mode, read_code=read_code)

        existing = self.db.list_playback_segments(
            message_id,
            content_version=content_version,
            mode=effective_mode,
        )
        if existing:
            self._update_queue_total_segments(message_id, len(existing))
            return existing

        sess = self.db.get_session(msg["session_id"])
        provider = str(sess.get("provider") or "") if sess else ""
        project = str(sess.get("project") or "") if sess else ""

        formatted = format_message_for_speech(
            msg["markdown_text"],
            provider=provider,
            project=project,
            mode="full" if effective_mode == "read_code" else effective_mode,
            read_code=(effective_mode == "read_code"),
        )
        rows: list[dict[str, Any]] = []
        for seg in formatted.segments:
            row = self.db.upsert_playback_segment(
                message_id=message_id,
                content_version=content_version,
                mode=effective_mode,
                segment_index=seg.segment_index,
                segment_text=seg.segment_text,
                is_code=seg.is_code,
                status="pending",
            )
            rows.append(row)

        self._update_queue_total_segments(message_id, len(rows))
        return rows

    def _synthesize_text(self, text: str) -> Path:
        protected = self.db.list_protected_audio_paths()
        sig = inspect.signature(self.tts.synthesize_mp3)
        if "protected_paths" in sig.parameters:
            return Path(self.tts.synthesize_mp3(text, protected_paths=protected))
        return Path(self.tts.synthesize_mp3(text))

    def prepare_segment(
        self,
        message_id: str,
        segment_index: int,
        *,
        mode: Optional[str] = None,
        read_code: bool = False,
        expected_content_version: Optional[int] = None,
    ) -> dict[str, Any]:
        """Synthesize a single segment if missing or deleted from disk."""
        self._require_message(message_id, expected_content_version=expected_content_version)
        self._validate_mode(mode, read_code=read_code)
        segments = self.ensure_segments(message_id, mode=mode, read_code=read_code)
        if segment_index < 0 or segment_index >= len(segments):
            raise IndexError(f"segment_index {segment_index} out of range (total={len(segments)})")

        seg = segments[segment_index]
        audio_path = str(seg.get("audio_path") or "")
        if seg.get("status") == "ready" and audio_path and Path(audio_path).exists():
            return seg

        with self._synth_lock:
            # Re-check inside lock in case another thread just synthesized it
            latest = self.db.list_playback_segments(
                message_id,
                content_version=int(seg["content_version"]),
                mode=str(seg["mode"]),
            )
            if segment_index < len(latest):
                cur = latest[segment_index]
                cur_path = str(cur.get("audio_path") or "")
                if cur.get("status") == "ready" and cur_path and Path(cur_path).exists():
                    return cur
                seg = cur

            try:
                mp3_path = self._synthesize_text(str(seg["segment_text"]))
                latest_msg = self.db.get_message(message_id)
                if latest_msg is None:
                    raise KeyError(f"Unknown message_id: {message_id}")
                if int(latest_msg.get("content_version") or 1) != int(seg["content_version"]):
                    raise StaleContentVersionError(
                        f"Message {message_id} content_version changed during synthesis"
                    )
                return self.db.upsert_playback_segment(
                    message_id=message_id,
                    content_version=int(seg["content_version"]),
                    mode=str(seg["mode"]),
                    segment_index=int(seg["segment_index"]),
                    segment_text=str(seg["segment_text"]),
                    is_code=bool(seg["is_code"]),
                    audio_path=str(mp3_path),
                    status="ready",
                )
            except StaleContentVersionError:
                raise
            except Exception as exc:
                logger.warning(
                    "Segment TTS synthesis failed for message %s segment %s: %s",
                    message_id,
                    segment_index,
                    exc,
                )
                failed = self.db.upsert_playback_segment(
                    message_id=message_id,
                    content_version=int(seg["content_version"]),
                    mode=str(seg["mode"]),
                    segment_index=int(seg["segment_index"]),
                    segment_text=str(seg["segment_text"]),
                    is_code=bool(seg["is_code"]),
                    audio_path="",
                    status="failed",
                )
                try:
                    self.ack_failed(
                        message_id,
                        error_text=str(exc),
                        expected_content_version=int(seg["content_version"]),
                    )
                except StaleContentVersionError:
                    pass
                return failed

    def get_segment_audio_path(
        self,
        message_id: str,
        segment_index: int,
        *,
        mode: Optional[str] = None,
        read_code: bool = False,
        expected_content_version: Optional[int] = None,
    ) -> Path:
        """Return a verified on-disk MP3 path for a validated segment without setting listened_at."""
        seg = self.prepare_segment(
            message_id,
            segment_index,
            mode=mode,
            read_code=read_code,
            expected_content_version=expected_content_version,
        )
        audio_path = str(seg.get("audio_path") or "")
        if seg.get("status") != "ready" or not audio_path:
            raise RuntimeError("Segment audio is unavailable")
        path = Path(audio_path)
        if not path.exists():
            raise RuntimeError("Segment audio is unavailable")
        return path

    def prefetch_next_segments(
        self,
        message_id: str,
        current_index: int,
        count: int = 2,
        *,
        mode: Optional[str] = None,
        read_code: bool = False,
        expected_content_version: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Prefetch up to ``count`` subsequent segments without blocking on the entire answer."""
        prefetched: list[dict[str, Any]] = []
        for idx in range(current_index + 1, current_index + 1 + max(0, count)):
            try:
                res = self.prepare_segment(
                    message_id,
                    idx,
                    mode=mode,
                    read_code=read_code,
                    expected_content_version=expected_content_version,
                )
            except IndexError:
                break
            prefetched.append(res)
            if res.get("status") == "failed":
                break
        return prefetched
