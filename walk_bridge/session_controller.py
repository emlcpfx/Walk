"""Direct session manager coordinating WalkDatabase, PlaybackService, and direct Codex controllers."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from .adapters.base import clean_for_speech
from .controllers.base import (
    ControllerError,
    ControllerEvent,
    ControllerSessionInfo,
    ControllerTurnResult,
    SessionController,
    UncertainDeliveryError,
    UnsupportedCapabilityError,
)
from .controllers.codex_app_server import CodexAppServerController, IdleCodexController
from .controllers.codex_cli import CodexCliController
from .database import WalkDatabase
from .playback import PlaybackService

DIRECT_CONTROL_METHODS: frozenset[str] = frozenset({"walk-app-server", "walk-cli-resume"})


class DirectSessionManager:
    """Owns lifecycle, outbox persistence, and message/playback convergence for direct Walk sessions."""

    def __init__(
        self,
        db: WalkDatabase,
        playback: Optional[PlaybackService] = None,
        *,
        app_server: Optional[SessionController] = None,
        cli_controller: Optional[SessionController] = None,
    ) -> None:
        self.db = db
        self.playback = playback
        self.app_server: SessionController = app_server or CodexAppServerController()
        self._pool_lock = threading.Lock()
        self._dedicated = self.app_server if app_server is None else None
        self._by_thread: dict[str, SessionController] = {}
        self.cli_controller: SessionController = cli_controller or CodexCliController()

        if hasattr(self.app_server, "add_event_listener"):
            self.app_server.add_event_listener(self._on_controller_event)  # type: ignore[attr-defined]

    def _controller_for(self, control_method: str, thread_id: str = "") -> SessionController:
        if control_method == "walk-app-server":
            # Injected controllers retain their own lifecycle. Production uses
            # one stdio process per thread so releasing A cannot stop B.
            if self.app_server is not self._dedicated:
                return self.app_server
            with self._pool_lock:
                if thread_id in self._by_thread:
                    return self._by_thread[thread_id]
                ctrl = IdleCodexController()
                ctrl.add_event_listener(self._on_controller_event)
                if thread_id:
                    self._by_thread[thread_id] = ctrl
                return ctrl
        if control_method == "walk-cli-resume":
            return self.cli_controller
        raise PermissionError(
            f"Session control_method {control_method!r} is not directly owned by Walk."
        )

    def _require_owned_session(self, session_id: str) -> dict[str, Any]:
        sess = self.db.get_session(session_id)
        if sess is None:
            raise ValueError(f"Unknown session_id: {session_id!r}")
        control_method = str(sess.get("control_method") or "external-read-only")
        if control_method not in DIRECT_CONTROL_METHODS:
            raise PermissionError(
                f"Refusing to operate on session {session_id!r} with control_method={control_method!r}."
            )
        return sess

    def _on_controller_event(self, event: ControllerEvent) -> None:
        if not event.external_session_id or event.state is None:
            return
        sess = self.db.get_session_by_external("codex", event.external_session_id)
        if sess is None:
            return
        if str(sess.get("control_method") or "") not in DIRECT_CONTROL_METHODS:
            return
        updates: dict[str, Any] = {"execution_state": event.state}
        if event.event_type == "turn_started" and event.turn_id:
            updates["current_turn_id"] = event.turn_id
        elif event.event_type in ("turn_completed", "session_disconnected"):
            updates["current_turn_id"] = ""
        try:
            self.db.update_session(sess["id"], **updates)
        except Exception:
            pass

    def create_writer(self, control_method: str, cwd: str, model: Optional[str] = None):
        controller = self._controller_for(control_method)
        try:
            info = controller.create_session(cwd=cwd, model=model)
        except Exception:
            if isinstance(controller, IdleCodexController):
                controller.shutdown()
            raise
        if isinstance(controller, IdleCodexController):
            with self._pool_lock:
                self._by_thread[info.external_session_id] = controller
        return controller, info

    def fork_writer(
        self,
        control_method: str,
        external_session_id: str,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ):
        controller = self._controller_for(control_method)
        try:
            info = controller.fork_session(external_session_id, cwd=cwd, model=model)
        except Exception:
            if isinstance(controller, IdleCodexController):
                controller.shutdown()
            raise
        if isinstance(controller, IdleCodexController):
            with self._pool_lock:
                self._by_thread[info.external_session_id] = controller
        return controller, info

    def create_session(
        self,
        *,
        cwd: str,
        title: str = "",
        project: str = "",
        model: Optional[str] = None,
        control_method: str = "walk-app-server",
    ) -> dict[str, Any]:
        if control_method not in DIRECT_CONTROL_METHODS:
            raise ValueError(
                f"Invalid direct control_method {control_method!r}; expected one of {sorted(DIRECT_CONTROL_METHODS)}"
            )
        _, info = self.create_writer(control_method, cwd, model)
        resolved_cwd = info.cwd or cwd
        resolved_project = project or (Path(resolved_cwd).name or resolved_cwd if resolved_cwd else "")
        return self.db.create_session(
            provider="codex",
            external_session_id=info.external_session_id,
            source="bridge",
            project=resolved_project,
            cwd=resolved_cwd,
            title=title or f"Codex ({resolved_project})" if resolved_project else "Codex",
            control_method=control_method,
            model=info.model or (model or ""),
            execution_state=info.state,
            current_turn_id=info.current_turn_id,
            controller_instance_id=info.controller_instance_id,
        )

    def resume_session(self, session_id: str) -> dict[str, Any]:
        sess = self._require_owned_session(session_id)
        ext_id = str(sess.get("external_session_id") or "")
        if not ext_id:
            raise ValueError(f"Session {session_id!r} has no external_session_id to resume.")
        control_method = str(sess["control_method"])
        controller = self._controller_for(control_method, str(sess.get("external_session_id") or ""))

        if sess.get("execution_state") in ("running", "waiting_for_approval", "interrupting"):
            raise ValueError("Cannot explicitly resume a busy session.")
        self.db.update_session(session_id, execution_state="recovering")
        info = controller.resume_session(
            ext_id,
            cwd=sess.get("cwd") or None,
            model=sess.get("model") or None,
        )
        updated = self.db.update_session(
            session_id,
            execution_state=info.state,
            current_turn_id=info.current_turn_id,
            controller_instance_id=info.controller_instance_id,
            model=info.model or str(sess.get("model") or ""),
        )
        assert updated is not None
        return updated

    def submit_turn(
        self,
        session_id: str,
        prompt: str,
        *,
        request_id: Optional[str] = None,
        input_method: str = "text",
    ) -> dict[str, Any]:
        sess = self._require_owned_session(session_id)
        if sess.get("execution_state") == "closed":
            raise ValueError("Explicitly resume this closed session before sending.")
        control_method = str(sess["control_method"])
        controller = self._controller_for(control_method, str(sess.get("external_session_id") or ""))
        req_id = request_id or str(uuid.uuid4())
        ext_id = str(sess.get("external_session_id") or "")

        # Persist outbox row BEFORE dispatch; reject/short-circuit duplicate request_id.
        self.db.create_outbox_item(
            request_id=req_id,
            session_id=session_id,
            prompt_text=prompt,
            status="draft",
            expected_provider=str(sess["provider"]),
            expected_external_session_id=ext_id,
            input_method=input_method,
        )
        claimed, outbox_item = self.db.claim_outbox_for_submission(req_id)
        if not claimed:
            return {
                "duplicate": True,
                "request_id": req_id,
                "outbox": outbox_item,
                "session": self.db.get_session(session_id),
            }

        self.db.update_session(
            session_id,
            execution_state="running",
            controller_instance_id=getattr(controller, "instance_id", ""),
        )

        try:
            result = controller.submit_turn(
                ext_id,
                prompt,
                client_user_message_id=req_id,
                cwd=sess.get("cwd") or None,
                model=sess.get("model") or None,
            )
        except UncertainDeliveryError as exc:
            self.db.transition_outbox_status(
                req_id,
                "unknown",
                error_text=str(exc),
            )
            self.db.update_session(
                session_id,
                execution_state="disconnected",
                current_turn_id="",
            )
            raise
        except ControllerError as exc:
            self.db.transition_outbox_status(
                req_id,
                "failed",
                error_text=str(exc),
            )
            self.db.update_session(
                session_id,
                execution_state="failed",
                current_turn_id="",
            )
            raise

        # Persist discovered external_session_id (e.g. first turn on walk-cli-resume)
        resolved_ext_id = result.external_session_id or ext_id
        next_state = "interrupted" if result.status == "interrupted" else "idle"
        self.db.update_session(
            session_id,
            external_session_id=resolved_ext_id,
            execution_state=next_state,
            current_turn_id="",
        )

        turn_id = result.turn_id or req_id
        user_source_id = f"codex:user:turn:{turn_id}"
        assistant_source_id = f"codex:turn:{turn_id}"

        self.db.transition_outbox_status(req_id, "queued")
        outbox_confirmed = self.db.transition_outbox_status(
            req_id,
            "confirmed",
            confirmed_source_message_id=user_source_id,
        )

        user_msg = self.db.append_message(
            session_id=session_id,
            role="user",
            markdown_text=prompt,
            source_message_id=user_source_id,
            is_authoritative=True,
            turn_id=turn_id,
            ignore_duplicate=True,
        )

        assistant_msg: Optional[dict[str, Any]] = None
        if result.final_text:
            silent_mode = (
                self.playback is not None and self.playback.get_default_mode() == "silent"
            )
            assistant_msg = self.db.append_message(
                session_id=session_id,
                role="assistant",
                markdown_text=result.final_text,
                speech_text=clean_for_speech(result.final_text),
                source_message_id=assistant_source_id,
                is_authoritative=True,
                playback_eligible=True,
                auto_enqueue_playback=not silent_mode,
                turn_id=turn_id,
                ignore_duplicate=True,
            )
            if assistant_msg is not None and self.playback is not None and not silent_mode:
                try:
                    self.playback.ensure_segments(assistant_msg["id"])
                except Exception:
                    pass

        return {
            "duplicate": False,
            "request_id": req_id,
            "turn_id": turn_id,
            "status": result.status,
            "outbox": outbox_confirmed,
            "user_message": user_msg,
            "assistant_message": assistant_msg,
            "result": result,
            "session": self.db.get_session(session_id),
        }

    def interrupt_turn(self, session_id: str, turn_id: Optional[str] = None) -> None:
        sess = self._require_owned_session(session_id)
        controller = self._controller_for(str(sess["control_method"]), str(sess.get("external_session_id") or ""))
        ext_id = str(sess.get("external_session_id") or "")
        target_turn_id = turn_id or str(sess.get("current_turn_id") or "")
        if not target_turn_id:
            try:
                status = controller.get_status(ext_id)
                target_turn_id = status.current_turn_id
            except ControllerError:
                pass
        self.db.update_session(session_id, execution_state="interrupting")
        controller.interrupt_turn(ext_id, target_turn_id)

    def steer_turn(
        self,
        session_id: str,
        prompt: str,
        *,
        expected_turn_id: Optional[str] = None,
        request_id: Optional[str] = None,
        input_method: str = "text",
    ) -> str:
        sess = self._require_owned_session(session_id)
        controller = self._controller_for(str(sess["control_method"]), str(sess.get("external_session_id") or ""))
        ext_id = str(sess.get("external_session_id") or "")
        target_turn_id = expected_turn_id or str(sess.get("current_turn_id") or "")
        if not target_turn_id:
            try:
                target_turn_id = controller.get_status(ext_id).current_turn_id
            except ControllerError:
                pass
        if not target_turn_id and getattr(controller.capabilities, "steer", False):
            raise ControllerError("No active turn_id available for steer_turn.")

        req_id = request_id or str(uuid.uuid4())
        self.db.create_outbox_item(
            request_id=req_id,
            session_id=session_id,
            prompt_text=prompt,
            status="draft",
            expected_provider=str(sess["provider"]),
            expected_external_session_id=ext_id,
            input_method=input_method,
        )
        claimed, _ = self.db.claim_outbox_for_submission(req_id)
        if not claimed:
            return target_turn_id

        try:
            steered_turn_id = controller.steer_turn(
                ext_id,
                target_turn_id,
                prompt,
                client_user_message_id=req_id,
            )
        except UnsupportedCapabilityError as exc:
            self.db.transition_outbox_status(req_id, "failed", error_text=str(exc))
            raise
        except UncertainDeliveryError as exc:
            self.db.transition_outbox_status(req_id, "unknown", error_text=str(exc))
            raise
        except ControllerError as exc:
            self.db.transition_outbox_status(req_id, "failed", error_text=str(exc))
            raise

        self.db.transition_outbox_status(req_id, "queued")
        self.db.transition_outbox_status(req_id, "confirmed")
        return steered_turn_id

    def get_status(self, session_id: str) -> ControllerSessionInfo:
        sess = self._require_owned_session(session_id)
        controller = self._controller_for(str(sess["control_method"]), str(sess.get("external_session_id") or ""))
        return controller.get_status(str(sess.get("external_session_id") or ""))

    def get_history(self, session_id: str) -> list[dict[str, Any]]:
        sess = self._require_owned_session(session_id)
        controller = self._controller_for(str(sess["control_method"]), str(sess.get("external_session_id") or ""))
        return controller.get_history(str(sess.get("external_session_id") or ""))

    def close_session(self, session_id: str) -> None:
        sess = self._require_owned_session(session_id)
        controller = self._controller_for(str(sess["control_method"]), str(sess.get("external_session_id") or ""))
        ext_id = str(sess.get("external_session_id") or "")
        if ext_id:
            controller.close_session(ext_id)
        self.db.update_session(session_id, execution_state="closed", current_turn_id="")

    def shutdown(self) -> None:
        with self._pool_lock:
            controllers = list(self._by_thread.values())
            self._by_thread.clear()
        for ctrl in (self.app_server, self.cli_controller, *controllers):
            try:
                ctrl.shutdown()
            except Exception:
                pass
