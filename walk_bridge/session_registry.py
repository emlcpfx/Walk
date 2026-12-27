"""Verified live session registry for mapping Walk conversations to `lpm` panes."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal, Optional

from .database import WalkDatabase
from .lpm_client import (
    AgyHookBinding,
    CheckpointHint,
    LayoutSnapshot,
    LayoutTabHint,
    LifecycleBinding,
    LiveStatusEntry,
    LpmClient,
    LpmStatusSnapshot,
)
from .models import SessionRecord, backend_to_provider, utc_now_iso

ConnectionState = Literal["live", "working", "waiting", "offline", "unresolved"]
IdentityConfidence = Literal[
    "verified",
    "pane_live_unverified",
    "hint_only",
    "stale",
    "ambiguous",
    "unverifiable",
]

_ACTIVE_STATES = ("live", "working", "waiting")


@dataclass
class SessionBinding:
    """Resolved live-terminal binding state for a Walk conversation."""

    session_id: str
    provider: str
    external_session_id: str
    project: str = ""
    pane_id: str = ""
    history_key: str = ""
    binding_source: str = ""
    verified_at: Optional[str] = None
    state: ConnectionState = "unresolved"
    diagnostic: str = ""
    identity_confidence: IdentityConfidence = "unverifiable"
    agent_status: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_session_identity(session: SessionRecord | dict[str, Any]) -> tuple[str, str, str, str, str, bool]:
    """Return `(session_id, provider, external_session_id, source, cwd, lpm_bound)`."""
    if isinstance(session, SessionRecord):
        provider = session.provider or backend_to_provider(
            session.backend, meta=session.meta, title=session.title
        )
        return (
            session.id,
            provider,
            str(session.external_session_id or "").strip(),
            session.source,
            session.cwd,
            bool(session.meta.get("lpm_bound")),
        )
    meta = session.get("meta") if isinstance(session.get("meta"), dict) else {}
    raw_provider = str(session.get("provider") or "").strip()
    if not raw_provider:
        raw_provider = backend_to_provider(
            str(session.get("backend") or ""),
            meta=meta,
            title=str(session.get("title") or ""),
        )
    return (
        str(session.get("id") or "").strip(),
        raw_provider,
        str(session.get("external_session_id") or "").strip(),
        str(session.get("source") or "bridge").strip(),
        str(session.get("cwd") or "").strip(),
        bool(meta.get("lpm_bound")),
    )


def _checkpoint_sort_key(cp: CheckpointHint, index: int) -> tuple[int, float, str, int]:
    """Order checkpoints by `at` timestamp when available, falling back to file order."""
    at = cp.at
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return (1, float(at), "", index)
    if isinstance(at, str) and at.strip():
        text = at.strip()
        try:
            return (1, float(text), "", index)
        except ValueError:
            pass
        try:
            ts = datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            return (1, ts, "", index)
        except ValueError:
            return (1, 0.0, text, index)
    return (0, 0.0, "", index)


def _latest_checkpoints_by_pane(checkpoints: list[CheckpointHint]) -> dict[str, CheckpointHint]:
    """Return the most recent checkpoint hint per `pane_id`."""
    latest: dict[str, tuple[tuple[int, float, str, int], CheckpointHint]] = {}
    for idx, cp in enumerate(checkpoints):
        if not cp.pane_id:
            continue
        key = _checkpoint_sort_key(cp, idx)
        prev = latest.get(cp.pane_id)
        if prev is None or key >= prev[0]:
            latest[cp.pane_id] = (key, cp)
    return {pane_id: pair[1] for pane_id, pair in latest.items()}


def _map_status_to_connection_state(agent_status: str) -> ConnectionState:
    if agent_status == "working":
        return "working"
    if agent_status == "waiting":
        return "waiting"
    return "live"


class SessionRegistry:
    """Thread-safe registry that verifies live `lpm` terminal identity without guessing."""

    def __init__(
        self,
        db: Optional[WalkDatabase] = None,
        lpm_client: Optional[LpmClient] = None,
    ) -> None:
        self.db = db
        self.lpm = lpm_client or LpmClient()
        self._lock = threading.RLock()
        self._refreshed_once = False
        self._layout = LayoutSnapshot(exists=False, valid=False, error="not refreshed")
        self._status = LpmStatusSnapshot(
            cli_available=False, app_reachable=False, window_ready=False, error="not refreshed"
        )
        self._checkpoints: list[CheckpointHint] = []
        self._agy_bindings: dict[str, AgyHookBinding] = {}
        self._lifecycle_bindings: list[LifecycleBinding] = []
        self._pane_claims: dict[str, set[tuple[str, str]]] = {}
        self._memory_bindings: dict[str, SessionBinding] = {}
        self._diagnostics: dict[str, tuple[IdentityConfidence, str, str]] = {}

        if self.db is not None:
            self.mark_startup_unverified()

    def mark_startup_unverified(self) -> int:
        """Downgrade any persisted live/working/waiting bindings to `offline` on startup.

        Persisted SQLite `live_bindings` NEVER count as verified after process restart
        until freshly verified against live `lpm` state.
        """
        with self._lock:
            self._memory_bindings.clear()
            self._diagnostics.clear()
            if self.db is None:
                return 0
            now = utc_now_iso()
            with self.db.transaction() as conn:
                rows = conn.execute(
                    "SELECT session_id FROM live_bindings WHERE state IN ('live', 'working', 'waiting')"
                ).fetchall()
                cur = conn.execute(
                    """
                    UPDATE live_bindings
                    SET state = 'offline', verified_at = NULL, updated_at = ?
                    WHERE state IN ('live', 'working', 'waiting')
                    """,
                    (now,),
                )
                for row in rows:
                    self._diagnostics[str(row["session_id"])] = (
                        "stale",
                        "Startup reset: persisted binding requires fresh verification.",
                        "unknown",
                    )
                return int(cur.rowcount or 0)

    def _build_pane_claims(
        self,
        layout: LayoutSnapshot,
        status: LpmStatusSnapshot,
        agy_bindings: dict[str, AgyHookBinding],
        checkpoints: list[CheckpointHint],
        lifecycle_bindings: Optional[list[LifecycleBinding]] = None,
    ) -> dict[str, set[tuple[str, str]]]:
        """Index all `(provider, external_session_id)` claims observed per `pane_id`."""
        claims: dict[str, set[tuple[str, str]]] = {}
        for tab in layout.tabs:
            if tab.pane_id and tab.provider and tab.external_session_id:
                claims.setdefault(tab.pane_id, set()).add((tab.provider, tab.external_session_id))
            elif tab.pane_id and tab.action_name:
                norm_action = tab.action_name.strip().lower()
                if norm_action in ("codex", "claude"):
                    claims.setdefault(tab.pane_id, set()).add((norm_action, ""))
        for cid, agy in agy_bindings.items():
            if agy.pane_id:
                claims.setdefault(agy.pane_id, set()).add((agy.provider, cid))
        for lb in lifecycle_bindings or []:
            if lb.active and lb.pane_id and lb.external_session_id:
                claims.setdefault(lb.pane_id, set()).add((lb.provider, lb.external_session_id))
        for pane_id, entries in status.by_pane_id.items():
            for entry in entries:
                prov = entry.provider or ""
                if entry.session_id:
                    claims.setdefault(pane_id, set()).add((prov, entry.session_id))
                if entry.extracted_session_id:
                    claims.setdefault(pane_id, set()).add((prov or "claude", entry.extracted_session_id))
                if not entry.session_id and not entry.extracted_session_id and prov:
                    claims.setdefault(pane_id, set()).add((prov, ""))
        for pane_id, cp in _latest_checkpoints_by_pane(checkpoints).items():
            if cp.external_session_id or cp.provider:
                claims.setdefault(pane_id, set()).add((cp.provider, cp.external_session_id))
        return claims

    def refresh(self) -> None:
        """Refresh layout hints, live `lpm status --json`, checkpoints, and `agy` hook bindings."""
        # Perform potentially blocking CLI/file reads outside the lock? No, serialize refresh
        # under _lock so concurrent refresh() calls produce a consistent snapshot.
        with self._lock:
            layout = self.lpm.read_layout()
            status = self.lpm.read_status()
            checkpoints = self.lpm.read_checkpoints()
            agy_bindings = self.lpm.read_agy_bindings()
            lifecycle_bindings = self.lpm.read_lifecycle_bindings()
            pane_claims = self._build_pane_claims(
                layout, status, agy_bindings, checkpoints, lifecycle_bindings
            )

            self._layout = layout
            self._status = status
            self._checkpoints = checkpoints
            self._agy_bindings = agy_bindings
            self._lifecycle_bindings = lifecycle_bindings
            self._pane_claims = pane_claims
            self._refreshed_once = True

            self.invalidate_stale()

    def _persist_binding(self, binding: SessionBinding) -> None:
        """Persist binding state to SQLite `live_bindings` if session exists in `sessions`."""
        with self._lock:
            if binding.session_id:
                self._memory_bindings[binding.session_id] = binding
                self._diagnostics[binding.session_id] = (
                    binding.identity_confidence,
                    binding.diagnostic,
                    binding.agent_status,
                )
            if self.db is None or not binding.session_id:
                return
            try:
                if self.db.get_session(binding.session_id) is None:
                    return
                self.db.upsert_live_binding(
                    session_id=binding.session_id,
                    pane_id=binding.pane_id,
                    history_key=binding.history_key,
                    project=binding.project,
                    binding_source=binding.binding_source,
                    state=binding.state,
                    verified_at=binding.verified_at,
                )
            except sqlite3.IntegrityError:
                pass

    def invalidate(self, session_id: str, reason: str = "Binding invalidated.") -> Optional[SessionBinding]:
        """Invalidate a session's binding in memory and SQLite."""
        with self._lock:
            existing_db = self.db.get_live_binding(session_id) if self.db is not None else None
            existing_mem = self._memory_bindings.get(session_id)

            project = (existing_mem.project if existing_mem else "") or (
                str(existing_db.get("project") or "") if existing_db else ""
            )
            history_key = (existing_mem.history_key if existing_mem else "") or (
                str(existing_db.get("history_key") or "") if existing_db else ""
            )
            provider = existing_mem.provider if existing_mem else ""
            ext_id = existing_mem.external_session_id if existing_mem else ""
            if self.db is not None and (not provider or not ext_id):
                sess_row = self.db.get_session(session_id)
                if sess_row is not None:
                    provider = provider or str(sess_row.get("provider") or "")
                    ext_id = ext_id or str(sess_row.get("external_session_id") or "")

            invalidated = SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=ext_id,
                project=project,
                pane_id="",
                history_key=history_key,
                binding_source="invalidated",
                verified_at=None,
                state="unresolved",
                diagnostic=reason,
                identity_confidence="stale",
                agent_status="unknown",
            )
            self._persist_binding(invalidated)
            return invalidated

    def invalidate_stale(self) -> list[str]:
        """Invalidate any persisted/cached bindings whose pane was reused or closed."""
        invalidated_ids: list[str] = []
        with self._lock:
            if not self._refreshed_once:
                return invalidated_ids

            candidates: list[tuple[str, str, str, str]] = []
            if self.db is not None:
                with self.db.connection() as conn:
                    rows = conn.execute(
                        """
                        SELECT lb.session_id, lb.pane_id, lb.state, s.provider, s.external_session_id
                        FROM live_bindings lb
                        JOIN sessions s ON s.id = lb.session_id
                        """
                    ).fetchall()
                    for r in rows:
                        candidates.append(
                            (
                                str(r["session_id"]),
                                str(r["pane_id"] or ""),
                                str(r["provider"] or ""),
                                str(r["external_session_id"] or ""),
                            )
                        )
            else:
                for sid, b in self._memory_bindings.items():
                    candidates.append((sid, b.pane_id, b.provider, b.external_session_id))

            for sid, pane_id, provider, ext_id in candidates:
                if not pane_id:
                    continue
                claims = self._pane_claims.get(pane_id, set())
                if self._has_pane_conflict(pane_id, provider, ext_id):
                    self.invalidate(
                        sid,
                        reason=f"Pane {pane_id} is now bound to a different session or provider.",
                    )
                    invalidated_ids.append(sid)
                    continue
                # Also check if layout is valid, pane_id is absent from layout & status & agy
                if (
                    self._layout.valid
                    and not claims
                    and pane_id not in self._status.by_pane_id
                ):
                    self.invalidate(
                        sid,
                        reason=f"Pane {pane_id} is no longer present in lpm layout or live status.",
                    )
                    invalidated_ids.append(sid)
        return invalidated_ids

    def list_bindings(self) -> list[SessionBinding]:
        """Return current bindings from SQLite (or memory when `db=None`)."""
        with self._lock:
            if self.db is None:
                return list(self._memory_bindings.values())
            with self.db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT lb.*, s.provider, s.external_session_id
                    FROM live_bindings lb
                    JOIN sessions s ON s.id = lb.session_id
                    ORDER BY lb.updated_at DESC, lb.session_id ASC
                    """
                ).fetchall()
            results: list[SessionBinding] = []
            for r in rows:
                sid = str(r["session_id"])
                conf, diag, agent_st = self._diagnostics.get(
                    sid,
                    (
                        "verified" if r["verified_at"] else "stale",
                        "" if r["verified_at"] else "Persisted binding not yet verified in this process.",
                        "unknown",
                    ),
                )
                results.append(
                    SessionBinding(
                        session_id=sid,
                        provider=str(r["provider"]),
                        external_session_id=str(r["external_session_id"]),
                        project=str(r["project"] or ""),
                        pane_id=str(r["pane_id"] or ""),
                        history_key=str(r["history_key"] or ""),
                        binding_source=str(r["binding_source"] or ""),
                        verified_at=r["verified_at"],
                        state=r["state"],
                        diagnostic=diag,
                        identity_confidence=conf,
                        agent_status=agent_st,
                    )
                )
            return results

    def _has_pane_conflict(self, pane_id: str, provider: str, external_session_id: str) -> bool:
        """Return True if `pane_id` is claimed by a different `(provider, external_session_id)`."""
        claims = self._pane_claims.get(pane_id, set())
        for c_prov, c_eid in claims:
            if c_eid:
                if c_eid != external_session_id:
                    return True
                if c_prov and c_prov != provider:
                    return True
            elif c_prov and c_prov != provider:
                return True
        return False

    def _evaluate_pane_liveness(
        self,
        *,
        session_id: str,
        provider: str,
        external_session_id: str,
        pane_id: str,
        history_key: str,
        project: str,
        hint_source: str,
    ) -> SessionBinding:
        """Combine a uniquely matched `pane_id` hint with live `lpm status --json` evidence."""
        if self._has_pane_conflict(pane_id, provider, external_session_id):
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=project,
                pane_id="",
                history_key=history_key,
                binding_source=hint_source,
                verified_at=None,
                state="unresolved",
                diagnostic=f"Pane {pane_id} is bound to a different session or provider (reused pane).",
                identity_confidence="stale",
                agent_status="unknown",
            )

        ended_match = any(
            not lb.active
            and lb.pane_id == pane_id
            and lb.provider == provider
            and lb.external_session_id == external_session_id
            for lb in self._lifecycle_bindings
        )
        if ended_match:
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=project,
                pane_id="",
                history_key=history_key,
                binding_source=hint_source,
                verified_at=None,
                state="unresolved",
                diagnostic=f"Lifecycle hook recorded SessionEnd for {provider} session on pane {pane_id}.",
                identity_confidence="stale",
                agent_status="unknown",
            )

        active_lc_matches = [
            lb
            for lb in self._lifecycle_bindings
            if lb.active
            and lb.pane_id == pane_id
            and lb.provider == provider
            and lb.external_session_id == external_session_id
        ]
        agy_match = self._agy_bindings.get(external_session_id) if provider == "antigravity-cli" else None
        has_active_agy = agy_match is not None and agy_match.pane_id == pane_id

        # Check terminal_instance_id consistency across lifecycle hooks, live status, and layout on this pane.
        term_instance_ids: set[str] = set()
        for lb in self._lifecycle_bindings:
            if lb.active and lb.pane_id == pane_id and lb.terminal_instance_id:
                term_instance_ids.add(lb.terminal_instance_id)
        for entry in self._status.by_pane_id.get(pane_id, []):
            if entry.terminal_instance_id:
                term_instance_ids.add(entry.terminal_instance_id)
        for tab in self._layout.tabs:
            if tab.pane_id == pane_id and tab.terminal_instance_id:
                term_instance_ids.add(tab.terminal_instance_id)
        if len(term_instance_ids) > 1:
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=project,
                pane_id="",
                history_key=history_key,
                binding_source=hint_source,
                verified_at=None,
                state="unresolved",
                diagnostic=(
                    f"Reused terminal instance on pane {pane_id}: "
                    f"terminal_instance_id mismatch ({sorted(term_instance_ids)})."
                ),
                identity_confidence="stale",
                agent_status="unknown",
            )

        status = self._status
        if not status.cli_available:
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=project,
                pane_id=pane_id,
                history_key=history_key,
                binding_source=hint_source,
                verified_at=None,
                state="offline",
                diagnostic="lpm-cli.exe not found; cannot verify live terminal.",
                identity_confidence="hint_only",
                agent_status="unknown",
            )
        if status.timed_out:
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=project,
                pane_id=pane_id,
                history_key=history_key,
                binding_source=hint_source,
                verified_at=None,
                state="unresolved",
                diagnostic="lpm status timed out; live terminal state is unknown.",
                identity_confidence="hint_only",
                agent_status="unknown",
            )
        if not status.app_reachable or not status.window_ready:
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=project,
                pane_id=pane_id,
                history_key=history_key,
                binding_source=hint_source,
                verified_at=None,
                state="offline",
                diagnostic=status.error or "lpm desktop app is unavailable or window is not ready.",
                identity_confidence="hint_only",
                agent_status="unknown",
            )

        live_entries: list[LiveStatusEntry] = status.by_pane_id.get(pane_id, [])
        if live_entries:
            matching_status_entries = [
                e
                for e in live_entries
                if e.session_id == external_session_id and (not e.provider or e.provider == provider)
            ]
            live_term_ids = {
                e.terminal_instance_id
                for e in live_entries
                if e.terminal_instance_id and (not e.provider or e.provider == provider)
            }
            has_status_identity = bool(matching_status_entries)
            has_corroborated_lc = any(
                lb.terminal_instance_id and lb.terminal_instance_id in live_term_ids
                for lb in active_lc_matches
            )

            if has_status_identity or has_corroborated_lc or has_active_agy:
                entry = matching_status_entries[-1] if matching_status_entries else live_entries[-1]
                conn_state = _map_status_to_connection_state(entry.normalized_agent_status)
                return SessionBinding(
                    session_id=session_id,
                    provider=provider,
                    external_session_id=external_session_id,
                    project=entry.project or project,
                    pane_id=pane_id,
                    history_key=history_key,
                    binding_source=f"{hint_source}+lpm_status",
                    verified_at=utc_now_iso(),
                    state=conn_state,
                    diagnostic="",
                    identity_confidence="verified",
                    agent_status=entry.normalized_agent_status,
                )

            entry = live_entries[-1]
            diag = (
                f"Terminal pane {pane_id} is live/active ({entry.key}), but current conversation "
                "identity cannot be verified: lifecycle registration lacks independently corroborated "
                "current terminal instance identity or matching live session_id."
                if active_lc_matches
                else (
                    f"Terminal pane {pane_id} is live/active ({entry.key}), but current conversation "
                    "identity cannot be verified without current status or lifecycle session ID evidence."
                )
            )
            return SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=external_session_id,
                project=entry.project or project,
                pane_id=pane_id,
                history_key=history_key,
                binding_source=f"{hint_source}+lpm_status_unverified",
                verified_at=None,
                state="unresolved",
                diagnostic=diag,
                identity_confidence="pane_live_unverified",
                agent_status=entry.normalized_agent_status,
            )

        # App is reachable & window ready, but `lpm status --json` has no active status row
        # for this pane (e.g. `projects: []` when idle). Layout/hook alone is a hint only.
        return SessionBinding(
            session_id=session_id,
            provider=provider,
            external_session_id=external_session_id,
            project=project,
            pane_id=pane_id,
            history_key=history_key,
            binding_source=hint_source,
            verified_at=None,
            state="unresolved",
            diagnostic=(
                "Matched persisted layout/hook hint only; lpm status has no active report "
                "for this pane (requires send-time lpm validation)."
            ),
            identity_confidence="hint_only",
            agent_status="unknown",
        )

    def resolve(
        self,
        session: SessionRecord | dict[str, Any],
        *,
        auto_refresh: bool = True,
    ) -> SessionBinding:
        """Resolve a Walk conversation to its live `lpm` binding without guessing."""
        session_id, provider, ext_id, source, _cwd, lpm_bound = _extract_session_identity(session)

        with self._lock:
            if auto_refresh or not self._refreshed_once:
                self.refresh()

            # 1. Desktop Antigravity runs outside lpm terminals.
            if provider == "antigravity-desktop":
                binding = SessionBinding(
                    session_id=session_id,
                    provider=provider,
                    external_session_id=ext_id,
                    state="offline",
                    diagnostic="Antigravity Desktop sessions run outside lpm terminals.",
                    identity_confidence="unverifiable",
                    agent_status="unknown",
                )
                self._persist_binding(binding)
                return binding

            # 2. Missing vendor session ID -> never guess from project/label/recency.
            if not ext_id:
                diag = (
                    "Missing external_session_id; cannot match lpm tab without vendor conversation ID."
                    if (source == "discovered" or lpm_bound)
                    else "Unbound bridge session without external_session_id."
                )
                binding = SessionBinding(
                    session_id=session_id,
                    provider=provider,
                    external_session_id="",
                    state="unresolved" if (source == "discovered" or lpm_bound) else "offline",
                    diagnostic=diag,
                    identity_confidence="unverifiable",
                    agent_status="unknown",
                )
                self._persist_binding(binding)
                return binding

            # 3. Antigravity CLI -> match strictly via per-conversation agy hook or lifecycle hook.
            if provider == "antigravity-cli":
                agy = self._agy_bindings.get(ext_id)
                active_lc = [
                    lb
                    for lb in self._lifecycle_bindings
                    if lb.active and lb.provider == "antigravity-cli" and lb.external_session_id == ext_id
                ]
                ended_lc = [
                    lb
                    for lb in self._lifecycle_bindings
                    if not lb.active and lb.provider == "antigravity-cli" and lb.external_session_id == ext_id
                ]
                if agy is None and not active_lc:
                    if ended_lc:
                        binding = SessionBinding(
                            session_id=session_id,
                            provider=provider,
                            external_session_id=ext_id,
                            state="unresolved",
                            diagnostic=f"Lifecycle hook recorded SessionEnd for antigravity-cli session {ext_id}.",
                            identity_confidence="stale",
                        )
                        self._persist_binding(binding)
                        return binding
                    # Also check legacy agy-tabs via layout hint if present
                    layout_matches = [
                        t
                        for t in self._layout.tabs
                        if t.provider == "antigravity-cli" and t.external_session_id == ext_id and t.pane_id
                    ]
                    if len(layout_matches) > 1:
                        binding = SessionBinding(
                            session_id=session_id,
                            provider=provider,
                            external_session_id=ext_id,
                            state="unresolved",
                            diagnostic=f"Ambiguous antigravity-cli tabs for session {ext_id}.",
                            identity_confidence="ambiguous",
                        )
                        self._persist_binding(binding)
                        return binding
                    if len(layout_matches) == 1:
                        tab = layout_matches[0]
                        binding = self._evaluate_pane_liveness(
                            session_id=session_id,
                            provider=provider,
                            external_session_id=ext_id,
                            pane_id=tab.pane_id,
                            history_key=tab.history_key,
                            project=tab.project,
                            hint_source="layout_hint",
                        )
                        self._persist_binding(binding)
                        return binding

                    diag = (
                        f"No matching agy hook binding for antigravity-cli conversation {ext_id}."
                        if (self._status.cli_available or self._layout.valid)
                        else "lpm is unavailable and no agy hook binding was found."
                    )
                    binding = SessionBinding(
                        session_id=session_id,
                        provider=provider,
                        external_session_id=ext_id,
                        state="offline" if not self._status.cli_available else "unresolved",
                        diagnostic=diag,
                        identity_confidence="unverifiable",
                    )
                    self._persist_binding(binding)
                    return binding

                candidate_panes = set()
                if agy is not None and agy.pane_id:
                    candidate_panes.add(agy.pane_id)
                for lb in active_lc:
                    candidate_panes.add(lb.pane_id)
                if len(candidate_panes) > 1:
                    binding = SessionBinding(
                        session_id=session_id,
                        provider=provider,
                        external_session_id=ext_id,
                        state="unresolved",
                        diagnostic=f"Ambiguous antigravity-cli panes for session {ext_id}: {sorted(candidate_panes)}.",
                        identity_confidence="ambiguous",
                    )
                    self._persist_binding(binding)
                    return binding

                target_pane = next(iter(candidate_panes))
                target_project = (agy.project if agy is not None else "") or (
                    active_lc[0].project if active_lc else ""
                )
                hint_source = (
                    "agy_hook+lifecycle_hook"
                    if (agy is not None and active_lc)
                    else (agy.binding_source if agy is not None else "lifecycle_hook")
                )

                # Look up optional history_key from layout for the same pane_id
                history_key = ""
                for tab in self._layout.tabs:
                    if tab.pane_id == target_pane:
                        history_key = tab.history_key
                        break

                binding = self._evaluate_pane_liveness(
                    session_id=session_id,
                    provider=provider,
                    external_session_id=ext_id,
                    pane_id=target_pane,
                    history_key=history_key,
                    project=target_project,
                    hint_source=hint_source,
                )
                self._persist_binding(binding)
                return binding

            # 4. Codex & Claude -> match strictly by (provider, external_session_id).
            matches: list[LayoutTabHint] = [
                tab
                for tab in self._layout.tabs
                if tab.provider == provider and tab.external_session_id == ext_id
            ]
            active_lc = [
                lb
                for lb in self._lifecycle_bindings
                if lb.active and lb.provider == provider and lb.external_session_id == ext_id
            ]
            ended_lc = [
                lb
                for lb in self._lifecycle_bindings
                if not lb.active and lb.provider == provider and lb.external_session_id == ext_id
            ]
            # Deduplicate identical pane_id entries, but preserve distinct panes for ambiguity detection
            distinct_panes = {m.pane_id for m in matches if m.pane_id} | {lb.pane_id for lb in active_lc if lb.pane_id}
            if len(distinct_panes) > 1 or (matches and not distinct_panes):
                binding = SessionBinding(
                    session_id=session_id,
                    provider=provider,
                    external_session_id=ext_id,
                    state="unresolved",
                    diagnostic=(
                        f"Ambiguous lpm tabs for {provider} session {ext_id}: "
                        f"matched panes {sorted(distinct_panes) or ['<empty>']}."
                    ),
                    identity_confidence="ambiguous",
                )
                self._persist_binding(binding)
                return binding

            if distinct_panes:
                target_pane = next(iter(distinct_panes))
                tab = next((m for m in matches if m.pane_id == target_pane), None)
                lc = next((lb for lb in active_lc if lb.pane_id == target_pane), None)
                if tab is not None and lc is not None:
                    hint_source = "layout_hint+lifecycle_hook"
                elif tab is not None:
                    hint_source = "layout_hint"
                else:
                    hint_source = "lifecycle_hook"
                binding = self._evaluate_pane_liveness(
                    session_id=session_id,
                    provider=provider,
                    external_session_id=ext_id,
                    pane_id=target_pane,
                    history_key=tab.history_key if tab is not None else "",
                    project=(tab.project if tab is not None else "") or (lc.project if lc is not None else ""),
                    hint_source=hint_source,
                )
                self._persist_binding(binding)
                return binding

            if ended_lc:
                binding = SessionBinding(
                    session_id=session_id,
                    provider=provider,
                    external_session_id=ext_id,
                    state="unresolved",
                    diagnostic=f"Lifecycle hook recorded SessionEnd for {provider} session {ext_id}.",
                    identity_confidence="stale",
                )
                self._persist_binding(binding)
                return binding

            # 5. Not in layout: check if `lpm status --json` directly identifies the session
            if provider in ("codex", "claude", "antigravity-cli"):
                status_matches: list[LiveStatusEntry] = [
                    e
                    for e in self._status.entries
                    if e.session_id == ext_id
                    and e.pane_id
                    and (not e.provider or e.provider == provider)
                ]
                distinct_status_panes = {e.pane_id for e in status_matches}
                if len(distinct_status_panes) > 1:
                    binding = SessionBinding(
                        session_id=session_id,
                        provider=provider,
                        external_session_id=ext_id,
                        state="unresolved",
                        diagnostic=f"Ambiguous live status panes for {provider} session {ext_id}.",
                        identity_confidence="ambiguous",
                    )
                    self._persist_binding(binding)
                    return binding
                if len(status_matches) == 1:
                    entry = status_matches[0]
                    binding = self._evaluate_pane_liveness(
                        session_id=session_id,
                        provider=provider,
                        external_session_id=ext_id,
                        pane_id=entry.pane_id,
                        history_key="",
                        project=entry.project,
                        hint_source="lpm_status_key",
                    )
                    self._persist_binding(binding)
                    return binding

            # 6. No match found.
            if not self._status.cli_available:
                diag = "lpm-cli.exe not found."
                state: ConnectionState = "offline"
            elif self._status.timed_out:
                diag = "lpm status timed out and no matching layout tab was found."
                state = "unresolved"
            elif not self._layout.exists:
                diag = "terminals.json not found and no live status match for this session."
                state = "offline"
            elif not self._layout.valid:
                diag = f"Unreadable terminals.json ({self._layout.error}) and no live status match."
                state = "unresolved"
            else:
                diag = f"No matching lpm tab for {provider} session {ext_id}."
                state = "offline" if not (self._status.app_reachable and self._status.window_ready) else "unresolved"

            binding = SessionBinding(
                session_id=session_id,
                provider=provider,
                external_session_id=ext_id,
                state=state,
                diagnostic=diag,
                identity_confidence="unverifiable",
            )
            self._persist_binding(binding)
            return binding
