"""Persistent session store + unified discovery of active Claude, Codex, and Antigravity sessions."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .config import BridgeConfig
from .database import WalkDatabase
from .legacy_import import import_legacy_sessions_json
from .models import (
    BackendName,
    HistoryEntry,
    SessionRecord,
    backend_to_provider,
    provider_to_backend,
    utc_now_iso,
)

_UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
_PREVIEW_HISTORY_LIMIT = 20


class SessionStore:
    """Manages Walk Bridge sessions in SQLite and merges live local Claude, Codex, and Antigravity sessions."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.db = WalkDatabase(config.db_path)
        import_legacy_sessions_json(self.db, config.sessions_file)

    @property
    def active_session_id(self) -> str:
        val = self.db.get_preference("selected_session_id", "")
        return val if isinstance(val, str) else ""

    @active_session_id.setter
    def active_session_id(self, value: str) -> None:
        self.db.set_preference("selected_session_id", value or "")

    def _row_to_record(self, row: dict, *, history_limit: int = _PREVIEW_HISTORY_LIMIT) -> SessionRecord:
        msg_rows = self.db.list_messages(row["id"], limit=history_limit, latest=True) if history_limit > 0 else []
        history = [
            HistoryEntry(
                role="assistant" if m["role"] == "assistant" else "user",
                text=m["markdown_text"],
                timestamp=m["created_at"],
            )
            for m in msg_rows
            if m["role"] in ("user", "assistant")
        ]
        return SessionRecord(
            id=row["id"],
            backend=provider_to_backend(row["provider"]),
            title=row["title"],
            cwd=row["cwd"],
            external_session_id=row["external_session_id"],
            source="discovered" if row["source"] == "discovered" else "bridge",
            updated_at=row["updated_at"],
            history=history,
            meta=dict(row.get("meta") or {}),
            provider=row["provider"],
            created_at=row["created_at"],
            project=row["project"],
        )

    def save(self) -> None:
        """No-op retained for backward compatibility; SQLite is updated via targeted methods."""
        return None

    def update_session_metadata(self, session_id: str, **meta_updates: Any) -> Optional[SessionRecord]:
        """Atomically merge only ``meta_updates`` into the session's current DB ``meta_json``."""
        updated = self.db.update_session_metadata(session_id, **meta_updates)
        if updated is None:
            return None
        return self._row_to_record(updated, history_limit=_PREVIEW_HISTORY_LIMIT)

    def update_session_fields(self, session_id: str, **fields: Any) -> Optional[SessionRecord]:
        """Atomically update targeted columns on a single session in SQLite."""
        updated = self.db.update_session(session_id, **fields)
        if updated is None:
            return None
        return self._row_to_record(updated, history_limit=_PREVIEW_HISTORY_LIMIT)

    def list_bridge_sessions(self) -> list[SessionRecord]:
        rows = self.db.list_sessions(include_subagents=False)
        return [self._row_to_record(row, history_limit=_PREVIEW_HISTORY_LIMIT) for row in rows]

    def get(self, session_id: str) -> Optional[SessionRecord]:
        row = self.db.get_session(session_id)
        if row is None:
            return None
        return self._row_to_record(row, history_limit=_PREVIEW_HISTORY_LIMIT)

    def get_messages(
        self,
        session_id: str,
        *,
        limit: int = 50,
        before_seq: Optional[int] = None,
        after_seq: Optional[int] = None,
        latest: bool = False,
    ) -> list[dict]:
        """Return bounded paginated messages for ``session_id`` from SQLite."""
        return self.db.list_messages(
            session_id,
            limit=limit,
            before_seq=before_seq,
            after_seq=after_seq,
            latest=latest,
        )

    def get_or_create_active(self, default_backend: BackendName = "codex") -> SessionRecord:
        active_id = self.active_session_id
        if active_id:
            rec = self.get(active_id)
            if rec is not None:
                return rec
        existing = self.db.list_sessions(include_subagents=False, limit=1)
        if existing:
            self.active_session_id = existing[0]["id"]
            return self._row_to_record(existing[0], history_limit=_PREVIEW_HISTORY_LIMIT)
        return self.create_session(backend=default_backend, cwd=str(self.config.default_cwd))

    def create_session(
        self,
        backend: BackendName,
        cwd: str = "",
        title: str = "",
        external_session_id: str = "",
        source: str = "bridge",
        meta: Optional[dict] = None,
        make_active: bool = True,
    ) -> SessionRecord:
        resolved_cwd = cwd or str(self.config.default_cwd)
        folder_name = Path(resolved_cwd).name or resolved_cwd
        sid = str(uuid.uuid4())
        resolved_title = title or f"{backend.title()} · {folder_name}"
        meta_dict = dict(meta or {})
        provider = backend_to_provider(backend, meta=meta_dict, title=resolved_title)
        row = self.db.create_session(
            id=sid,
            provider=provider,
            external_session_id=external_session_id,
            source="discovered" if source == "discovered" else "bridge",
            project=folder_name,
            cwd=resolved_cwd,
            title=resolved_title,
            is_subagent=False,
            meta=meta_dict,
        )
        if make_active:
            self.active_session_id = sid
        return self._row_to_record(row, history_limit=0)

    def set_active(self, session_id: str) -> Optional[SessionRecord]:
        existing = self.db.get_session(session_id)
        if existing is None:
            return None
        updated = self.db.update_session(session_id, updated_at=utc_now_iso())
        assert updated is not None
        self.active_session_id = updated["id"]
        return self._row_to_record(updated, history_limit=_PREVIEW_HISTORY_LIMIT)

    def record_turn(
        self,
        session: SessionRecord,
        user_text: str,
        assistant_text: str,
        external_session_id: str = "",
    ) -> None:
        now = utc_now_iso()
        updated = self.db.record_turn(
            session_id=session.id,
            user_text=user_text,
            assistant_text=assistant_text,
            external_session_id=external_session_id,
            timestamp=now,
        )
        session.history.append(HistoryEntry(role="user", text=user_text, timestamp=now))
        session.history.append(HistoryEntry(role="assistant", text=assistant_text, timestamp=now))
        session.external_session_id = updated["external_session_id"]
        session.updated_at = updated["updated_at"]
        session.meta = dict(updated.get("meta") or {})

    def attach_discovered(
        self,
        backend: BackendName,
        external_id: str,
        title: str,
        cwd: str,
        meta: Optional[dict] = None,
        make_active: bool = True,
    ) -> SessionRecord:
        meta_dict = dict(meta or {})
        resolved_cwd = cwd or str(self.config.default_cwd)
        folder_name = Path(resolved_cwd).name or resolved_cwd
        resolved_title = title or f"{backend.title()} · {folder_name}"
        provider = backend_to_provider(backend, meta=meta_dict, title=resolved_title)
        row = self.db.attach_or_update_discovered_session(
            provider=provider,
            external_session_id=external_id,
            title=resolved_title,
            cwd=resolved_cwd,
            project=folder_name,
            meta=meta_dict,
            make_active=make_active,
        )
        return self._row_to_record(row, history_limit=_PREVIEW_HISTORY_LIMIT)

    def list_unified_sessions(self, limit_per_backend: int = 8) -> list[dict]:
        """Single deduplicated list of all active bridge + discovered local sessions, newest first."""
        active = self.get_or_create_active()
        seen_ext: set[tuple[str, str]] = set()
        unified: list[dict] = []

        for s in self.list_bridge_sessions():
            s_provider = s.provider or backend_to_provider(s.backend, meta=s.meta, title=s.title)
            if s.external_session_id:
                seen_ext.add((s_provider, s.external_session_id))
            d = s.to_dict()
            d["provider"] = s_provider
            d["is_active"] = s.id == active.id
            d["attached"] = True
            d["last_preview"] = s.history[-1].text[:90] if s.history else ""
            unified.append(d)

        for disc in self.discover_external_sessions(limit_per_backend=limit_per_backend):
            disc_provider = disc.get("provider") or backend_to_provider(
                disc["backend"], meta=disc.get("meta"), title=disc.get("title", "")
            )
            key = (disc_provider, disc["external_session_id"])
            if key in seen_ext:
                continue
            seen_ext.add(key)
            unified.append(
                {
                    "id": "",
                    "backend": disc["backend"],
                    "provider": disc_provider,
                    "title": disc["title"],
                    "cwd": disc["cwd"],
                    "external_session_id": disc["external_session_id"],
                    "source": "discovered",
                    "updated_at": disc["updated_at"],
                    "meta": disc.get("meta", {}),
                    "is_active": False,
                    "attached": False,
                    "last_preview": disc.get("last_preview", ""),
                }
            )

        unified.sort(key=lambda x: (x["is_active"], x["updated_at"]), reverse=True)
        for idx, item in enumerate(unified, start=1):
            item["index"] = idx
        return unified

    def _allowed_session_id_set(self) -> set[str]:
        return {str(s).strip() for s in self.config.allowed_session_ids if str(s).strip()}

    def discover_external_sessions(self, limit_per_backend: int = 8) -> list[dict]:
        if self.config.mobile_only:
            return []
        discovered: list[dict] = []
        discovered.extend(self._discover_claude(limit_per_backend))
        discovered.extend(self._discover_codex(limit_per_backend))
        discovered.extend(self._discover_antigravity(limit_per_backend))
        allowed = self._allowed_session_id_set()
        if allowed:
            discovered = [
                item
                for item in discovered
                if str(item.get("external_session_id") or "").strip() in allowed
            ]
        discovered.sort(key=lambda x: x["updated_at"], reverse=True)
        return discovered

    def _discover_claude(self, limit: int) -> list[dict]:
        root = self.config.claude_projects_dir
        if not root.exists():
            return []
        allowed = self._allowed_session_id_set()
        files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        results: list[dict] = []
        for path in files:
            if len(results) >= limit:
                break
            if path.name.startswith("agent-") or "subagents" in path.parts:
                continue
            session_id = path.stem
            if allowed and session_id not in allowed:
                continue
            cwd = ""
            preview = ""
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as f:
                    for _ in range(30):
                        line = f.readline()
                        if not line:
                            break
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not cwd and obj.get("cwd"):
                            cwd = str(obj["cwd"])
                        if not preview and obj.get("type") == "user":
                            msg = obj.get("message", {})
                            content = msg.get("content", "")
                            if isinstance(content, str) and content.strip():
                                preview = content.strip().replace("\n", " ")[:64]
                        if cwd and preview:
                            break
            except OSError:
                continue
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
            folder = Path(cwd).name if cwd else path.parent.name
            results.append(
                {
                    "backend": "claude",
                    "external_session_id": session_id,
                    "title": f"Claude · {folder}" + (f" — {preview}" if preview else ""),
                    "cwd": cwd or str(self.config.default_cwd),
                    "updated_at": mtime,
                    "last_preview": preview,
                    "meta": {"jsonl_path": str(path)},
                }
            )
        return results

    def _discover_codex(self, limit: int) -> list[dict]:
        root = self.config.codex_sessions_dir
        if not root.exists():
            return []
        allowed = self._allowed_session_id_set()
        files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        candidate_files = files if allowed else files[:limit]
        results: list[dict] = []
        for path in candidate_files:
            if len(results) >= limit:
                break
            # Extract real Codex UUID (needed by `codex exec resume <UUID>`)
            m_uuid = _UUID_RE.search(path.stem)
            session_id = m_uuid.group(1) if m_uuid else path.stem
            cwd = ""
            preview = ""
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as f:
                    for _ in range(30):
                        line = f.readline()
                        if not line:
                            break
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        payload = obj.get("payload", obj)
                        if isinstance(payload, dict):
                            if obj.get("type") == "session_meta" and payload.get("id"):
                                session_id = str(payload["id"])
                            if not cwd and payload.get("cwd"):
                                cwd = str(payload["cwd"])
                            if not preview and payload.get("role") == "user":
                                content = payload.get("content", "")
                                if isinstance(content, list):
                                    parts = [c.get("text", "") for c in content if isinstance(c, dict)]
                                    content = " ".join(parts)
                                if isinstance(content, str) and content.strip():
                                    clean = content.strip().replace("\n", " ")
                                    if not clean.startswith("# AGENTS.md") and not clean.startswith("<environment_context"):
                                        preview = clean[:64]
                        if cwd and preview:
                            break
            except OSError:
                continue
            if allowed and session_id not in allowed:
                continue
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
            folder = Path(cwd).name if cwd else "Codex"
            results.append(
                {
                    "backend": "codex",
                    "external_session_id": session_id,
                    "title": f"Codex · {folder}" + (f" — {preview}" if preview else ""),
                    "cwd": cwd or str(self.config.default_cwd),
                    "updated_at": mtime,
                    "last_preview": preview,
                    "meta": {"jsonl_path": str(path)},
                }
            )
        return results

    def _discover_antigravity(self, limit: int) -> list[dict]:
        allowed = self._allowed_session_id_set()
        candidates: list[tuple[Path, str, str]] = []
        for root, label, provider in (
            (self.config.antigravity_brain_dir, "Antigravity", "antigravity-desktop"),
            (self.config.antigravity_cli_brain_dir, "Antigravity CLI", "antigravity-cli"),
        ):
            if root.exists():
                for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
                    candidates.append((path, label, provider))
        if not candidates:
            return []
        candidates.sort(key=lambda item: item[0].stat().st_mtime, reverse=True)
        selected_candidates = candidates if allowed else candidates[:limit]
        results: list[dict] = []
        for path, label, provider in selected_candidates:
            if len(results) >= limit:
                break
            conv_id = path.parents[2].name
            if allowed and conv_id not in allowed:
                continue
            preview = ""
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as f:
                    for _ in range(20):
                        line = f.readline()
                        if not line:
                            break
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("source") == "USER" or obj.get("user_request"):
                            text = obj.get("content") or obj.get("user_request") or obj.get("text") or ""
                            if isinstance(text, str) and text.strip():
                                preview = text.strip().replace("\n", " ")[:64]
                                break
            except OSError:
                continue
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
            results.append(
                {
                    "backend": "antigravity",
                    "provider": provider,
                    "external_session_id": conv_id,
                    "title": f"{label} · {conv_id[:8]}" + (f" — {preview}" if preview else ""),
                    "cwd": str(self.config.default_cwd),
                    "updated_at": mtime,
                    "last_preview": preview,
                    "meta": {"transcript_path": str(path)},
                }
            )
        return results
