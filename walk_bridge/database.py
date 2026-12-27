"""SQLite persistence layer, migrations, and atomic CRUD for Walk Voice Bridge."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$")

VALID_PROVIDERS = ("codex", "claude", "antigravity-cli", "antigravity-desktop")
VALID_SOURCES = ("bridge", "discovered")
VALID_CONTROL_METHODS = ("walk-app-server", "walk-cli-resume", "lpm", "external-read-only")
VALID_EXECUTION_STATES = (
    "starting",
    "idle",
    "running",
    "waiting_for_approval",
    "interrupting",
    "interrupted",
    "disconnected",
    "recovering",
    "failed",
    "closed",
)
VALID_ROLES = ("user", "assistant", "system")
VALID_BINDING_STATES = ("live", "working", "waiting", "offline", "unresolved")
VALID_OUTBOX_STATUSES = ("draft", "submitting", "queued", "confirmed", "failed", "unknown")
VALID_INPUT_METHODS = ("voice", "text")
VALID_PLAYBACK_STATES = ("queued", "playing", "paused", "completed", "skipped")
VALID_SEGMENT_STATUSES = ("pending", "ready", "failed")
VALID_ACK_EVENTS = (
    "started",
    "progress",
    "paused",
    "segment_completed",
    "answer_completed",
    "interrupted",
    "failed",
)
_OUTBOX_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": ("submitting", "failed"),
    "submitting": ("queued", "failed", "unknown"),
    "queued": ("confirmed", "failed", "unknown"),
    "unknown": ("confirmed", "failed"),
    "confirmed": (),
    "failed": (),
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split a migration SQL script into individual complete statements."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buffer.append(line)
        candidate = "\n".join(buffer)
        if sqlite3.complete_statement(candidate):
            statements.append(candidate)
            buffer.clear()
    leftover = "\n".join(buffer).strip()
    if leftover:
        statements.append(leftover)
    return statements


class WalkDatabase:
    """Thread-safe SQLite store with versioned migrations and atomic transactions.

    Authoritative playback progress semantics:
    - ``playback_queue`` (``segment_index``, ``offset_sec``, ``state``) is the
      authoritative source for active/queued playback position.
    - ``messages.playback_offset_sec`` is a mirrored resume-offset snapshot kept in
      sync atomically whenever ``update_playback_progress`` or
      ``mark_message_listened(..., offset_sec=...)`` runs.
    - ``messages.read_at`` tracks visual reading independently of ``listened_at``,
      ``playback_offset_sec``, and ``playback_queue``.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a configured read connection and close it cleanly."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize and run an atomic IMMEDIATE transaction under ``self._lock``."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        """Apply any pending numbered SQL migrations idempotently in order."""
        migrations: list[tuple[int, Path]] = []
        if MIGRATIONS_DIR.exists():
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                m = _MIGRATION_FILE_RE.match(path.name)
                if m:
                    migrations.append((int(m.group(1)), path))
        migrations.sort(key=lambda item: item[0])

        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            applied = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, sql_path in migrations:
                if version in applied:
                    continue
                sql_text = sql_path.read_text(encoding="utf-8")
                for stmt in _split_sql_statements(sql_text):
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, utc_now_iso()),
                )

    def get_applied_migrations(self) -> list[int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
            return [int(r["version"]) for r in rows]

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------

    def get_preference(self, key: str, default: Any = None) -> Any:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT value_json FROM preferences WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return default
            return json.loads(row["value_json"])

    def _set_preference_in_tx(
        self,
        conn: sqlite3.Connection,
        key: str,
        value: Any,
        *,
        now: Optional[str] = None,
    ) -> None:
        ts = now or utc_now_iso()
        value_json = json.dumps(value)
        conn.execute(
            """
            INSERT INTO preferences (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, value_json, ts),
        )

    def set_preference(self, key: str, value: Any) -> None:
        with self.transaction() as conn:
            self._set_preference_in_tx(conn, key, value)

    def delete_preference(self, key: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM preferences WHERE key = ?", (key,))

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_subagent"] = bool(d.get("is_subagent", 0))
        d.setdefault("control_method", "external-read-only")
        d.setdefault("model", "")
        d.setdefault("execution_state", "idle")
        d.setdefault("current_turn_id", "")
        d.setdefault("controller_instance_id", "")
        try:
            d["meta"] = json.loads(d.get("meta_json") or "{}")
        except json.JSONDecodeError:
            d["meta"] = {}
        return d

    def create_session(
        self,
        *,
        id: Optional[str] = None,
        provider: str,
        external_session_id: str = "",
        source: str = "bridge",
        project: str = "",
        cwd: str = "",
        title: str = "",
        is_subagent: bool = False,
        control_method: str = "external-read-only",
        model: str = "",
        execution_state: str = "idle",
        current_turn_id: str = "",
        controller_instance_id: str = "",
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider!r}")
        if source not in VALID_SOURCES:
            raise ValueError(f"Invalid source: {source!r}")
        if control_method not in VALID_CONTROL_METHODS:
            raise ValueError(f"Invalid control_method: {control_method!r}")
        if execution_state not in VALID_EXECUTION_STATES:
            raise ValueError(f"Invalid execution_state: {execution_state!r}")
        sid = id or str(uuid.uuid4())
        now = utc_now_iso()
        c_at = created_at or now
        u_at = updated_at or c_at
        meta_json = json.dumps(meta or {})
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    id, provider, external_session_id, source, project,
                    cwd, title, is_subagent, control_method, model,
                    execution_state, current_turn_id, controller_instance_id,
                    created_at, updated_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    provider,
                    external_session_id,
                    source,
                    project,
                    cwd,
                    title,
                    1 if is_subagent else 0,
                    control_method,
                    model,
                    execution_state,
                    current_turn_id,
                    controller_instance_id,
                    c_at,
                    u_at,
                    meta_json,
                ),
            )
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
            assert row is not None
            return self._row_to_session(row)

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return self._row_to_session(row) if row is not None else None

    def get_session_by_external(self, provider: str, external_session_id: str) -> Optional[dict[str, Any]]:
        if not external_session_id:
            return None
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE provider = ? AND external_session_id = ?",
                (provider, external_session_id),
            ).fetchone()
            return self._row_to_session(row) if row is not None else None

    def list_sessions(
        self,
        *,
        include_subagents: bool = False,
        provider: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_subagents:
            clauses.append("is_subagent = 0")
        if provider is not None:
            clauses.append("provider = ?")
            params.append(provider)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ?"
            params.append(int(limit))
        sql = f"SELECT * FROM sessions {where} ORDER BY updated_at DESC, id ASC{limit_sql}"
        with self.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_session(r) for r in rows]

    def update_session(self, session_id: str, **fields: Any) -> Optional[dict[str, Any]]:
        allowed = {
            "provider",
            "external_session_id",
            "source",
            "project",
            "cwd",
            "title",
            "is_subagent",
            "control_method",
            "model",
            "execution_state",
            "current_turn_id",
            "controller_instance_id",
            "updated_at",
            "meta",
            "meta_json",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported session field: {k!r}")
            if k == "control_method" and v not in VALID_CONTROL_METHODS:
                raise ValueError(f"Invalid control_method: {v!r}")
            if k == "execution_state" and v not in VALID_EXECUTION_STATES:
                raise ValueError(f"Invalid execution_state: {v!r}")
            if k == "meta":
                updates["meta_json"] = json.dumps(v or {})
            elif k == "is_subagent":
                updates["is_subagent"] = 1 if v else 0
            else:
                updates[k] = v
        if "updated_at" not in updates:
            updates["updated_at"] = utc_now_iso()
        if not updates:
            return self.get_session(session_id)

        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [session_id]
        with self.transaction() as conn:
            conn.execute(f"UPDATE sessions SET {set_clause} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return self._row_to_session(row) if row is not None else None

    def update_session_metadata(self, session_id: str, **meta_updates: Any) -> Optional[dict[str, Any]]:
        """Atomically merge only ``meta_updates`` into current DB ``meta_json``."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                return None
            try:
                current_meta = json.loads(row["meta_json"] or "{}")
                if not isinstance(current_meta, dict):
                    current_meta = {}
            except json.JSONDecodeError:
                current_meta = {}
            if meta_updates:
                current_meta.update(meta_updates)
                conn.execute(
                    "UPDATE sessions SET meta_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(current_meta), utc_now_iso(), session_id),
                )
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                assert row is not None
            return self._row_to_session(row)

    def attach_or_update_discovered_session(
        self,
        *,
        provider: str,
        external_session_id: str,
        title: str = "",
        cwd: str = "",
        project: str = "",
        meta: Optional[dict[str, Any]] = None,
        make_active: bool = True,
    ) -> dict[str, Any]:
        """Atomically attach or update a discovered session inside a single BEGIN IMMEDIATE transaction."""
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider!r}")

        meta_updates = dict(meta or {})
        resolved_cwd = cwd or ""
        resolved_project = project or (Path(resolved_cwd).name or resolved_cwd if resolved_cwd else "")
        resolved_title = title or ""

        with self.transaction() as conn:
            now = utc_now_iso()

            def _update_existing(row: sqlite3.Row) -> dict[str, Any]:
                try:
                    current_meta = json.loads(row["meta_json"] or "{}")
                    if not isinstance(current_meta, dict):
                        current_meta = {}
                except json.JSONDecodeError:
                    current_meta = {}
                if meta_updates:
                    current_meta.update(meta_updates)

                new_cwd = resolved_cwd or row["cwd"]
                new_project = resolved_project or (Path(new_cwd).name or new_cwd if new_cwd else row["project"])
                new_title = row["title"] or resolved_title

                conn.execute(
                    """
                    UPDATE sessions
                    SET cwd = ?, project = ?, title = ?, updated_at = ?, meta_json = ?
                    WHERE id = ?
                    """,
                    (new_cwd, new_project, new_title, now, json.dumps(current_meta), row["id"]),
                )
                updated = conn.execute("SELECT * FROM sessions WHERE id = ?", (row["id"],)).fetchone()
                assert updated is not None
                if make_active:
                    self._set_preference_in_tx(conn, "selected_session_id", updated["id"], now=now)
                return self._row_to_session(updated)

            if external_session_id:
                existing = conn.execute(
                    "SELECT * FROM sessions WHERE provider = ? AND external_session_id = ?",
                    (provider, external_session_id),
                ).fetchone()
                if existing is not None:
                    return _update_existing(existing)

            sid = str(uuid.uuid4())
            try:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, provider, external_session_id, source, project,
                        cwd, title, is_subagent, created_at, updated_at, meta_json
                    ) VALUES (?, ?, ?, 'discovered', ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        sid,
                        provider,
                        external_session_id,
                        resolved_project,
                        resolved_cwd,
                        resolved_title,
                        now,
                        now,
                        json.dumps(meta_updates),
                    ),
                )
            except sqlite3.IntegrityError:
                if not external_session_id:
                    raise
                existing = conn.execute(
                    "SELECT * FROM sessions WHERE provider = ? AND external_session_id = ?",
                    (provider, external_session_id),
                ).fetchone()
                if existing is None:
                    raise
                return _update_existing(existing)

            created = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
            assert created is not None
            if make_active:
                self._set_preference_in_tx(conn, "selected_session_id", sid, now=now)
            return self._row_to_session(created)

    def record_turn(
        self,
        *,
        session_id: str,
        user_text: str,
        assistant_text: str,
        external_session_id: str = "",
        timestamp: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically persist a user+assistant turn and session identity/timestamp update."""
        now = timestamp or utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise ValueError(f"Session not found: {session_id!r}")
            self._insert_message_in_tx(
                conn,
                session_id=session_id,
                role="user",
                markdown_text=user_text,
                speech_text=user_text,
                created_at=now,
                read_at=now,
                listened_at=now,
            )
            self._insert_message_in_tx(
                conn,
                session_id=session_id,
                role="assistant",
                markdown_text=assistant_text,
                speech_text=assistant_text,
                created_at=now,
            )
            if external_session_id:
                conn.execute(
                    "UPDATE sessions SET external_session_id = ?, updated_at = ? WHERE id = ?",
                    (external_session_id, now, session_id),
                )
            else:
                conn.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (now, session_id),
                )
            updated = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            assert updated is not None
            return self._row_to_session(updated)

    def delete_session(self, session_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["content_version"] = int(d.get("content_version") or 1)
        d["is_authoritative"] = bool(d.get("is_authoritative", 0))
        d["playback_eligible"] = bool(d.get("playback_eligible", 0))
        d["source_path"] = str(d.get("source_path") or "")
        d["source_generation"] = int(d.get("source_generation") or 0)
        raw_offset = d.get("source_byte_offset")
        d["source_byte_offset"] = int(raw_offset) if raw_offset is not None else -1
        d["turn_id"] = str(d.get("turn_id") or "")
        return d

    def _upsert_message_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        id: Optional[str] = None,
        session_id: str,
        role: str,
        markdown_text: str,
        speech_text: str = "",
        source_message_id: str = "",
        created_at: Optional[str] = None,
        read_at: Optional[str] = None,
        listened_at: Optional[str] = None,
        playback_offset_sec: float = 0.0,
        audio_path: str = "",
        ignore_duplicate: bool = False,
        content_version: int = 1,
        is_authoritative: bool = False,
        playback_eligible: bool = False,
        auto_enqueue_playback: bool = False,
        source_path: str = "",
        source_generation: int = 0,
        source_byte_offset: int = -1,
        turn_id: str = "",
    ) -> tuple[Optional[dict[str, Any]], str]:
        if role not in VALID_ROLES:
            raise ValueError(f"Invalid message role: {role!r}")

        inc_auth = bool(is_authoritative)
        inc_elig = bool(playback_eligible)

        if source_message_id and (ignore_duplicate or inc_auth):
            existing = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? AND role = ? AND source_message_id = ?",
                (session_id, role, source_message_id),
            ).fetchone()
            if existing is not None:
                existing_auth = bool(existing["is_authoritative"])
                if inc_auth and (not existing_auth or existing["markdown_text"] != markdown_text):
                    new_version = int(existing["content_version"] or 1) + 1
                    new_elig = 1 if (inc_elig or bool(existing["playback_eligible"])) else 0
                    conn.execute(
                        """
                        UPDATE messages
                        SET markdown_text = ?, speech_text = ?, is_authoritative = 1,
                            playback_eligible = ?, content_version = ?
                        WHERE id = ?
                        """,
                        (
                            markdown_text,
                            speech_text,
                            new_elig,
                            new_version,
                            existing["id"],
                        ),
                    )
                    pq = conn.execute(
                        "SELECT * FROM playback_queue WHERE message_id = ?",
                        (existing["id"],),
                    ).fetchone()
                    now = utc_now_iso()
                    if pq is not None:
                        if pq["state"] != "completed":
                            conn.execute(
                                """
                                UPDATE playback_queue
                                SET content_version = ?, segment_index = 0, offset_sec = 0.0, updated_at = ?
                                WHERE message_id = ?
                                """,
                                (new_version, now, existing["id"]),
                            )
                            conn.execute(
                                "UPDATE messages SET playback_offset_sec = 0.0 WHERE id = ?",
                                (existing["id"],),
                            )
                        else:
                            conn.execute(
                                "UPDATE playback_queue SET content_version = ?, updated_at = ? WHERE message_id = ?",
                                (new_version, now, existing["id"]),
                            )
                    elif auto_enqueue_playback and role == "assistant" and new_elig:
                        self._enqueue_playback_in_tx(
                            conn,
                            existing["id"],
                            manual=False,
                            content_version=new_version,
                        )
                    updated = conn.execute(
                        "SELECT * FROM messages WHERE id = ?",
                        (existing["id"],),
                    ).fetchone()
                    assert updated is not None
                    return self._row_to_message(updated), "reconciled"

                # Either existing is already authoritative and incoming is provisional (must ignore),
                # or it is an exact duplicate / provisional repeat.
                if existing_auth and not inc_auth:
                    return self._row_to_message(existing), "ignored"
                if auto_enqueue_playback and role == "assistant" and (inc_elig or bool(existing["playback_eligible"])):
                    if inc_elig and not bool(existing["playback_eligible"]):
                        conn.execute(
                            "UPDATE messages SET playback_eligible = 1 WHERE id = ?",
                            (existing["id"],),
                        )
                    self._enqueue_playback_in_tx(
                        conn,
                        existing["id"],
                        manual=False,
                        content_version=int(existing["content_version"] or 1),
                    )
                return self._row_to_message(existing), "ignored"

        msg_id = id or str(uuid.uuid4())
        c_at = created_at or utc_now_iso()
        c_ver = max(1, int(content_version))
        next_seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM messages").fetchone()
        next_seq = int(next_seq_row["next_seq"])
        conn.execute(
            """
            INSERT INTO messages (
                id, seq, session_id, role, source_message_id, markdown_text,
                speech_text, created_at, read_at, listened_at, playback_offset_sec, audio_path,
                content_version, is_authoritative, playback_eligible,
                source_path, source_generation, source_byte_offset, turn_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_id,
                next_seq,
                session_id,
                role,
                source_message_id,
                markdown_text,
                speech_text,
                c_at,
                read_at,
                listened_at,
                float(playback_offset_sec),
                audio_path,
                c_ver,
                1 if inc_auth else 0,
                1 if inc_elig else 0,
                str(source_path or ""),
                max(0, int(source_generation or 0)),
                int(source_byte_offset) if source_byte_offset is not None else -1,
                str(turn_id or ""),
            ),
        )
        if auto_enqueue_playback and role == "assistant" and inc_elig:
            self._enqueue_playback_in_tx(
                conn,
                msg_id,
                manual=False,
                content_version=c_ver,
            )
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        assert row is not None
        return self._row_to_message(row), "inserted"

    def _insert_message_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        id: Optional[str] = None,
        session_id: str,
        role: str,
        markdown_text: str,
        speech_text: str = "",
        source_message_id: str = "",
        created_at: Optional[str] = None,
        read_at: Optional[str] = None,
        listened_at: Optional[str] = None,
        playback_offset_sec: float = 0.0,
        audio_path: str = "",
        ignore_duplicate: bool = False,
        content_version: int = 1,
        is_authoritative: bool = False,
        playback_eligible: bool = False,
        auto_enqueue_playback: bool = False,
        source_path: str = "",
        source_generation: int = 0,
        source_byte_offset: int = -1,
        turn_id: str = "",
    ) -> Optional[dict[str, Any]]:
        row, _ = self._upsert_message_in_tx(
            conn,
            id=id,
            session_id=session_id,
            role=role,
            markdown_text=markdown_text,
            speech_text=speech_text,
            source_message_id=source_message_id,
            created_at=created_at,
            read_at=read_at,
            listened_at=listened_at,
            playback_offset_sec=playback_offset_sec,
            audio_path=audio_path,
            ignore_duplicate=ignore_duplicate,
            content_version=content_version,
            is_authoritative=is_authoritative,
            playback_eligible=playback_eligible,
            auto_enqueue_playback=auto_enqueue_playback,
            source_path=source_path,
            source_generation=source_generation,
            source_byte_offset=source_byte_offset,
            turn_id=turn_id,
        )
        return row

    def append_message(
        self,
        *,
        id: Optional[str] = None,
        session_id: str,
        role: str,
        markdown_text: str,
        speech_text: str = "",
        source_message_id: str = "",
        created_at: Optional[str] = None,
        read_at: Optional[str] = None,
        listened_at: Optional[str] = None,
        playback_offset_sec: float = 0.0,
        audio_path: str = "",
        ignore_duplicate: bool = False,
        content_version: int = 1,
        is_authoritative: bool = False,
        playback_eligible: bool = False,
        auto_enqueue_playback: bool = False,
        source_path: str = "",
        source_generation: int = 0,
        source_byte_offset: int = -1,
        turn_id: str = "",
    ) -> Optional[dict[str, Any]]:
        with self.transaction() as conn:
            return self._insert_message_in_tx(
                conn,
                id=id,
                session_id=session_id,
                role=role,
                markdown_text=markdown_text,
                speech_text=speech_text,
                source_message_id=source_message_id,
                created_at=created_at,
                read_at=read_at,
                listened_at=listened_at,
                playback_offset_sec=playback_offset_sec,
                audio_path=audio_path,
                ignore_duplicate=ignore_duplicate,
                content_version=content_version,
                is_authoritative=is_authoritative,
                playback_eligible=playback_eligible,
                auto_enqueue_playback=auto_enqueue_playback,
                source_path=source_path,
                source_generation=source_generation,
                source_byte_offset=source_byte_offset,
                turn_id=turn_id,
            )

    def get_message(self, message_id: str) -> Optional[dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._row_to_message(row) if row is not None else None

    def count_messages(self, session_id: str) -> int:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def list_messages(
        self,
        session_id: str,
        *,
        limit: int = 50,
        before_seq: Optional[int] = None,
        after_seq: Optional[int] = None,
        latest: bool = False,
    ) -> list[dict[str, Any]]:
        """Return bounded paginated messages for ``session_id`` in ascending ``seq`` order.

        - If ``after_seq`` is set, returns up to ``limit`` messages with ``seq > after_seq`` (oldest first).
        - If ``before_seq`` is set (or ``latest=True``), returns the most recent ``limit``
          messages before ``before_seq`` (or at the tail), ordered ascending by ``seq``.
        - Otherwise returns the first ``limit`` messages ordered ascending by ``seq``.
        """
        lim = max(1, int(limit))
        with self.connection() as conn:
            if after_seq is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE session_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (session_id, int(after_seq), lim),
                ).fetchall()
                return [self._row_to_message(r) for r in rows]

            if before_seq is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE session_id = ? AND seq < ?
                    ORDER BY seq DESC
                    LIMIT ?
                    """,
                    (session_id, int(before_seq), lim),
                ).fetchall()
                return [self._row_to_message(r) for r in reversed(rows)]

            if latest:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE session_id = ?
                    ORDER BY seq DESC
                    LIMIT ?
                    """,
                    (session_id, lim),
                ).fetchall()
                return [self._row_to_message(r) for r in reversed(rows)]

            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE session_id = ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (session_id, lim),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def mark_message_read(
        self,
        message_id: str,
        *,
        read_at: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Mark visual read state without altering listening or playback state."""
        ts = read_at if read_at is not None else utc_now_iso()
        with self.transaction() as conn:
            conn.execute("UPDATE messages SET read_at = ? WHERE id = ?", (ts, message_id))
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._row_to_message(row) if row is not None else None

    def mark_message_listened(
        self,
        message_id: str,
        *,
        listened_at: Optional[str] = None,
        offset_sec: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Mark audio listened state without altering visual ``read_at``."""
        ts = listened_at if listened_at is not None else utc_now_iso()
        now = utc_now_iso()
        with self.transaction() as conn:
            if offset_sec is not None:
                conn.execute(
                    "UPDATE messages SET listened_at = ?, playback_offset_sec = ? WHERE id = ?",
                    (ts, float(offset_sec), message_id),
                )
                conn.execute(
                    "UPDATE playback_queue SET offset_sec = ?, updated_at = ? WHERE message_id = ?",
                    (float(offset_sec), now, message_id),
                )
            else:
                conn.execute(
                    "UPDATE messages SET listened_at = ? WHERE id = ?",
                    (ts, message_id),
                )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._row_to_message(row) if row is not None else None

    # ------------------------------------------------------------------
    # Live Bindings
    # ------------------------------------------------------------------

    def upsert_live_binding(
        self,
        *,
        session_id: str,
        pane_id: str = "",
        history_key: str = "",
        project: str = "",
        binding_source: str = "",
        state: str = "unresolved",
        verified_at: Optional[str] = None,
    ) -> dict[str, Any]:
        if state not in VALID_BINDING_STATES:
            raise ValueError(f"Invalid binding state: {state!r}")
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO live_bindings (
                    session_id, pane_id, history_key, project,
                    binding_source, state, verified_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    pane_id = excluded.pane_id,
                    history_key = excluded.history_key,
                    project = excluded.project,
                    binding_source = excluded.binding_source,
                    state = excluded.state,
                    verified_at = excluded.verified_at,
                    updated_at = excluded.updated_at
                """,
                (session_id, pane_id, history_key, project, binding_source, state, verified_at, now),
            )
            row = conn.execute(
                "SELECT * FROM live_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_live_binding(self, session_id: str) -> Optional[dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM live_bindings WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def delete_live_binding(self, session_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM live_bindings WHERE session_id = ?", (session_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Source Cursors & Atomic Ingestion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_cursor(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["generation"] = int(d.get("generation") or 1)
        d["file_id"] = str(d.get("file_id") or "")
        d["prefix_sha256"] = str(d.get("prefix_sha256") or "")
        d["tail_sha256"] = str(d.get("tail_sha256") or "")
        raw_state = d.get("parser_state_json") or "{}"
        d["parser_state_json"] = raw_state
        try:
            parsed = json.loads(raw_state)
            d["parser_state"] = parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            d["parser_state"] = {}
        return d

    def get_source_cursor(self, source_path: str) -> Optional[dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM source_cursors WHERE source_path = ?",
                (source_path,),
            ).fetchone()
            return self._row_to_cursor(row) if row is not None else None

    def _upsert_source_cursor_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        source_path: str,
        session_id: Optional[str],
        provider: str,
        byte_offset: int,
        file_size: int,
        mtime_ns: int,
        last_source_id: str = "",
        generation: int = 1,
        file_id: str = "",
        prefix_sha256: str = "",
        tail_sha256: str = "",
        parser_state_json: Optional[str] = None,
        parser_state: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider!r}")
        now = utc_now_iso()
        state_json = (
            parser_state_json
            if parser_state_json is not None
            else json.dumps(parser_state or {}, sort_keys=True)
        )
        conn.execute(
            """
            INSERT INTO source_cursors (
                source_path, session_id, provider, byte_offset,
                file_size, mtime_ns, last_source_id, updated_at,
                generation, file_id, prefix_sha256, tail_sha256, parser_state_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                session_id = excluded.session_id,
                provider = excluded.provider,
                byte_offset = excluded.byte_offset,
                file_size = excluded.file_size,
                mtime_ns = excluded.mtime_ns,
                last_source_id = excluded.last_source_id,
                updated_at = excluded.updated_at,
                generation = excluded.generation,
                file_id = excluded.file_id,
                prefix_sha256 = excluded.prefix_sha256,
                tail_sha256 = excluded.tail_sha256,
                parser_state_json = excluded.parser_state_json
            """,
            (
                source_path,
                session_id,
                provider,
                int(byte_offset),
                int(file_size),
                int(mtime_ns),
                last_source_id,
                now,
                max(1, int(generation)),
                file_id,
                prefix_sha256,
                tail_sha256,
                state_json,
            ),
        )
        row = conn.execute(
            "SELECT * FROM source_cursors WHERE source_path = ?",
            (source_path,),
        ).fetchone()
        assert row is not None
        return self._row_to_cursor(row)

    def upsert_source_cursor(
        self,
        *,
        source_path: str,
        session_id: Optional[str] = None,
        provider: str,
        byte_offset: int = 0,
        file_size: int = 0,
        mtime_ns: int = 0,
        last_source_id: str = "",
        generation: int = 1,
        file_id: str = "",
        prefix_sha256: str = "",
        tail_sha256: str = "",
        parser_state_json: Optional[str] = None,
        parser_state: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        with self.transaction() as conn:
            return self._upsert_source_cursor_in_tx(
                conn,
                source_path=source_path,
                session_id=session_id,
                provider=provider,
                byte_offset=byte_offset,
                file_size=file_size,
                mtime_ns=mtime_ns,
                last_source_id=last_source_id,
                generation=generation,
                file_id=file_id,
                prefix_sha256=prefix_sha256,
                tail_sha256=tail_sha256,
                parser_state_json=parser_state_json,
                parser_state=parser_state,
            )

    def _reconcile_message_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        session_id: str,
        message_id: str = "",
        provisional_source_message_id: str = "",
        canonical_source_message_id: str,
        markdown_text: str = "",
        speech_text: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Upgrade a provisional assistant message row in-place to its canonical source_message_id."""
        if not canonical_source_message_id:
            return None

        prov_row: Optional[sqlite3.Row] = None
        if message_id:
            prov_row = conn.execute(
                "SELECT * FROM messages WHERE id = ? AND session_id = ? AND role = 'assistant'",
                (message_id, session_id),
            ).fetchone()
        if prov_row is None and provisional_source_message_id:
            prov_row = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? AND role = 'assistant' AND source_message_id = ?",
                (session_id, provisional_source_message_id),
            ).fetchone()

        canon_row = conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND role = 'assistant' AND source_message_id = ?",
            (session_id, canonical_source_message_id),
        ).fetchone()

        new_md = markdown_text.strip() if markdown_text else ""

        if prov_row is None:
            if canon_row is not None:
                if new_md and new_md != canon_row["markdown_text"] and len(new_md) >= len(canon_row["markdown_text"]):
                    new_sp = speech_text if speech_text is not None else canon_row["speech_text"]
                    conn.execute(
                        "UPDATE messages SET markdown_text = ?, speech_text = ? WHERE id = ?",
                        (new_md, new_sp, canon_row["id"]),
                    )
                    canon_row = conn.execute("SELECT * FROM messages WHERE id = ?", (canon_row["id"],)).fetchone()
                return self._row_to_message(canon_row) if canon_row is not None else None
            return None

        if canon_row is not None and canon_row["id"] != prov_row["id"]:
            # Canonical row already exists; update its text if needed and remove the duplicate provisional row.
            if new_md and new_md != canon_row["markdown_text"] and len(new_md) >= len(canon_row["markdown_text"]):
                new_sp = speech_text if speech_text is not None else canon_row["speech_text"]
                conn.execute(
                    "UPDATE messages SET markdown_text = ?, speech_text = ? WHERE id = ?",
                    (new_md, new_sp, canon_row["id"]),
                )
            conn.execute("DELETE FROM messages WHERE id = ?", (prov_row["id"],))
            updated = conn.execute("SELECT * FROM messages WHERE id = ?", (canon_row["id"],)).fetchone()
            return self._row_to_message(updated) if updated is not None else None

        # Upgrade provisional row in-place.
        should_update_text = bool(new_md and new_md != prov_row["markdown_text"])
        if should_update_text:
            new_sp = speech_text if speech_text is not None else prov_row["speech_text"]
            conn.execute(
                """
                UPDATE messages
                SET source_message_id = ?, markdown_text = ?, speech_text = ?
                WHERE id = ?
                """,
                (canonical_source_message_id, new_md, new_sp, prov_row["id"]),
            )
        else:
            conn.execute(
                "UPDATE messages SET source_message_id = ? WHERE id = ?",
                (canonical_source_message_id, prov_row["id"]),
            )
        updated = conn.execute("SELECT * FROM messages WHERE id = ?", (prov_row["id"],)).fetchone()
        return self._row_to_message(updated) if updated is not None else None

    def _ingest_messages_and_advance_cursor_core(
        self,
        *,
        source_path: str,
        session_id: Optional[str],
        provider: str,
        messages: list[dict[str, Any]],
        byte_offset: int,
        file_size: int,
        mtime_ns: int,
        last_source_id: str = "",
        generation: int = 1,
        file_id: str = "",
        prefix_sha256: str = "",
        tail_sha256: str = "",
        parser_state_json: Optional[str] = None,
        parser_state: Optional[dict[str, Any]] = None,
        reconciliations: Optional[list[dict[str, Any]]] = None,
        expected_generation: Optional[int] = None,
        expected_byte_offset: Optional[int] = None,
        was_replaced: bool = False,
        auto_enqueue_playback: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Atomically reconcile/insert messages and advance ``source_cursors`` with generation guard."""
        inserted: list[dict[str, Any]] = []
        reconciled: list[dict[str, Any]] = []
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT byte_offset, generation FROM source_cursors WHERE source_path = ?",
                (source_path,),
            ).fetchone()
            if existing is not None:
                committed_gen = int(existing["generation"] or 1)
                committed_offset = int(existing["byte_offset"] or 0)
                if expected_generation is not None:
                    if int(expected_generation) < committed_gen:
                        return [], [], True
                    if int(expected_generation) == committed_gen and not was_replaced:
                        if (
                            expected_byte_offset is not None
                            and int(expected_byte_offset) < committed_offset
                        ) or int(byte_offset) < committed_offset:
                            return [], [], True
                elif not was_replaced:
                    if (
                        expected_byte_offset is not None
                        and int(expected_byte_offset) < committed_offset
                    ) or int(byte_offset) < committed_offset:
                        return [], [], True

            if session_id is not None and reconciliations:
                for rec in reconciliations:
                    rec_row = self._reconcile_message_in_tx(
                        conn,
                        session_id=session_id,
                        message_id=str(rec.get("message_id") or ""),
                        provisional_source_message_id=str(rec.get("provisional_source_message_id") or ""),
                        canonical_source_message_id=str(rec.get("canonical_source_message_id") or ""),
                        markdown_text=str(rec.get("markdown_text") or ""),
                        speech_text=rec.get("speech_text"),
                    )
                    if rec_row is not None:
                        reconciled.append(rec_row)

            inserted_by_src_id: dict[str, dict[str, Any]] = {}
            if session_id is not None:
                for msg in messages:
                    src_msg_id = msg.get("source_message_id", "")
                    msg_auto_enqueue = bool(
                        msg.get("auto_enqueue_playback", auto_enqueue_playback)
                    )
                    row, action = self._upsert_message_in_tx(
                        conn,
                        id=msg.get("id"),
                        session_id=session_id,
                        role=msg["role"],
                        markdown_text=msg["markdown_text"],
                        speech_text=msg.get("speech_text", ""),
                        source_message_id=src_msg_id,
                        created_at=msg.get("created_at"),
                        read_at=msg.get("read_at"),
                        listened_at=msg.get("listened_at"),
                        playback_offset_sec=msg.get("playback_offset_sec", 0.0),
                        audio_path=msg.get("audio_path", ""),
                        ignore_duplicate=bool(src_msg_id),
                        content_version=int(msg.get("content_version", 1)),
                        is_authoritative=bool(msg.get("is_authoritative", False)),
                        playback_eligible=bool(msg.get("playback_eligible", False)),
                        auto_enqueue_playback=msg_auto_enqueue,
                        source_path=str(msg.get("source_path") or source_path or ""),
                        source_generation=int(
                            msg.get("source_generation")
                            if msg.get("source_generation") is not None
                            else generation
                        ),
                        source_byte_offset=int(
                            msg.get("source_byte_offset")
                            if msg.get("source_byte_offset") is not None
                            else -1
                        ),
                        turn_id=str(msg.get("turn_id") or ""),
                    )
                    if row is not None:
                        if src_msg_id:
                            inserted_by_src_id[src_msg_id] = row
                        if action == "inserted":
                            inserted.append(row)
                        elif action == "reconciled":
                            reconciled.append(row)

            # Populate pending_provisional.message_id atomically if a provisional message was persisted.
            effective_state = dict(parser_state) if parser_state is not None else None
            if effective_state is not None:
                pending_prov = effective_state.get("pending_provisional")
                if isinstance(pending_prov, dict):
                    prov_src_id = str(pending_prov.get("source_message_id") or "")
                    if prov_src_id and prov_src_id in inserted_by_src_id:
                        pending_prov = dict(pending_prov)
                        pending_prov["message_id"] = inserted_by_src_id[prov_src_id]["id"]
                        effective_state["pending_provisional"] = pending_prov

            self._upsert_source_cursor_in_tx(
                conn,
                source_path=source_path,
                session_id=session_id,
                provider=provider,
                byte_offset=byte_offset,
                file_size=file_size,
                mtime_ns=mtime_ns,
                last_source_id=last_source_id,
                generation=generation,
                file_id=file_id,
                prefix_sha256=prefix_sha256,
                tail_sha256=tail_sha256,
                parser_state_json=parser_state_json if effective_state is None else None,
                parser_state=effective_state,
            )
            if session_id is not None:
                conn.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (utc_now_iso(), session_id),
                )
        return inserted, reconciled, False

    def ingest_messages_and_advance_cursor_with_reconciliation(
        self,
        *,
        source_path: str,
        session_id: Optional[str],
        provider: str,
        messages: list[dict[str, Any]],
        byte_offset: int,
        file_size: int,
        mtime_ns: int,
        last_source_id: str = "",
        generation: int = 1,
        file_id: str = "",
        prefix_sha256: str = "",
        tail_sha256: str = "",
        parser_state_json: Optional[str] = None,
        parser_state: Optional[dict[str, Any]] = None,
        reconciliations: Optional[list[dict[str, Any]]] = None,
        expected_generation: Optional[int] = None,
        expected_byte_offset: Optional[int] = None,
        was_replaced: bool = False,
        auto_enqueue_playback: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Atomically reconcile/insert messages and return ``(inserted, reconciled, stale_skipped)``."""
        return self._ingest_messages_and_advance_cursor_core(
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
            parser_state_json=parser_state_json,
            parser_state=parser_state,
            reconciliations=reconciliations,
            expected_generation=expected_generation,
            expected_byte_offset=expected_byte_offset,
            was_replaced=was_replaced,
            auto_enqueue_playback=auto_enqueue_playback,
        )

    def ingest_messages_and_advance_cursor_with_status(
        self,
        *,
        source_path: str,
        session_id: Optional[str],
        provider: str,
        messages: list[dict[str, Any]],
        byte_offset: int,
        file_size: int,
        mtime_ns: int,
        last_source_id: str = "",
        generation: int = 1,
        file_id: str = "",
        prefix_sha256: str = "",
        tail_sha256: str = "",
        parser_state_json: Optional[str] = None,
        parser_state: Optional[dict[str, Any]] = None,
        reconciliations: Optional[list[dict[str, Any]]] = None,
        expected_generation: Optional[int] = None,
        expected_byte_offset: Optional[int] = None,
        was_replaced: bool = False,
        auto_enqueue_playback: bool = False,
        reconciled_out: Optional[list[dict[str, Any]]] = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Atomically reconcile/insert messages and advance ``source_cursors`` with generation guard."""
        inserted, reconciled, stale_skipped = self._ingest_messages_and_advance_cursor_core(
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
            parser_state_json=parser_state_json,
            parser_state=parser_state,
            reconciliations=reconciliations,
            expected_generation=expected_generation,
            expected_byte_offset=expected_byte_offset,
            was_replaced=was_replaced,
            auto_enqueue_playback=auto_enqueue_playback,
        )
        if reconciled_out is not None:
            reconciled_out.extend(reconciled)
        return inserted, stale_skipped

    def ingest_messages_and_advance_cursor(
        self,
        *,
        source_path: str,
        session_id: Optional[str],
        provider: str,
        messages: list[dict[str, Any]],
        byte_offset: int,
        file_size: int,
        mtime_ns: int,
        last_source_id: str = "",
        generation: int = 1,
        file_id: str = "",
        prefix_sha256: str = "",
        tail_sha256: str = "",
        parser_state_json: Optional[str] = None,
        parser_state: Optional[dict[str, Any]] = None,
        reconciliations: Optional[list[dict[str, Any]]] = None,
        expected_generation: Optional[int] = None,
        expected_byte_offset: Optional[int] = None,
        was_replaced: bool = False,
        auto_enqueue_playback: bool = False,
        reconciled_out: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """Atomically insert/reconcile ingested messages and advance ``source_cursors`` in one transaction."""
        inserted, _ = self.ingest_messages_and_advance_cursor_with_status(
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
            parser_state_json=parser_state_json,
            parser_state=parser_state,
            reconciliations=reconciliations,
            expected_generation=expected_generation,
            expected_byte_offset=expected_byte_offset,
            was_replaced=was_replaced,
            auto_enqueue_playback=auto_enqueue_playback,
            reconciled_out=reconciled_out,
        )
        return inserted

    # ------------------------------------------------------------------
    # Outbox
    # ------------------------------------------------------------------

    def create_outbox_item(
        self,
        *,
        request_id: str,
        session_id: str,
        pane_id: str = "",
        prompt_text: str,
        status: str = "draft",
        lpm_queue_id: str = "",
        error_text: str = "",
        expected_provider: str = "",
        expected_external_session_id: str = "",
        originating_message_id: str = "",
        binding_generation: str = "",
        input_method: str = "text",
        cursor_offset_before: int = 0,
        cursor_generation_before: int = 1,
        submitted_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """Idempotently create an outbox item; reject conflicting ``request_id`` reuse."""
        if not request_id:
            raise ValueError("request_id must not be empty")
        if status not in VALID_OUTBOX_STATUSES:
            raise ValueError(f"Invalid outbox status: {status!r}")
        if input_method not in VALID_INPUT_METHODS:
            raise ValueError(f"Invalid input_method: {input_method!r}")
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM outbox WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["session_id"] == session_id
                    and existing["pane_id"] == pane_id
                    and existing["prompt_text"] == prompt_text
                    and existing["expected_provider"] == expected_provider
                    and existing["expected_external_session_id"] == expected_external_session_id
                ):
                    return dict(existing)
                raise ValueError(
                    f"Conflicting reuse of outbox request_id {request_id!r} for session {session_id!r}"
                )
            conn.execute(
                """
                INSERT INTO outbox (
                    request_id, session_id, expected_provider, expected_external_session_id,
                    originating_message_id, pane_id, binding_generation, prompt_text,
                    input_method, status, lpm_queue_id, error_text, cursor_offset_before,
                    cursor_generation_before, confirmed_source_message_id,
                    created_at, updated_at, submitted_at, confirmed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, NULL)
                """,
                (
                    request_id,
                    session_id,
                    expected_provider,
                    expected_external_session_id,
                    originating_message_id,
                    pane_id,
                    binding_generation,
                    prompt_text,
                    input_method,
                    status,
                    lpm_queue_id,
                    error_text,
                    int(cursor_offset_before),
                    int(cursor_generation_before),
                    now,
                    now,
                    submitted_at,
                ),
            )
            row = conn.execute("SELECT * FROM outbox WHERE request_id = ?", (request_id,)).fetchone()
            assert row is not None
            return dict(row)

    def get_outbox_item(self, request_id: str) -> Optional[dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM outbox WHERE request_id = ?", (request_id,)).fetchone()
            return dict(row) if row is not None else None

    def claim_outbox_for_submission(
        self,
        request_id: str,
        *,
        pane_id: str = "",
        binding_generation: str = "",
        cursor_offset_before: Optional[int] = None,
        cursor_generation_before: Optional[int] = None,
        submitted_at: Optional[str] = None,
    ) -> tuple[bool, Optional[dict[str, Any]]]:
        """Atomically CAS ``draft -> submitting`` inside ``BEGIN IMMEDIATE``."""
        now = utc_now_iso()
        claim_ts = submitted_at or now
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE outbox
                SET status = 'submitting',
                    pane_id = CASE WHEN ? != '' THEN ? ELSE pane_id END,
                    binding_generation = CASE WHEN ? != '' THEN ? ELSE binding_generation END,
                    cursor_offset_before = COALESCE(?, cursor_offset_before),
                    cursor_generation_before = COALESCE(?, cursor_generation_before),
                    submitted_at = ?,
                    updated_at = ?
                WHERE request_id = ? AND status = 'draft'
                """,
                (
                    pane_id,
                    pane_id,
                    binding_generation,
                    binding_generation,
                    int(cursor_offset_before) if cursor_offset_before is not None else None,
                    int(cursor_generation_before) if cursor_generation_before is not None else None,
                    claim_ts,
                    now,
                    request_id,
                ),
            )
            row = conn.execute("SELECT * FROM outbox WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                return False, None
            return (cur.rowcount == 1), dict(row)

    def _transition_outbox_status_in_tx(
        self,
        conn: sqlite3.Connection,
        request_id: str,
        new_status: str,
        *,
        lpm_queue_id: Optional[str] = None,
        error_text: Optional[str] = None,
        confirmed_at: Optional[str] = None,
        confirmed_source_message_id: Optional[str] = None,
        pane_id: Optional[str] = None,
        binding_generation: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if new_status not in VALID_OUTBOX_STATUSES:
            raise ValueError(f"Invalid outbox status: {new_status!r}")
        existing = conn.execute("SELECT * FROM outbox WHERE request_id = ?", (request_id,)).fetchone()
        if existing is None:
            return None
        current_status = str(existing["status"])
        if current_status != new_status:
            allowed = _OUTBOX_TRANSITIONS.get(current_status, ())
            if new_status not in allowed:
                raise ValueError(
                    f"Invalid outbox status transition for {request_id!r}: {current_status!r} -> {new_status!r}"
                )
        elif current_status in ("confirmed", "failed"):
            return dict(existing)

        now = utc_now_iso()
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [new_status, now]
        if lpm_queue_id is not None:
            sets.append("lpm_queue_id = ?")
            params.append(lpm_queue_id)
        if error_text is not None:
            sets.append("error_text = ?")
            params.append(error_text)
        if confirmed_source_message_id is not None:
            sets.append("confirmed_source_message_id = ?")
            params.append(confirmed_source_message_id)
        if pane_id is not None:
            sets.append("pane_id = ?")
            params.append(pane_id)
        if binding_generation is not None:
            sets.append("binding_generation = ?")
            params.append(binding_generation)
        if confirmed_at is not None:
            sets.append("confirmed_at = ?")
            params.append(confirmed_at)
        elif new_status == "confirmed":
            sets.append("confirmed_at = COALESCE(confirmed_at, ?)")
            params.append(now)
        params.append(request_id)
        conn.execute(f"UPDATE outbox SET {', '.join(sets)} WHERE request_id = ?", params)
        row = conn.execute("SELECT * FROM outbox WHERE request_id = ?", (request_id,)).fetchone()
        return dict(row) if row is not None else None

    def transition_outbox_status(
        self,
        request_id: str,
        new_status: str,
        *,
        lpm_queue_id: Optional[str] = None,
        error_text: Optional[str] = None,
        confirmed_at: Optional[str] = None,
        confirmed_source_message_id: Optional[str] = None,
        pane_id: Optional[str] = None,
        binding_generation: Optional[str] = None,
    ) -> dict[str, Any]:
        """Enforce valid outbox state transitions atomically."""
        with self.transaction() as conn:
            updated = self._transition_outbox_status_in_tx(
                conn,
                request_id,
                new_status,
                lpm_queue_id=lpm_queue_id,
                error_text=error_text,
                confirmed_at=confirmed_at,
                confirmed_source_message_id=confirmed_source_message_id,
                pane_id=pane_id,
                binding_generation=binding_generation,
            )
            if updated is None:
                raise ValueError(f"Outbox item not found: {request_id!r}")
            return updated

    def update_outbox_status(
        self,
        request_id: str,
        *,
        status: str,
        lpm_queue_id: Optional[str] = None,
        error_text: Optional[str] = None,
        confirmed_at: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self.transaction() as conn:
            return self._transition_outbox_status_in_tx(
                conn,
                request_id,
                status,
                lpm_queue_id=lpm_queue_id,
                error_text=error_text,
                confirmed_at=confirmed_at,
            )

    def list_outbox(
        self,
        session_id: Optional[str] = None,
        *,
        status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM outbox {where} ORDER BY created_at ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def list_outbox_by_session(
        self,
        session_id: str,
        statuses: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        if statuses is not None:
            if not statuses:
                return []
            for st in statuses:
                if st not in VALID_OUTBOX_STATUSES:
                    raise ValueError(f"Invalid outbox status: {st!r}")
            placeholders = ", ".join("?" for _ in statuses)
            sql = (
                f"SELECT * FROM outbox WHERE session_id = ? AND status IN ({placeholders}) "
                "ORDER BY created_at ASC"
            )
            params: list[Any] = [session_id, *statuses]
        else:
            sql = "SELECT * FROM outbox WHERE session_id = ? ORDER BY created_at ASC"
            params = [session_id]
        with self.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Playback Queue
    # ------------------------------------------------------------------

    def _enqueue_playback_in_tx(
        self,
        conn: sqlite3.Connection,
        message_id: str,
        *,
        position: Optional[int] = None,
        state: str = "queued",
        segment_index: int = 0,
        offset_sec: float = 0.0,
        mode: str = "full",
        manual: bool = False,
        content_version: Optional[int] = None,
    ) -> dict[str, Any]:
        if state not in VALID_PLAYBACK_STATES:
            raise ValueError(f"Invalid playback state: {state!r}")
        now = utc_now_iso()

        resolved_cv = content_version
        if resolved_cv is None:
            msg_row = conn.execute(
                "SELECT content_version FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            resolved_cv = int(msg_row["content_version"] or 1) if msg_row is not None else 1

        existing = conn.execute(
            "SELECT * FROM playback_queue WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if existing is not None:
            if not manual:
                return dict(existing)
            pos = position
            if pos is None:
                row = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 AS next_pos FROM playback_queue").fetchone()
                pos = int(row["next_pos"])
            conn.execute(
                """
                UPDATE playback_queue
                SET position = ?,
                    state = 'queued',
                    segment_index = 0,
                    offset_sec = 0.0,
                    content_version = ?,
                    mode = ?,
                    is_manual = 1,
                    play_count = play_count + 1,
                    interrupted_from_state = '',
                    error_text = '',
                    updated_at = ?
                WHERE message_id = ?
                """,
                (int(pos), int(resolved_cv), mode, now, message_id),
            )
            conn.execute(
                "UPDATE messages SET playback_offset_sec = 0.0 WHERE id = ?",
                (message_id,),
            )
        else:
            pos = position
            if pos is None:
                row = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 AS next_pos FROM playback_queue").fetchone()
                pos = int(row["next_pos"])
            conn.execute(
                """
                INSERT INTO playback_queue (
                    message_id, position, state, segment_index, offset_sec, updated_at,
                    content_version, mode, total_segments, play_count,
                    interrupted_from_state, error_text, is_manual
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '', '', ?)
                """,
                (
                    message_id,
                    int(pos),
                    state,
                    int(segment_index),
                    float(offset_sec),
                    now,
                    int(resolved_cv),
                    mode,
                    1 if manual else 0,
                    1 if manual else 0,
                ),
            )
            conn.execute(
                "UPDATE messages SET playback_offset_sec = ? WHERE id = ?",
                (float(offset_sec), message_id),
            )

        out = conn.execute(
            "SELECT * FROM playback_queue WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        assert out is not None
        return dict(out)

    def enqueue_playback(
        self,
        message_id: str,
        *,
        position: Optional[int] = None,
        state: str = "queued",
        segment_index: int = 0,
        offset_sec: float = 0.0,
        mode: str = "full",
        manual: bool = False,
        content_version: Optional[int] = None,
    ) -> dict[str, Any]:
        with self.transaction() as conn:
            return self._enqueue_playback_in_tx(
                conn,
                message_id,
                position=position,
                state=state,
                segment_index=segment_index,
                offset_sec=offset_sec,
                mode=mode,
                manual=manual,
                content_version=content_version,
            )

    def get_playback_item(self, message_id: str) -> Optional[dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM playback_queue WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_playback_queue(
        self,
        *,
        states: Optional[tuple[str, ...]] = None,
    ) -> list[dict[str, Any]]:
        if states:
            placeholders = ", ".join("?" for _ in states)
            sql = f"SELECT * FROM playback_queue WHERE state IN ({placeholders}) ORDER BY position ASC, id ASC"
            params: list[Any] = list(states)
        else:
            sql = "SELECT * FROM playback_queue ORDER BY position ASC, id ASC"
            params = []
        with self.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def update_playback_progress(
        self,
        message_id: str,
        *,
        offset_sec: float,
        segment_index: Optional[int] = None,
        state: Optional[str] = None,
        listened_at: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Update authoritative ``playback_queue`` progress and mirror ``offset_sec`` to ``messages``."""
        if state is not None and state not in VALID_PLAYBACK_STATES:
            raise ValueError(f"Invalid playback state: {state!r}")
        now = utc_now_iso()
        with self.transaction() as conn:
            sets = ["offset_sec = ?", "updated_at = ?"]
            params: list[Any] = [float(offset_sec), now]
            if segment_index is not None:
                sets.append("segment_index = ?")
                params.append(int(segment_index))
            if state is not None:
                sets.append("state = ?")
                params.append(state)
            params.append(message_id)
            conn.execute(
                f"UPDATE playback_queue SET {', '.join(sets)} WHERE message_id = ?",
                params,
            )
            if listened_at is not None:
                conn.execute(
                    "UPDATE messages SET playback_offset_sec = ?, listened_at = ? WHERE id = ?",
                    (float(offset_sec), listened_at, message_id),
                )
            else:
                conn.execute(
                    "UPDATE messages SET playback_offset_sec = ? WHERE id = ?",
                    (float(offset_sec), message_id),
                )
            row = conn.execute(
                "SELECT * FROM playback_queue WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def remove_from_playback_queue(self, message_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM playback_queue WHERE message_id = ?", (message_id,))
            return cur.rowcount > 0

    def apply_playback_ack(
        self,
        message_id: str,
        event: str,
        *,
        segment_index: Optional[int] = None,
        offset_sec: Optional[float] = None,
        error_text: str = "",
    ) -> Optional[dict[str, Any]]:
        """Apply idempotent client playback acknowledgement.

        Only ``answer_completed`` sets ``messages.listened_at``.
        """
        if event not in VALID_ACK_EVENTS:
            raise ValueError(f"Invalid playback ack event: {event!r}")
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM playback_queue WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if existing is None:
                return None

            sets = ["updated_at = ?"]
            params: list[Any] = [now]

            if segment_index is not None:
                sets.append("segment_index = ?")
                params.append(int(segment_index))
            if offset_sec is not None:
                sets.append("offset_sec = ?")
                params.append(float(offset_sec))

            if event == "started":
                sets.extend(["state = 'playing'", "interrupted_from_state = ''", "error_text = ''"])
            elif event == "paused":
                sets.append("state = 'paused'")
            elif event == "answer_completed":
                sets.extend(["state = 'completed'", "interrupted_from_state = ''"])
            elif event == "interrupted":
                if existing["state"] != "paused":
                    sets.append("interrupted_from_state = ?")
                    params.append(str(existing["state"]))
                sets.append("state = 'paused'")
            elif event == "failed":
                sets.extend(["state = 'paused'", "error_text = ?"])
                params.append(error_text)

            params.append(message_id)
            conn.execute(
                f"UPDATE playback_queue SET {', '.join(sets)} WHERE message_id = ?",
                params,
            )

            if event == "answer_completed":
                if offset_sec is not None:
                    conn.execute(
                        "UPDATE messages SET listened_at = COALESCE(listened_at, ?), playback_offset_sec = ? WHERE id = ?",
                        (now, float(offset_sec), message_id),
                    )
                else:
                    conn.execute(
                        "UPDATE messages SET listened_at = COALESCE(listened_at, ?) WHERE id = ?",
                        (now, message_id),
                    )
            elif offset_sec is not None:
                conn.execute(
                    "UPDATE messages SET playback_offset_sec = ? WHERE id = ?",
                    (float(offset_sec), message_id),
                )

            row = conn.execute(
                "SELECT * FROM playback_queue WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def _row_to_segment(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_code"] = bool(d.get("is_code", 0))
        return d

    def upsert_playback_segment(
        self,
        *,
        message_id: str,
        content_version: int,
        mode: str = "full",
        segment_index: int,
        segment_text: str,
        is_code: bool = False,
        audio_path: str = "",
        duration_sec: float = 0.0,
        status: str = "pending",
    ) -> dict[str, Any]:
        if status not in VALID_SEGMENT_STATUSES:
            raise ValueError(f"Invalid segment status: {status!r}")
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO playback_segments (
                    message_id, content_version, mode, segment_index,
                    segment_text, is_code, audio_path, duration_sec, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id, content_version, mode, segment_index) DO UPDATE SET
                    segment_text = excluded.segment_text,
                    is_code = excluded.is_code,
                    audio_path = excluded.audio_path,
                    duration_sec = excluded.duration_sec,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    message_id,
                    int(content_version),
                    mode,
                    int(segment_index),
                    segment_text,
                    1 if is_code else 0,
                    audio_path,
                    float(duration_sec),
                    status,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM playback_segments
                WHERE message_id = ? AND content_version = ? AND mode = ? AND segment_index = ?
                """,
                (message_id, int(content_version), mode, int(segment_index)),
            ).fetchone()
            assert row is not None
            return self._row_to_segment(row)

    def list_playback_segments(
        self,
        message_id: str,
        content_version: Optional[int] = None,
        mode: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses = ["message_id = ?"]
        params: list[Any] = [message_id]
        if content_version is not None:
            clauses.append("content_version = ?")
            params.append(int(content_version))
        if mode is not None:
            clauses.append("mode = ?")
            params.append(mode)
        where = " AND ".join(clauses)
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM playback_segments WHERE {where} ORDER BY content_version ASC, mode ASC, segment_index ASC",
                params,
            ).fetchall()
            return [self._row_to_segment(r) for r in rows]

    def delete_stale_playback_segments(
        self,
        message_id: str,
        current_content_version: int,
    ) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM playback_segments WHERE message_id = ? AND content_version < ?",
                (message_id, int(current_content_version)),
            )
            return cur.rowcount

    def list_protected_audio_paths(self) -> set[str]:
        """Return all non-empty ``audio_path`` values referenced by active playback items."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT ps.audio_path AS audio_path
                FROM playback_segments ps
                JOIN playback_queue pq ON pq.message_id = ps.message_id
                WHERE pq.state NOT IN ('completed', 'skipped')
                  AND ps.audio_path != ''
                UNION
                SELECT m.audio_path AS audio_path
                FROM messages m
                JOIN playback_queue pq ON pq.message_id = m.id
                WHERE pq.state NOT IN ('completed', 'skipped')
                  AND m.audio_path != ''
                """
            ).fetchall()
            return {str(r["audio_path"]) for r in rows if r["audio_path"]}
