"""Direct Codex CLI fallback controller (`codex exec` / `codex exec resume`)."""

from __future__ import annotations

import json
import queue
import re
import subprocess
import threading
import uuid
from typing import Any, Callable, Iterator, Optional

_SECRET_PATTERN = re.compile(
    r"(?i)(bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S+)"
)


def _sanitize_stderr(text: str) -> str:
    return _SECRET_PATTERN.sub("[REDACTED]", text or "")

from .base import (
    ControllerCapabilities,
    ControllerError,
    ControllerEvent,
    ControllerSessionInfo,
    ControllerTurnResult,
    SessionController,
    UncertainDeliveryError,
    UnsupportedCapabilityError,
)
from .codex_app_server import find_codex_executable


class CodexCliController(SessionController):
    """Fallback controller using `codex exec` and `codex exec resume <UUID>`."""

    control_method = "walk-cli-resume"
    capabilities = ControllerCapabilities(
        streaming=True,
        interrupt=True,
        steer=False,
        approvals=False,
        multi_session=True,
        restart_recovery=True,
    )

    def __init__(
        self,
        *,
        executable_path: Optional[str] = None,
        popen_factory: Optional[Callable[..., Any]] = None,
        turn_timeout_sec: float = 240.0,
    ) -> None:
        self._explicit_executable = executable_path
        self._popen_factory = popen_factory or subprocess.Popen
        self._turn_timeout_sec = float(turn_timeout_sec)
        self.instance_id = f"codex-cli-{uuid.uuid4().hex[:12]}"

        self._lock = threading.RLock()
        self._sessions: dict[str, ControllerSessionInfo] = {}
        self._active_procs: dict[str, Any] = {}
        self._interrupted_sessions: set[str] = set()
        self._events: queue.Queue[ControllerEvent] = queue.Queue()

    def create_session(
        self,
        cwd: str,
        model: Optional[str] = None,
        **kwargs: Any,
    ) -> ControllerSessionInfo:
        info = ControllerSessionInfo(
            external_session_id="",
            cwd=cwd,
            model=model or "",
            state="idle",
            controller_instance_id=self.instance_id,
        )
        return info

    def resume_session(
        self,
        external_session_id: str,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ControllerSessionInfo:
        if not external_session_id:
            raise ValueError("external_session_id is required for resume_session (never --last)")
        with self._lock:
            existing = self._sessions.get(external_session_id)
            resolved_cwd = cwd or (existing.cwd if existing else "")
            resolved_model = model if model is not None else (existing.model if existing else "")
            info = ControllerSessionInfo(
                external_session_id=external_session_id,
                cwd=resolved_cwd,
                model=resolved_model,
                state="idle",
                controller_instance_id=self.instance_id,
            )
            self._sessions[external_session_id] = info
            return info

    def submit_turn(
        self,
        external_session_id: str,
        prompt: str,
        *,
        client_user_message_id: Optional[str] = None,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ControllerTurnResult:
        exe = find_codex_executable(self._explicit_executable)
        with self._lock:
            existing = self._sessions.get(external_session_id) if external_session_id else None
            resolved_cwd = cwd or (existing.cwd if existing else "") or "."
            resolved_model = model if model is not None else (existing.model if existing else "")

        if external_session_id:
            if external_session_id.startswith("-"):
                raise ControllerError("Invalid external session ID.")
            cmd = [exe, "exec", "resume", "--json", "--skip-git-repo-check"]
            if resolved_model:
                cmd.extend(["-m", resolved_model])
            cmd.extend(["--", external_session_id, prompt])
        else:
            cmd = [exe, "exec", "--json", "--skip-git-repo-check", "-C", resolved_cwd]
            if resolved_model:
                cmd.extend(["-m", resolved_model])
            cmd.extend(["--", prompt])

        proc = self._popen_factory(
            cmd,
            cwd=resolved_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
        )

        session_key = external_session_id or "__pending__"
        turn_id = client_user_message_id or str(uuid.uuid4())
        with self._lock:
            self._active_procs[session_key] = proc
            self._interrupted_sessions.discard(session_key)
            if external_session_id:
                self._interrupted_sessions.discard(external_session_id)
                if external_session_id in self._sessions:
                    self._sessions[external_session_id].state = "running"
                    self._sessions[external_session_id].current_turn_id = turn_id

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.terminate()
            except Exception:
                pass

        timer = threading.Timer(self._turn_timeout_sec, _on_timeout)
        timer.daemon = True
        timer.start()

        discovered_thread_id = external_session_id
        discovered_turn_id = turn_id
        last_agent_text = ""
        error_text = ""
        stderr_tail = ""

        try:
            stdout = getattr(proc, "stdout", None)
            if stdout is not None:
                for raw_line in stdout:
                    line = raw_line.strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ev_type = str(obj.get("type") or "")
                    if ev_type == "thread.started" and obj.get("thread_id"):
                        discovered_thread_id = str(obj["thread_id"])
                        with self._lock:
                            if session_key != discovered_thread_id and session_key in self._active_procs:
                                self._active_procs[discovered_thread_id] = proc
                    elif ev_type in ("turn.started", "turn.completed") and obj.get("turn_id"):
                        discovered_turn_id = str(obj["turn_id"])
                    elif ev_type == "item.completed":
                        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
                        if item.get("type") == "agent_message" and item.get("text"):
                            last_agent_text = str(item["text"])
                            self._events.put(
                                ControllerEvent(
                                    event_type="agent_message_completed",
                                    external_session_id=discovered_thread_id,
                                    turn_id=discovered_turn_id,
                                    text=last_agent_text,
                                    phase="final_answer",
                                    payload=obj,
                                )
                            )
                    elif ev_type in ("task_complete", "agent_message") and obj.get("text"):
                        last_agent_text = str(obj["text"])
                    elif ev_type == "error":
                        error_text = str(obj.get("message") or obj.get("error") or "Codex CLI error")

            returncode = proc.wait()
            stderr = getattr(proc, "stderr", None)
            if stderr is not None:
                try:
                    stderr_tail = stderr.read().strip()[-400:]
                except Exception:
                    stderr_tail = ""
        finally:
            timer.cancel()
            with self._lock:
                self._active_procs.pop(session_key, None)
                if discovered_thread_id:
                    self._active_procs.pop(discovered_thread_id, None)

        was_interrupted = False
        with self._lock:
            was_interrupted = (
                session_key in self._interrupted_sessions
                or discovered_thread_id in self._interrupted_sessions
            )
            self._interrupted_sessions.discard(session_key)
            self._interrupted_sessions.discard(discovered_thread_id)

            target_id = discovered_thread_id or external_session_id
            if target_id:
                info = self._sessions.get(target_id)
                if info is None:
                    info = ControllerSessionInfo(
                        external_session_id=target_id,
                        cwd=resolved_cwd,
                        model=resolved_model,
                        controller_instance_id=self.instance_id,
                    )
                    self._sessions[target_id] = info
                info.current_turn_id = ""
                if timed_out.is_set():
                    info.state = "disconnected"
                elif was_interrupted:
                    info.state = "interrupted"
                elif returncode != 0 or error_text:
                    info.state = "failed"
                else:
                    info.state = "idle"

        if timed_out.is_set():
            raise UncertainDeliveryError(
                f"Codex CLI timed out after {self._turn_timeout_sec}s; delivery uncertain."
            )

        if was_interrupted:
            return ControllerTurnResult(
                external_session_id=discovered_thread_id,
                turn_id=discovered_turn_id,
                status="interrupted",
                final_text=last_agent_text,
                error_text="Interrupted by user.",
            )

        safe_stderr = _sanitize_stderr(stderr_tail)
        if returncode != 0 or (error_text and not last_agent_text):
            raise ControllerError(
                error_text or f"Codex CLI exited with code {returncode}: {safe_stderr}"
            )

        if not last_agent_text:
            raise ControllerError(f"Codex CLI returned no message (code {returncode}): {safe_stderr}")

        return ControllerTurnResult(
            external_session_id=discovered_thread_id,
            turn_id=discovered_turn_id,
            status="completed",
            final_text=last_agent_text,
        )

    def get_status(self, external_session_id: str) -> ControllerSessionInfo:
        with self._lock:
            info = self._sessions.get(external_session_id)
            if info is None:
                raise ControllerError(f"Unknown session in CodexCliController: {external_session_id!r}")
            return ControllerSessionInfo(
                external_session_id=info.external_session_id,
                cwd=info.cwd,
                model=info.model,
                state=info.state,
                current_turn_id=info.current_turn_id,
                controller_instance_id=info.controller_instance_id,
                metadata=dict(info.metadata),
            )

    def get_history(self, external_session_id: str) -> list[dict[str, Any]]:
        return []

    def stream_events(
        self,
        external_session_id: Optional[str] = None,
    ) -> Iterator[ControllerEvent]:
        buffered: list[ControllerEvent] = []
        requeue: list[ControllerEvent] = []
        while True:
            try:
                ev = self._events.get_nowait()
            except queue.Empty:
                break
            if external_session_id is None or ev.external_session_id == external_session_id:
                buffered.append(ev)
            else:
                requeue.append(ev)
        for ev in requeue:
            self._events.put(ev)
        return iter(buffered)

    def interrupt_turn(self, external_session_id: str, turn_id: str) -> None:
        with self._lock:
            proc = self._active_procs.get(external_session_id)
            if proc is None and len(self._active_procs) == 1:
                proc = next(iter(self._active_procs.values()))
            self._interrupted_sessions.add(external_session_id)
            info = self._sessions.get(external_session_id)
            if info is not None:
                info.state = "interrupting"
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def steer_turn(
        self,
        external_session_id: str,
        expected_turn_id: str,
        prompt: str,
        *,
        client_user_message_id: Optional[str] = None,
    ) -> str:
        raise UnsupportedCapabilityError(
            "CodexCliController does not support turn/steer; use walk-app-server."
        )

    def close_session(self, external_session_id: str) -> None:
        with self._lock:
            info = self._sessions.get(external_session_id)
            if info is not None:
                info.state = "closed"
                info.current_turn_id = ""

    def shutdown(self) -> None:
        with self._lock:
            procs = list(self._active_procs.values())
            self._active_procs.clear()
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
