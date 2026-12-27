"""Incremental byte-offset JSONL reader and atomic SQLite cursor committer."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from ..database import WalkDatabase, utc_now_iso

logger = logging.getLogger(__name__)

_LOCKS_GUARD = threading.Lock()
_SOURCE_LOCKS: dict[str, threading.Lock] = {}


def normalize_source_key(source_path: str | Path) -> str:
    """Return a canonical lock/cursor key for a transcript path."""
    return os.path.normcase(os.path.abspath(str(source_path)))


def get_source_lock(source_path: str | Path) -> threading.Lock:
    """Return a per-source ``threading.Lock`` to serialize concurrent readers."""
    key = normalize_source_key(source_path)
    with _LOCKS_GUARD:
        lock = _SOURCE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SOURCE_LOCKS[key] = lock
        return lock


@contextmanager
def source_lock(source_path: str | Path) -> Iterator[None]:
    """Acquire the per-source lock for ``source_path``."""
    lock = get_source_lock(source_path)
    with lock:
        yield


@dataclass(frozen=True)
class IndexedJsonLine:
    """A single parsed JSON object with its exact byte span in the source file."""

    byte_offset: int
    end_offset: int
    data: dict[str, Any]


@dataclass
class IncrementalReadResult:
    """Outcome of reading newly appended complete JSONL lines from a byte offset."""

    source_path: str
    start_offset: int
    end_offset: int
    file_size: int
    mtime_ns: int
    records: list[IndexedJsonLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    was_truncated: bool = False
    had_incomplete_tail: bool = False
    io_error: str = ""
    generation: int = 1
    file_id: str = ""
    prefix_sha256: str = ""
    tail_sha256: str = ""
    was_replaced: bool = False


@dataclass
class CommitResult:
    """Outcome of atomically committing ingested messages and advancing the cursor."""

    inserted: list[dict[str, Any]] = field(default_factory=list)
    stale_skipped: bool = False


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest() if data else ""


def read_incremental_jsonl(
    path: Path | str,
    *,
    byte_offset: int = 0,
    prev_file_size: int = 0,
    prev_generation: int = 1,
    prev_file_id: str = "",
    prev_prefix_sha256: str = "",
    prev_tail_sha256: str = "",
) -> IncrementalReadResult:
    """Read only complete newline-terminated JSON objects starting at ``byte_offset``.

    - Uses bounded O(1) fingerprints (``file_id``, 512B ``prefix_sha256``, 512B
      ``tail_sha256`` at ``byte_offset``) plus ``file_size < byte_offset`` to detect
      file truncation or atomic replacement without rereading multi-MB files.
    - Leaves incomplete trailing lines (including partial multi-byte UTF-8 sequences at EOF)
      unread without advancing ``end_offset`` past them.
    - Skips malformed UTF-8 or malformed JSON on complete newline-terminated lines,
      recording sanitized warnings and advancing past only the malformed line.
    - Handles transient ``PermissionError`` / ``OSError`` gracefully without raising.
    """
    src = Path(path)
    src_str = str(src)
    requested_offset = max(0, int(byte_offset))
    base_generation = max(1, int(prev_generation))

    try:
        st = src.stat()
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return IncrementalReadResult(
            source_path=src_str,
            start_offset=requested_offset,
            end_offset=requested_offset,
            file_size=0,
            mtime_ns=0,
            io_error=f"{type(exc).__name__}",
            generation=base_generation,
        )

    file_size = int(st.st_size)
    mtime_ns = int(st.st_mtime_ns)
    st_ino = int(getattr(st, "st_ino", 0) or 0)
    st_dev = int(getattr(st, "st_dev", 0) or 0)
    curr_file_id = f"{st_dev}:{st_ino}" if st_ino != 0 else ""

    was_truncated = False
    was_replaced = False
    effective_offset = requested_offset

    try:
        with src.open("rb") as fh:
            prefix_buf = fh.read(min(file_size, 512)) if file_size > 0 else b""
            curr_prefix_sha256 = _sha256_hex(prefix_buf)

            if requested_offset > 0:
                if file_size < requested_offset:
                    was_truncated = True
                    was_replaced = True
                elif prev_file_id and curr_file_id and prev_file_id != curr_file_id:
                    was_replaced = True
                elif prev_prefix_sha256:
                    check_len = min(prev_file_size, 512) if prev_file_size > 0 else min(requested_offset, 512)
                    if _sha256_hex(prefix_buf[:check_len]) != prev_prefix_sha256:
                        was_replaced = True

                if not was_replaced and prev_tail_sha256 and file_size >= requested_offset:
                    tail_start = max(0, requested_offset - 512)
                    tail_len = min(requested_offset, 512)
                    fh.seek(tail_start)
                    tail_at_prev = fh.read(tail_len)
                    if _sha256_hex(tail_at_prev) != prev_tail_sha256:
                        was_replaced = True
            elif prev_file_size > 0:
                if prev_file_id and curr_file_id and prev_file_id != curr_file_id:
                    was_replaced = True
                elif prev_prefix_sha256:
                    check_len = min(prev_file_size, 512)
                    if _sha256_hex(prefix_buf[:check_len]) != prev_prefix_sha256:
                        was_replaced = True

            if was_replaced:
                was_truncated = True
                effective_offset = 0
                generation = base_generation + 1
            else:
                generation = base_generation

            if file_size == effective_offset:
                end_tail_sha = ""
                if effective_offset > 0:
                    if not was_replaced and prev_tail_sha256:
                        end_tail_sha = prev_tail_sha256
                    else:
                        t_start = max(0, effective_offset - 512)
                        fh.seek(t_start)
                        end_tail_sha = _sha256_hex(fh.read(min(effective_offset, 512)))
                return IncrementalReadResult(
                    source_path=src_str,
                    start_offset=effective_offset,
                    end_offset=effective_offset,
                    file_size=file_size,
                    mtime_ns=mtime_ns,
                    was_truncated=was_truncated,
                    generation=generation,
                    file_id=curr_file_id,
                    prefix_sha256=curr_prefix_sha256,
                    tail_sha256=end_tail_sha,
                    was_replaced=was_replaced,
                )

            fh.seek(effective_offset)
            raw_bytes = fh.read()

            if not raw_bytes:
                end_tail_sha = ""
                if effective_offset > 0:
                    t_start = max(0, effective_offset - 512)
                    fh.seek(t_start)
                    end_tail_sha = _sha256_hex(fh.read(min(effective_offset, 512)))
                return IncrementalReadResult(
                    source_path=src_str,
                    start_offset=effective_offset,
                    end_offset=effective_offset,
                    file_size=file_size,
                    mtime_ns=mtime_ns,
                    was_truncated=was_truncated,
                    generation=generation,
                    file_id=curr_file_id,
                    prefix_sha256=curr_prefix_sha256,
                    tail_sha256=end_tail_sha,
                    was_replaced=was_replaced,
                )

            last_nl = raw_bytes.rfind(b"\n")
            if last_nl == -1:
                # No complete newline-terminated line yet (partial write or split UTF-8 char).
                end_tail_sha = ""
                if effective_offset > 0:
                    if not was_replaced and prev_tail_sha256:
                        end_tail_sha = prev_tail_sha256
                    else:
                        t_start = max(0, effective_offset - 512)
                        fh.seek(t_start)
                        end_tail_sha = _sha256_hex(fh.read(min(effective_offset, 512)))
                return IncrementalReadResult(
                    source_path=src_str,
                    start_offset=effective_offset,
                    end_offset=effective_offset,
                    file_size=file_size,
                    mtime_ns=mtime_ns,
                    was_truncated=was_truncated,
                    had_incomplete_tail=True,
                    generation=generation,
                    file_id=curr_file_id,
                    prefix_sha256=curr_prefix_sha256,
                    tail_sha256=end_tail_sha,
                    was_replaced=was_replaced,
                )

            complete_bytes = raw_bytes[: last_nl + 1]
            end_offset = effective_offset + len(complete_bytes)
            had_incomplete_tail = (last_nl + 1) < len(raw_bytes)

            if end_offset == 0:
                end_tail_sha = ""
            else:
                t_start = max(0, end_offset - 512)
                if t_start >= effective_offset:
                    end_tail_sha = _sha256_hex(complete_bytes[t_start - effective_offset :])
                else:
                    fh.seek(t_start)
                    end_tail_sha = _sha256_hex(fh.read(min(end_offset, 512)))
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return IncrementalReadResult(
            source_path=src_str,
            start_offset=requested_offset,
            end_offset=requested_offset,
            file_size=file_size,
            mtime_ns=mtime_ns,
            io_error=f"{type(exc).__name__}",
            generation=base_generation,
        )

    records: list[IndexedJsonLine] = []
    warnings: list[str] = []
    pos = 0
    for raw_line in complete_bytes.splitlines(keepends=True):
        line_offset = effective_offset + pos
        pos += len(raw_line)
        line_end = effective_offset + pos

        stripped = raw_line.strip()
        if not stripped:
            continue

        try:
            text = stripped.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            msg = f"Malformed UTF-8 line skipped at byte_offset={line_offset} ({type(exc).__name__})"
            warnings.append(msg)
            logger.warning("%s in %s", msg, src.name)
            continue

        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            msg = f"Malformed JSON line skipped at byte_offset={line_offset} ({exc.msg})"
            warnings.append(msg)
            logger.warning("%s in %s", msg, src.name)
            continue

        if not isinstance(obj, dict):
            msg = f"Non-object JSON line skipped at byte_offset={line_offset}"
            warnings.append(msg)
            logger.warning("%s in %s", msg, src.name)
            continue

        records.append(IndexedJsonLine(byte_offset=line_offset, end_offset=line_end, data=obj))

    return IncrementalReadResult(
        source_path=src_str,
        start_offset=effective_offset,
        end_offset=end_offset,
        file_size=file_size,
        mtime_ns=mtime_ns,
        records=records,
        warnings=warnings,
        was_truncated=was_truncated,
        had_incomplete_tail=had_incomplete_tail,
        generation=generation,
        file_id=curr_file_id,
        prefix_sha256=curr_prefix_sha256,
        tail_sha256=end_tail_sha,
        was_replaced=was_replaced,
    )


def commit_incremental_ingestion(
    db: WalkDatabase,
    *,
    source_path: str,
    session_id: Optional[str],
    provider: str,
    messages: list[dict[str, Any]],
    expected_prev_offset: int,
    byte_offset: int,
    file_size: int,
    mtime_ns: int,
    last_source_id: str = "",
    was_truncated: bool = False,
    generation: int = 1,
    expected_generation: Optional[int] = None,
    file_id: str = "",
    prefix_sha256: str = "",
    tail_sha256: str = "",
    parser_state: Optional[dict[str, Any]] = None,
    reconciliations: Optional[list[dict[str, Any]]] = None,
) -> CommitResult:
    """Atomically persist ingested messages and advance ``source_cursors`` with generation/offset guard."""
    inserted, stale_skipped = db.ingest_messages_and_advance_cursor_with_status(
        source_path=source_path,
        session_id=session_id,
        provider=provider,
        messages=messages,
        byte_offset=byte_offset,
        file_size=file_size,
        mtime_ns=mtime_ns,
        last_source_id=last_source_id,
        generation=generation,
        file_id=file_id,
        prefix_sha256=prefix_sha256,
        tail_sha256=tail_sha256,
        parser_state=parser_state,
        reconciliations=reconciliations,
        expected_generation=expected_generation,
        expected_byte_offset=expected_prev_offset,
        was_replaced=was_truncated,
    )
    if stale_skipped:
        logger.warning(
            "Skipping stale incremental commit for %s (expected_offset=%d, new_offset=%d, expected_gen=%s)",
            Path(source_path).name,
            expected_prev_offset,
            byte_offset,
            expected_generation,
        )
    return CommitResult(inserted=inserted, stale_skipped=stale_skipped)
