"""Reversible, read-only legacy ``data/sessions.json`` importer for Walk Voice Bridge."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .database import VALID_PROVIDERS, VALID_ROLES, VALID_SOURCES, WalkDatabase, utc_now_iso

LEGACY_IMPORT_PREF_KEY = "legacy_json_import_v1"


class LegacyImportError(ValueError):
    """Raised when ``sessions.json`` is malformed or contains invalid/conflicting records."""


@dataclass(frozen=True)
class LegacyImportResult:
    imported_sessions: int
    imported_messages: int
    selected_session_id: str
    skipped: bool = False
    reason: str = ""


def classify_legacy_provider(
    backend: str,
    meta: dict[str, Any] | None = None,
    title: str = "",
) -> str:
    """Conservatively map a legacy backend name to a canonical SQLite provider."""
    raw = str(backend or "").strip().lower()
    if raw in VALID_PROVIDERS:
        return raw
    if raw in ("claude", "codex"):
        return raw
    if raw == "antigravity":
        meta_dict = meta or {}
        transcript_path = str(meta_dict.get("transcript_path", "")).lower()
        explicit_provider = str(meta_dict.get("provider", "")).lower()
        if (
            "antigravity-cli" in transcript_path
            or explicit_provider == "antigravity-cli"
            or "antigravity cli" in title.lower()
        ):
            return "antigravity-cli"
        return "antigravity-desktop"
    raise LegacyImportError(f"Unsupported legacy backend: {backend!r}")


def _validate_and_normalize_payload(payload: Any) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise LegacyImportError("Legacy sessions.json root must be a JSON object.")

    raw_sessions = payload.get("sessions")
    if raw_sessions is None:
        raw_sessions = []
    if not isinstance(raw_sessions, list):
        raise LegacyImportError("Legacy sessions.json 'sessions' field must be a list.")

    active_session_id = payload.get("active_session_id", "")
    if active_session_id is None:
        active_session_id = ""
    if not isinstance(active_session_id, str):
        raise LegacyImportError("Legacy sessions.json 'active_session_id' must be a string.")

    seen_ids: set[str] = set()
    seen_external: set[tuple[str, str]] = set()
    normalized: list[dict[str, Any]] = []

    for idx, item in enumerate(raw_sessions):
        if not isinstance(item, dict):
            raise LegacyImportError(f"Legacy session entry at index {idx} must be an object.")
        sid = item.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise LegacyImportError(f"Legacy session entry at index {idx} is missing a valid 'id'.")
        if sid in seen_ids:
            raise LegacyImportError(f"Duplicate legacy session id: {sid!r}")
        seen_ids.add(sid)

        backend = item.get("backend", "")
        meta = item.get("meta")
        if meta is None:
            meta = {}
        if not isinstance(meta, dict):
            raise LegacyImportError(f"Legacy session {sid!r} has non-object 'meta'.")

        title = item.get("title", "Untitled session")
        if not isinstance(title, str):
            raise LegacyImportError(f"Legacy session {sid!r} has non-string 'title'.")

        provider = classify_legacy_provider(str(backend), meta=meta, title=title)
        ext_id = item.get("external_session_id", "")
        if ext_id is None:
            ext_id = ""
        if not isinstance(ext_id, str):
            raise LegacyImportError(f"Legacy session {sid!r} has non-string 'external_session_id'.")
        if ext_id:
            ext_key = (provider, ext_id)
            if ext_key in seen_external:
                raise LegacyImportError(
                    f"Conflicting duplicate external_session_id {ext_id!r} for provider {provider!r}."
                )
            seen_external.add(ext_key)

        source = item.get("source", "bridge")
        if source not in VALID_SOURCES:
            raise LegacyImportError(f"Legacy session {sid!r} has invalid source {source!r}.")

        cwd = item.get("cwd", "")
        if cwd is None:
            cwd = ""
        if not isinstance(cwd, str):
            raise LegacyImportError(f"Legacy session {sid!r} has non-string 'cwd'.")

        updated_at = item.get("updated_at") or utc_now_iso()
        if not isinstance(updated_at, str):
            raise LegacyImportError(f"Legacy session {sid!r} has non-string 'updated_at'.")

        created_at = item.get("created_at") or updated_at
        if not isinstance(created_at, str):
            raise LegacyImportError(f"Legacy session {sid!r} has non-string 'created_at'.")

        raw_history = item.get("history", [])
        if raw_history is None:
            raw_history = []
        if not isinstance(raw_history, list):
            raise LegacyImportError(f"Legacy session {sid!r} has non-list 'history'.")

        norm_history: list[dict[str, str]] = []
        for h_idx, entry in enumerate(raw_history):
            if not isinstance(entry, dict):
                raise LegacyImportError(f"Legacy session {sid!r} history[{h_idx}] must be an object.")
            role = entry.get("role", "user")
            if role not in VALID_ROLES:
                raise LegacyImportError(f"Legacy session {sid!r} history[{h_idx}] has invalid role {role!r}.")
            text = entry.get("text", "")
            if not isinstance(text, str):
                raise LegacyImportError(f"Legacy session {sid!r} history[{h_idx}] has non-string text.")
            ts = entry.get("timestamp") or updated_at
            if not isinstance(ts, str):
                raise LegacyImportError(f"Legacy session {sid!r} history[{h_idx}] has non-string timestamp.")
            norm_history.append({"role": role, "text": text, "timestamp": ts})

        project = Path(cwd).name if cwd else ""
        normalized.append(
            {
                "id": sid,
                "provider": provider,
                "external_session_id": ext_id,
                "source": source,
                "project": project,
                "cwd": cwd,
                "title": title,
                "created_at": created_at,
                "updated_at": updated_at,
                "meta_json": json.dumps(meta),
                "history": norm_history,
            }
        )

    return active_session_id, normalized


def _validate_existing_session_identity(existing: Any, sess: dict[str, Any]) -> None:
    """Reject merging legacy history into an existing SQLite session with conflicting/uncertain identity."""
    if existing["provider"] != sess["provider"]:
        raise LegacyImportError(
            f"Conflicting provider for existing session {sess['id']!r}: "
            f"SQLite has {existing['provider']!r}, legacy has {sess['provider']!r}."
        )
    existing_ext = existing["external_session_id"] or ""
    legacy_ext = sess["external_session_id"] or ""
    if existing_ext != legacy_ext:
        if existing_ext and legacy_ext:
            raise LegacyImportError(
                f"Conflicting external_session_id for existing session {sess['id']!r}: "
                f"SQLite has {existing_ext!r}, legacy has {legacy_ext!r}."
            )
        raise LegacyImportError(
            f"Uncertain external_session_id for existing session {sess['id']!r}: "
            f"SQLite has {existing_ext!r}, legacy has {legacy_ext!r}."
        )
    if not existing_ext and not legacy_ext:
        existing_cwd = (existing["cwd"] or "").strip()
        legacy_cwd = (sess["cwd"] or "").strip()
        if existing_cwd != legacy_cwd:
            raise LegacyImportError(
                f"Conflicting or uncertain cwd for unbound existing session {sess['id']!r}: "
                f"SQLite has {existing_cwd!r}, legacy has {legacy_cwd!r}."
            )


def import_legacy_sessions_json(
    db: WalkDatabase,
    sessions_file: Path,
    *,
    force: bool = False,
) -> LegacyImportResult:
    """Import ``sessions.json`` into SQLite strictly read-only in a single transaction."""
    if not force and db.get_preference(LEGACY_IMPORT_PREF_KEY) is not None:
        selected = db.get_preference("selected_session_id", "")
        return LegacyImportResult(
            imported_sessions=0,
            imported_messages=0,
            selected_session_id=selected if isinstance(selected, str) else "",
            skipped=True,
            reason="already_imported",
        )

    if not sessions_file.exists():
        selected = db.get_preference("selected_session_id", "")
        return LegacyImportResult(
            imported_sessions=0,
            imported_messages=0,
            selected_session_id=selected if isinstance(selected, str) else "",
            skipped=True,
            reason="missing_file",
        )

    try:
        raw_text = sessions_file.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LegacyImportError(f"Failed to parse legacy sessions file {sessions_file.name}: {exc}") from exc

    active_session_id, sessions = _validate_and_normalize_payload(payload)
    imported_sessions = 0
    imported_messages = 0
    imported_ids: set[str] = set()

    with db.transaction() as conn:
        for sess in sessions:
            imported_ids.add(sess["id"])
            existing = conn.execute(
                "SELECT id, provider, external_session_id, cwd FROM sessions WHERE id = ?",
                (sess["id"],),
            ).fetchone()
            if existing is not None:
                _validate_existing_session_identity(existing, sess)
            if existing is None and sess["external_session_id"]:
                conflict = conn.execute(
                    "SELECT id FROM sessions WHERE provider = ? AND external_session_id = ?",
                    (sess["provider"], sess["external_session_id"]),
                ).fetchone()
                if conflict is not None:
                    raise LegacyImportError(
                        f"Conflicting existing session for ({sess['provider']}, {sess['external_session_id']})."
                    )
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, provider, external_session_id, source, project,
                        cwd, title, is_subagent, created_at, updated_at, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        sess["id"],
                        sess["provider"],
                        sess["external_session_id"],
                        sess["source"],
                        sess["project"],
                        sess["cwd"],
                        sess["title"],
                        sess["created_at"],
                        sess["updated_at"],
                        sess["meta_json"],
                    ),
                )
                imported_sessions += 1

            for idx, entry in enumerate(sess["history"]):
                source_msg_id = f"legacy:{sess['id']}:{idx}"
                dup = conn.execute(
                    "SELECT id, role, markdown_text FROM messages WHERE session_id = ? AND source_message_id = ?",
                    (sess["id"], source_msg_id),
                ).fetchone()
                if dup is not None:
                    if dup["role"] != entry["role"] or dup["markdown_text"] != entry["text"]:
                        raise LegacyImportError(
                            f"Conflicting content for legacy message {source_msg_id!r} in session {sess['id']!r}."
                        )
                    continue
                db._insert_message_in_tx(
                    conn,
                    session_id=sess["id"],
                    role=entry["role"],
                    markdown_text=entry["text"],
                    speech_text=entry["text"],
                    source_message_id=source_msg_id,
                    created_at=entry["timestamp"],
                    read_at=entry["timestamp"],
                    listened_at=entry["timestamp"],
                    playback_offset_sec=0.0,
                    audio_path="",
                    ignore_duplicate=True,
                )
                imported_messages += 1

        selected_id = ""
        existing_pref = conn.execute(
            "SELECT value_json FROM preferences WHERE key = 'selected_session_id'"
        ).fetchone()
        if existing_pref is not None:
            selected_id = json.loads(existing_pref["value_json"])
        elif active_session_id:
            valid_active = (
                active_session_id in imported_ids
                or conn.execute(
                    "SELECT 1 FROM sessions WHERE id = ?",
                    (active_session_id,),
                ).fetchone()
                is not None
            )
            if valid_active:
                selected_id = active_session_id
                conn.execute(
                    """
                    INSERT INTO preferences (key, value_json, updated_at)
                    VALUES ('selected_session_id', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (json.dumps(selected_id), utc_now_iso()),
                )

        marker = {
            "imported_at": utc_now_iso(),
            "imported_sessions": imported_sessions,
            "imported_messages": imported_messages,
            "source_file": sessions_file.name,
        }
        conn.execute(
            """
            INSERT INTO preferences (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (LEGACY_IMPORT_PREF_KEY, json.dumps(marker), utc_now_iso()),
        )

    return LegacyImportResult(
        imported_sessions=imported_sessions,
        imported_messages=imported_messages,
        selected_session_id=selected_id,
        skipped=False,
        reason="imported",
    )
