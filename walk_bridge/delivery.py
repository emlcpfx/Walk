"""Durable pinned same-session reply delivery for Walk Voice Bridge (Task 1.4)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

from .database import WalkDatabase
from .lpm_client import LpmClient, LpmDeliveryUnknownError, LpmSendError
from .models import utc_now_iso
from .session_registry import SessionBinding, SessionRegistry

InputMethod = Literal["voice", "text"]


def _normalize_prompt_for_match(text: str) -> str:
    """Normalize line endings and collapsed whitespace for transcript confirmation."""
    return " ".join(str(text or "").replace("\r\n", "\n").split())


def _parse_iso_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _sanitize_error_text(text: str, *, max_len: int = 240) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


@dataclass(frozen=True)
class DeliveryRequest:
    """Pinned outgoing reply request bound to an exact conversation identity."""

    request_id: str
    session_id: str
    expected_provider: str
    expected_external_session_id: str
    prompt_text: str
    originating_message_id: str = ""
    expected_pane_id: str = ""
    binding_generation: str = ""
    input_method: InputMethod = "text"
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class DeliveryResult:
    """Outcome of submitting a pinned `DeliveryRequest`."""

    request_id: str
    session_id: str
    status: str
    pane_id: str = ""
    lpm_queue_id: str = ""
    error_text: str = ""
    diagnostic: str = ""
    already_claimed: bool = False
    outbox_item: Optional[dict[str, Any]] = None


class DeliveryService:
    """Coordinates durable outbox persistence, pre-send verification, `lpm send`, and confirmation."""

    def __init__(
        self,
        db: WalkDatabase,
        registry: SessionRegistry,
        lpm_client: Optional[LpmClient] = None,
    ) -> None:
        self.db = db
        self.registry = registry
        self.lpm = lpm_client or registry.lpm

    def _current_cursor_provenance(self, session_id: str) -> tuple[int, int]:
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT byte_offset, generation
                FROM source_cursors
                WHERE session_id = ?
                ORDER BY updated_at DESC, generation DESC, byte_offset DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                return 0, 1
            return int(row["byte_offset"] or 0), int(row["generation"] or 1)

    def _current_cursor_offset(self, session_id: str) -> int:
        return self._current_cursor_provenance(session_id)[0]

    def create_pinned_request(
        self,
        request: Optional[DeliveryRequest] = None,
        *,
        request_id: Optional[str] = None,
        session_id: Optional[str] = None,
        expected_provider: Optional[str] = None,
        expected_external_session_id: Optional[str] = None,
        originating_message_id: str = "",
        expected_pane_id: str = "",
        binding_generation: str = "",
        prompt_text: Optional[str] = None,
        input_method: InputMethod = "text",
        cursor_offset_before: Optional[int] = None,
        cursor_generation_before: Optional[int] = None,
    ) -> dict[str, Any]:
        """Persist a `draft` outbox row BEFORE async STT or dispatch.

        Idempotent on identical `request_id`; raises `ValueError` on conflicting reuse.
        """
        if request is not None:
            req_id = str(request.request_id or "").strip()
            sid = str(request.session_id or "").strip()
            exp_prov = str(request.expected_provider or "").strip()
            exp_ext = str(request.expected_external_session_id or "").strip()
            orig_msg = str(request.originating_message_id or "").strip()
            exp_pane = str(request.expected_pane_id or "").strip()
            bind_gen = str(request.binding_generation or "").strip()
            text = str(request.prompt_text or "")
            method: InputMethod = request.input_method
        else:
            req_id = str(request_id or "").strip()
            sid = str(session_id or "").strip()
            exp_prov = str(expected_provider or "").strip()
            exp_ext = str(expected_external_session_id or "").strip()
            orig_msg = str(originating_message_id or "").strip()
            exp_pane = str(expected_pane_id or "").strip()
            bind_gen = str(binding_generation or "").strip()
            text = str(prompt_text or "")
            method = input_method

        if not req_id:
            raise ValueError("request_id must not be empty")
        if not sid:
            raise ValueError("session_id must not be empty")
        if not text.strip():
            raise ValueError("prompt_text must not be empty")

        cur_offset, cur_gen = self._current_cursor_provenance(sid)
        offset_before = int(cursor_offset_before) if cursor_offset_before is not None else cur_offset
        gen_before = int(cursor_generation_before) if cursor_generation_before is not None else cur_gen

        return self.db.create_outbox_item(
            request_id=req_id,
            session_id=sid,
            pane_id=exp_pane,
            prompt_text=text,
            status="draft",
            expected_provider=exp_prov,
            expected_external_session_id=exp_ext,
            originating_message_id=orig_msg,
            binding_generation=bind_gen,
            input_method=method,
            cursor_offset_before=offset_before,
            cursor_generation_before=gen_before,
        )

    def _verify_pinned_target(
        self,
        row: dict[str, Any],
    ) -> tuple[Optional[SessionBinding], str]:
        """Re-resolve and verify the exact pinned conversation immediately before sending."""
        session_id = str(row["session_id"])
        session = self.db.get_session(session_id)
        if session is None:
            return None, f"Pinned session {session_id!r} no longer exists."

        exp_provider = str(row.get("expected_provider") or "").strip()
        exp_ext_id = str(row.get("expected_external_session_id") or "").strip()
        exp_pane_id = str(row.get("pane_id") or "").strip()

        sess_provider = str(session.get("provider") or "").strip()
        sess_ext_id = str(session.get("external_session_id") or "").strip()
        if exp_provider and sess_provider != exp_provider:
            return (
                None,
                f"Pinned provider mismatch: expected {exp_provider!r}, session has {sess_provider!r}.",
            )
        if exp_ext_id and sess_ext_id != exp_ext_id:
            return (
                None,
                f"Pinned external_session_id mismatch: expected {exp_ext_id!r}, session has {sess_ext_id!r}.",
            )

        binding = self.registry.resolve(session, auto_refresh=True)
        if binding.identity_confidence != "verified":
            return None, binding.diagnostic or (
                f"Target conversation is not verified ({binding.identity_confidence})."
            )
        if binding.state not in ("live", "working", "waiting"):
            return None, binding.diagnostic or (
                f"Target terminal is not live (state={binding.state!r})."
            )
        if not binding.pane_id:
            return None, binding.diagnostic or "Verified binding is missing pane_id."
        if exp_provider and binding.provider != exp_provider:
            return (
                None,
                f"Resolved provider {binding.provider!r} does not match pinned {exp_provider!r}.",
            )
        if exp_ext_id and binding.external_session_id != exp_ext_id:
            return (
                None,
                f"Resolved conversation {binding.external_session_id!r} does not match pinned {exp_ext_id!r}.",
            )
        if exp_pane_id and binding.pane_id != exp_pane_id:
            return (
                None,
                f"Resolved pane {binding.pane_id!r} does not match pinned pane {exp_pane_id!r}.",
            )

        return binding, ""

    def submit_request(self, request_id: str, *, now: bool = False) -> DeliveryResult:
        """Atomically claim a draft outbox item, freshly verify its target, and send via `lpm`."""
        existing = self.db.get_outbox_item(request_id)
        if existing is None:
            raise ValueError(f"Outbox item not found: {request_id!r}")
        offset_now, gen_now = self._current_cursor_provenance(str(existing["session_id"]))
        claimed, row = self.db.claim_outbox_for_submission(
            request_id,
            cursor_offset_before=offset_now,
            cursor_generation_before=gen_now,
        )
        if row is None:
            raise ValueError(f"Outbox item not found: {request_id!r}")
        if not claimed:
            return DeliveryResult(
                request_id=request_id,
                session_id=str(row["session_id"]),
                status=str(row["status"]),
                pane_id=str(row.get("pane_id") or ""),
                lpm_queue_id=str(row.get("lpm_queue_id") or ""),
                error_text=str(row.get("error_text") or ""),
                diagnostic=(
                    f"Outbox request {request_id!r} is already {row['status']!r}; "
                    "not re-dispatching."
                ),
                already_claimed=True,
                outbox_item=row,
            )

        # Verification and external CLI execution happen strictly outside SQLite transactions.
        binding, verify_err = self._verify_pinned_target(row)
        if binding is None:
            diag = _sanitize_error_text(verify_err)
            updated = self.db.transition_outbox_status(
                request_id,
                "failed",
                error_text=diag,
            )
            return DeliveryResult(
                request_id=request_id,
                session_id=str(row["session_id"]),
                status="failed",
                pane_id=str(row.get("pane_id") or ""),
                error_text=diag,
                diagnostic=diag,
                outbox_item=updated,
            )

        try:
            response = self.lpm.send_to_pane(binding.pane_id, str(row["prompt_text"]), now=now)
        except LpmDeliveryUnknownError as exc:
            diag = _sanitize_error_text(str(exc))
            updated = self.db.transition_outbox_status(
                request_id,
                "unknown",
                error_text=diag,
                pane_id=binding.pane_id,
            )
            return DeliveryResult(
                request_id=request_id,
                session_id=str(row["session_id"]),
                status="unknown",
                pane_id=binding.pane_id,
                error_text=diag,
                diagnostic=diag,
                outbox_item=updated,
            )
        except LpmSendError as exc:
            diag = _sanitize_error_text(str(exc))
            updated = self.db.transition_outbox_status(
                request_id,
                "failed",
                error_text=diag,
                pane_id=binding.pane_id,
            )
            return DeliveryResult(
                request_id=request_id,
                session_id=str(row["session_id"]),
                status="failed",
                pane_id=binding.pane_id,
                error_text=diag,
                diagnostic=diag,
                outbox_item=updated,
            )

        queue_id = str(
            response.get("queueId") or response.get("queue_id") or response.get("id") or ""
        ).strip()
        updated = self.db.transition_outbox_status(
            request_id,
            "queued",
            lpm_queue_id=queue_id,
            pane_id=binding.pane_id,
        )
        return DeliveryResult(
            request_id=request_id,
            session_id=str(row["session_id"]),
            status="queued",
            pane_id=binding.pane_id,
            lpm_queue_id=queue_id,
            outbox_item=updated,
        )

    def recover_interrupted_submissions(self) -> list[dict[str, Any]]:
        """On startup, mark any lingering `submitting` outbox items as `unknown` (never resend)."""
        in_flight = self.db.list_outbox(status="submitting")
        recovered: list[dict[str, Any]] = []
        for item in in_flight:
            updated = self.db.transition_outbox_status(
                str(item["request_id"]),
                "unknown",
                error_text="Walk restarted while submission was in flight; delivery state unknown.",
            )
            recovered.append(updated)
        return recovered

    def reconcile_transcript_user_messages(
        self,
        session_id: str,
        observed_user_messages: list[dict[str, Any]],
        *,
        require_durable_provenance: bool = False,
    ) -> list[dict[str, Any]]:
        """Confirm `queued` or `unknown` outbox items only against unambiguous post-submission evidence."""
        session = self.db.get_session(session_id)
        if session is None:
            return []

        candidates = self.db.list_outbox_by_session(session_id, statuses=["queued", "unknown"])
        if not candidates or not observed_user_messages:
            return []

        sess_provider = str(session.get("provider") or "").strip()
        sess_ext_id = str(session.get("external_session_id") or "").strip()

        already_confirmed = self.db.list_outbox_by_session(session_id, statuses=["confirmed"])
        used_source_ids: set[str] = {
            str(r["confirmed_source_message_id"]).strip()
            for r in already_confirmed
            if str(r.get("confirmed_source_message_id") or "").strip()
        }

        # Filter observed messages to valid post-submission user messages with non-empty normalized text.
        eligible_msgs: list[
            tuple[int, dict[str, Any], str, Optional[int], Optional[int], Optional[datetime], str, str, str]
        ] = []
        for idx, msg in enumerate(observed_user_messages):
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").strip().lower()
            if role != "user":
                continue
            msg_sid = str(msg.get("session_id") or "").strip()
            if msg_sid and msg_sid != session_id:
                continue
            msg_prov = str(msg.get("provider") or "").strip()
            if sess_provider and msg_prov != sess_provider:
                continue
            msg_ext = str(msg.get("external_session_id") or "").strip()
            if sess_ext_id and msg_ext != sess_ext_id:
                continue

            src_id = str(
                msg.get("source_message_id") or msg.get("id") or ""
            ).strip()
            if src_id and src_id in used_source_ids:
                continue

            raw_text = msg.get("prompt_text")
            if raw_text is None:
                raw_text = msg.get("content")
            if raw_text is None:
                raw_text = msg.get("text")
            if raw_text is None:
                raw_text = msg.get("raw_markdown")
            if raw_text is None:
                raw_text = msg.get("markdown_text")
            norm_text = _normalize_prompt_for_match(str(raw_text or ""))
            if not norm_text:
                continue

            raw_offset = msg.get("byte_offset")
            if raw_offset is None:
                raw_offset = msg.get("offset")
            byte_offset = int(raw_offset) if raw_offset is not None else None

            raw_gen = msg.get("source_generation")
            if raw_gen is None:
                raw_gen = msg.get("generation")
            source_gen = int(raw_gen) if raw_gen is not None else None

            src_path = str(msg.get("source_path") or "").strip()
            needs_provenance = require_durable_provenance or bool(msg.get("require_durable_provenance"))
            if needs_provenance:
                if not src_path:
                    continue
                if source_gen is None or source_gen <= 0:
                    continue
                if byte_offset is None or byte_offset < 0:
                    continue

            msg_ts = _parse_iso_ts(msg.get("timestamp") or msg.get("created_at"))
            if needs_provenance and msg_ts is None:
                continue
            eligible_msgs.append(
                (idx, msg, norm_text, byte_offset, source_gen, msg_ts, src_id, msg_prov, msg_ext)
            )

        if not eligible_msgs:
            return []

        def _is_pair_eligible(
            row: dict[str, Any],
            msg_tuple: tuple[
                int, dict[str, Any], str, Optional[int], Optional[int], Optional[datetime], str, str, str
            ],
        ) -> bool:
            _, _, norm_msg_text, byte_offset, source_gen, msg_ts, _, msg_prov, msg_ext = msg_tuple
            exp_prov = str(row.get("expected_provider") or "").strip()
            if exp_prov and msg_prov != exp_prov:
                return False
            exp_ext = str(row.get("expected_external_session_id") or "").strip()
            if exp_ext and msg_ext != exp_ext:
                return False
            if _normalize_prompt_for_match(str(row["prompt_text"])) != norm_msg_text:
                return False

            cursor_gen_before = int(row.get("cursor_generation_before") or 1)
            if source_gen is not None and source_gen != cursor_gen_before:
                return False

            cursor_before = int(row.get("cursor_offset_before") or 0)
            if byte_offset is not None and byte_offset < cursor_before:
                return False

            submission_ts = _parse_iso_ts(row.get("submitted_at")) or _parse_iso_ts(row.get("created_at"))
            if byte_offset is None and (msg_ts is None or submission_ts is None):
                return False
            if msg_ts is not None and submission_ts is not None and msg_ts < submission_ts:
                return False
            return True

        # Group by normalized prompt text so we only confirm unambiguous 1-to-1 or exact-count ordered pairs.
        rows_by_norm: dict[str, list[dict[str, Any]]] = {}
        for row in candidates:
            norm = _normalize_prompt_for_match(str(row["prompt_text"]))
            rows_by_norm.setdefault(norm, []).append(row)

        msgs_by_norm: dict[
            str,
            list[tuple[int, dict[str, Any], str, Optional[int], Optional[int], Optional[datetime], str, str, str]],
        ] = {}
        for m in eligible_msgs:
            msgs_by_norm.setdefault(m[2], []).append(m)

        confirmed_rows: list[dict[str, Any]] = []
        for norm, group_rows in rows_by_norm.items():
            group_msgs = msgs_by_norm.get(norm, [])
            if not group_msgs:
                continue

            # Filter group_msgs to those eligible for at least one row in group_rows
            matching_msgs = [
                m for m in group_msgs if any(_is_pair_eligible(r, m) for r in group_rows)
            ]
            if not matching_msgs:
                continue

            # If counts differ (e.g., 2 pending requests for 1 observed message, or
            # 1 pending request with 2 identical concurrent messages), ambiguity exists:
            # do not guess which message belongs to which request.
            if len(group_rows) != len(matching_msgs):
                continue

            # Verify strict 1-to-1 ordered pairing (row[i] <-> msg[i])
            if not all(_is_pair_eligible(r, m) for r, m in zip(group_rows, matching_msgs)):
                continue

            for r, m in zip(group_rows, matching_msgs):
                _, raw_msg, _, _, _, msg_ts, src_id, _, _ = m
                confirmed_at = (
                    str(raw_msg.get("timestamp") or raw_msg.get("created_at") or "").strip()
                    if msg_ts is not None
                    else utc_now_iso()
                )
                updated = self.db.transition_outbox_status(
                    str(r["request_id"]),
                    "confirmed",
                    confirmed_at=confirmed_at,
                    confirmed_source_message_id=src_id,
                )
                confirmed_rows.append(updated)

        return confirmed_rows

    def reconcile_persisted_user_messages(
        self,
        session_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Scan persisted SQLite `user` messages against `queued`/`unknown` outbox rows on recovery."""
        if session_id is not None:
            pending_rows = self.db.list_outbox_by_session(session_id, statuses=["queued", "unknown"])
        else:
            pending_rows = self.db.list_outbox(status="queued") + self.db.list_outbox(status="unknown")

        if not pending_rows:
            return []

        seen_sids: list[str] = []
        for row in pending_rows:
            sid = str(row["session_id"])
            if sid not in seen_sids:
                seen_sids.append(sid)

        confirmed_all: list[dict[str, Any]] = []
        for sid in seen_sids:
            sess = self.db.get_session(sid)
            if sess is None:
                continue
            sess_prov = str(sess.get("provider") or "").strip()
            sess_ext = str(sess.get("external_session_id") or "").strip()
            with self.db.connection() as conn:
                msg_rows = conn.execute(
                    """
                    SELECT id, session_id, role, source_message_id, markdown_text, created_at,
                           source_path, source_generation, source_byte_offset, turn_id
                    FROM messages
                    WHERE session_id = ? AND role = 'user'
                    ORDER BY seq ASC
                    """,
                    (sid,),
                ).fetchall()
            if not msg_rows:
                continue
            observed = [
                {
                    "session_id": sid,
                    "provider": sess_prov,
                    "external_session_id": sess_ext,
                    "role": "user",
                    "source_message_id": str(r["source_message_id"] or r["id"] or ""),
                    "prompt_text": str(r["markdown_text"] or ""),
                    "created_at": str(r["created_at"] or ""),
                    "source_path": str(r["source_path"] or ""),
                    "source_generation": int(r["source_generation"] or 0),
                    "byte_offset": int(r["source_byte_offset"]) if r["source_byte_offset"] is not None else -1,
                    "turn_id": str(r["turn_id"] or ""),
                }
                for r in msg_rows
            ]
            confirmed_all.extend(
                self.reconcile_transcript_user_messages(
                    sid,
                    observed,
                    require_durable_provenance=True,
                )
            )
        return confirmed_all
