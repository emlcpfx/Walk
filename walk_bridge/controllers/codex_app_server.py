"""Direct Codex App Server controller over stdio NDJSON JSON-RPC."""

from __future__ import annotations

import itertools
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from .base import (
    ControllerCapabilities,
    ControllerError,
    ControllerEvent,
    ControllerSessionInfo,
    ControllerState,
    ControllerTurnResult,
    SessionController,
    UncertainDeliveryError,
)

APPROVAL_REQUEST_METHODS: frozenset[str] = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "item/tool/requestUserInput",
        "mcpServer/elicitation/request",
        "applyPatchApproval",
        "execCommandApproval",
    }
)

_CREDENTIAL_REDACT_RE = re.compile(
    r"(?i)(bearer\s+[a-z0-9._\-]+|sk-[a-z0-9]{12,}|api[_-]?key\s*[:=]\s*[^\s,;]+)"
)


def _sanitize_stderr_line(line: str) -> str:
    return _CREDENTIAL_REDACT_RE.sub("[REDACTED]", line.rstrip("\r\n"))


def find_codex_executable(explicit_path: Optional[str] = None) -> str:
    """Locate `codex.exe` using explicit override, env, config.toml, WindowsApps, or PATH."""
    if explicit_path:
        return explicit_path

    env_cli = os.environ.get("WALK_CODEX_CLI", "").strip()
    if env_cli and Path(env_cli).exists():
        return env_cli

    cfg_toml = Path.home() / ".codex" / "config.toml"
    if cfg_toml.exists():
        try:
            text = cfg_toml.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+)['\"]", text)
            if m and Path(m.group(1)).exists():
                return m.group(1)
        except OSError:
            pass

    winapps = Path(r"C:\Program Files\WindowsApps")
    if winapps.exists():
        matches = sorted(winapps.glob("OpenAI.Codex_*/app/resources/codex.exe"), reverse=True)
        if matches:
            return str(matches[0])

    for candidate in ("codex.exe", "codex.cmd", "codex"):
        found = shutil.which(candidate)
        if found:
            return found

    raise RuntimeError("Codex CLI ('codex.exe') not found.")


@dataclass
class _PendingRequest:
    request_id: int
    method: str
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Optional[dict[str, Any]] = None
    disconnected: bool = False


@dataclass
class _TurnTracker:
    thread_id: str
    turn_id: str
    done_event: threading.Event = field(default_factory=threading.Event)
    status: str = "inProgress"
    final_parts: list[str] = field(default_factory=list)
    partial_parts: list[str] = field(default_factory=list)
    commentary_parts: list[str] = field(default_factory=list)
    deltas_by_item: dict[str, list[str]] = field(default_factory=dict)
    item_phases: dict[str, str] = field(default_factory=dict)
    error_text: str = ""
    disconnected: bool = False
    raw_turn: dict[str, Any] = field(default_factory=dict)


class CodexAppServerController(SessionController):
    """Manages a persistent `codex.exe app-server --stdio` subprocess."""

    control_method = "walk-app-server"
    capabilities = ControllerCapabilities(
        streaming=True,
        interrupt=True,
        steer=True,
        approvals=True,
        multi_session=True,
        restart_recovery=True,
    )

    def __init__(
        self,
        *,
        executable_path: Optional[str] = None,
        extra_args: Optional[list[str]] = None,
        popen_factory: Optional[Callable[..., Any]] = None,
        request_timeout_sec: float = 30.0,
        turn_timeout_sec: float = 300.0,
        max_pending_requests: int = 256,
        stderr_buffer_lines: int = 200,
        client_name: str = "walk-voice-bridge",
        client_version: str = "0.1.0",
        client_title: str = "Walk Voice Bridge",
    ) -> None:
        self._explicit_executable = executable_path
        self._extra_args = list(extra_args or [])
        self._popen_factory = popen_factory or subprocess.Popen
        self._request_timeout_sec = float(request_timeout_sec)
        self._turn_timeout_sec = float(turn_timeout_sec)
        self._max_pending_requests = int(max_pending_requests)
        self._client_name = client_name
        self._client_version = client_version
        self._client_title = client_title

        self.instance_id = f"codex-app-{uuid.uuid4().hex[:12]}"
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._startup_lock = threading.RLock()
        self._attached: set[str] = set()
        self._releasing = False
        self._id_counter = itertools.count(1)

        self._proc: Optional[Any] = None
        self._initialized = False
        self._shutting_down = False
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None

        self._pending_requests: dict[int | str, _PendingRequest] = {}
        self._sessions: dict[str, ControllerSessionInfo] = {}
        self._turn_trackers: dict[tuple[str, str], _TurnTracker] = {}
        self._stderr_ring: deque[str] = deque(maxlen=max(1, stderr_buffer_lines))
        self._events: queue.Queue[ControllerEvent] = queue.Queue()
        self._listeners: list[Callable[[ControllerEvent], None]] = []

    @property
    def stderr_lines(self) -> list[str]:
        with self._lock:
            return list(self._stderr_ring)

    def add_event_listener(self, listener: Callable[[ControllerEvent], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def _emit_event(self, event: ControllerEvent) -> None:
        self._events.put(event)
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                pass

    def _ensure_started(self) -> None:
        # Serialize initialization without blocking the RPC reader's state lock.
        with self._startup_lock:
            self._start_process()

    def _start_process(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return
            if self._proc is not None and self._proc.poll() is not None:
                self._cleanup_process_locked()

            exe = find_codex_executable(self._explicit_executable)
            cmd = [exe, *self._extra_args, "app-server", "--stdio"]
            self._shutting_down = False
            self._initialized = False
            self._attached.clear()
            self._proc = self._popen_factory(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                encoding="utf-8",
                errors="replace",
            )
            self._stdout_thread = threading.Thread(
                target=self._stdout_reader_loop,
                args=(self._proc,),
                name=f"{self.instance_id}-stdout",
                daemon=True,
            )
            self._stderr_thread = threading.Thread(
                target=self._stderr_reader_loop,
                args=(self._proc,),
                name=f"{self.instance_id}-stderr",
                daemon=True,
            )
            self._stdout_thread.start()
            self._stderr_thread.start()

        # Perform exact verified initialize -> initialized handshake outside lock.
        init_params = {
            "clientInfo": {
                "name": self._client_name,
                "version": self._client_version,
                "title": self._client_title,
            },
            "capabilities": {
                "experimentalApi": False,
            },
        }
        self._send_request("initialize", init_params, allow_before_init=True)
        self._send_notification("initialized")
        with self._lock:
            self._initialized = True

    def _cleanup_process_locked(self) -> None:
        self._initialized = False
        self._proc = None

    def _send_json_line(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise UncertainDeliveryError("Codex app-server process is not running.")
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError as exc:
                raise UncertainDeliveryError(f"Failed writing to Codex app-server stdin: {exc}") from exc

    def _send_notification(self, method: str, params: Optional[dict[str, Any]] = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send_json_line(msg)

    def _send_request(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
        allow_before_init: bool = False,
    ) -> Any:
        with self._lock:
            if not allow_before_init and not self._initialized:
                raise ControllerError("CodexAppServerController is not initialized.")
            if len(self._pending_requests) >= self._max_pending_requests:
                raise ControllerError(
                    f"Pending request limit ({self._max_pending_requests}) exceeded."
                )
            req_id = next(self._id_counter)
            pending = _PendingRequest(request_id=req_id, method=method)
            self._pending_requests[req_id] = pending

        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        try:
            self._send_json_line(payload)
        except Exception:
            with self._lock:
                self._pending_requests.pop(req_id, None)
            raise

        wait_sec = self._request_timeout_sec if timeout is None else timeout
        if not pending.event.wait(wait_sec):
            with self._lock:
                self._pending_requests.pop(req_id, None)
            raise UncertainDeliveryError(
                f"Timed out waiting for response to {method!r} (id={req_id})."
            )

        if pending.disconnected:
            raise UncertainDeliveryError(
                f"Codex app-server disconnected while awaiting {method!r} (id={req_id})."
            )
        if pending.error is not None:
            err = pending.error
            msg = str(err.get("message") or err)
            code = err.get("code")
            raise ControllerError(f"Codex RPC error ({code}) in {method}: {msg}")
        return pending.result

    def _stdout_reader_loop(self, proc: Any) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            return
        try:
            for raw_line in stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._dispatch_incoming(msg)
        finally:
            self._handle_process_disconnect(proc)

    def _stderr_reader_loop(self, proc: Any) -> None:
        stderr = getattr(proc, "stderr", None)
        if stderr is None:
            return
        for raw_line in stderr:
            sanitized = _sanitize_stderr_line(raw_line)
            if sanitized:
                with self._lock:
                    self._stderr_ring.append(sanitized)

    def _handle_process_disconnect(self, proc: Any) -> None:
        events_to_emit: list[ControllerEvent] = []
        with self._lock:
            if self._proc is not proc or self._releasing:
                return
            self._initialized = False
            for pending in self._pending_requests.values():
                pending.disconnected = True
                pending.event.set()
            self._pending_requests.clear()

            for tracker in self._turn_trackers.values():
                tracker.disconnected = True
                tracker.status = "unknown"
                tracker.done_event.set()

            for sid, info in self._sessions.items():
                if info.state not in ("closed", "failed", "interrupted"):
                    info.state = "disconnected"
                    info.current_turn_id = ""
                    events_to_emit.append(
                        ControllerEvent(
                            event_type="session_disconnected",
                            external_session_id=sid,
                            state="disconnected",
                        )
                    )
        for ev in events_to_emit:
            self._emit_event(ev)

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = isinstance(msg.get("method"), str)

        # 1. Response to a client->server request
        if has_id and not has_method:
            req_id = msg["id"]
            with self._lock:
                pending = self._pending_requests.pop(req_id, None)
            if pending is not None:
                if "error" in msg and msg["error"] is not None:
                    pending.error = dict(msg["error"]) if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                else:
                    pending.result = msg.get("result")
                pending.event.set()
            return

        # 2. Server->client request (approvals / user input / elicitation)
        if has_id and has_method:
            method = str(msg["method"])
            req_id = msg["id"]
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            thread_id = str(params.get("threadId") or params.get("conversationId") or "")
            turn_id = str(params.get("turnId") or "")
            item_id = str(params.get("itemId") or "")
            with self._lock:
                info = self._sessions.get(thread_id)
                if info is not None:
                    info.state = "waiting_for_approval"
                    info.pending_approvals.append(
                        {
                            "request_id": req_id,
                            "method": method,
                            "turn_id": turn_id,
                            "item_id": item_id,
                            "params": params,
                        }
                    )
            self._emit_event(
                ControllerEvent(
                    event_type="approval_requested",
                    external_session_id=thread_id,
                    turn_id=turn_id,
                    item_id=item_id,
                    state="waiting_for_approval",
                    request_id=req_id,
                    approval_method=method,
                    payload=params,
                )
            )
            return

        # 3. Server->client notification
        if has_method:
            self._handle_notification(str(msg["method"]), msg.get("params") or {})

    def _handle_notification(self, method: str, params: Any) -> None:
        if not isinstance(params, dict):
            params = {}
        thread_id = str(params.get("threadId") or "")

        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            turn_id = str(turn.get("id") or "")
            with self._lock:
                info = self._sessions.get(thread_id)
                if info is not None:
                    if info.state != "waiting_for_approval" and not info.pending_approvals:
                        info.state = "running"
                    info.current_turn_id = turn_id
            self._emit_event(
                ControllerEvent(
                    event_type="turn_started",
                    external_session_id=thread_id,
                    turn_id=turn_id,
                    state="running",
                    payload=params,
                )
            )
            return

        if method == "item/agentMessage/delta":
            turn_id = str(params.get("turnId") or "")
            item_id = str(params.get("itemId") or "")
            delta = str(params.get("delta") or "")
            with self._lock:
                tracker = (
                    self._turn_trackers.setdefault(
                        (thread_id, turn_id),
                        _TurnTracker(thread_id=thread_id, turn_id=turn_id),
                    )
                    if thread_id and turn_id
                    else None
                )
                if tracker is not None and item_id:
                    tracker.deltas_by_item.setdefault(item_id, []).append(delta)
            self._emit_event(
                ControllerEvent(
                    event_type="agent_message_delta",
                    external_session_id=thread_id,
                    turn_id=turn_id,
                    item_id=item_id,
                    text=delta,
                    payload=params,
                )
            )
            return

        if method == "item/completed":
            turn_id = str(params.get("turnId") or "")
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            item_id = str(item.get("id") or "")
            item_type = str(item.get("type") or "")
            if item_type == "agentMessage":
                phase = str(item.get("phase") or "")
                text = str(item.get("text") or "")
                with self._lock:
                    tracker = (
                        self._turn_trackers.setdefault(
                            (thread_id, turn_id),
                            _TurnTracker(thread_id=thread_id, turn_id=turn_id),
                        )
                        if thread_id and turn_id
                        else None
                    )
                    if tracker is not None:
                        if item_id:
                            tracker.item_phases[item_id] = phase
                            if not text and item_id in tracker.deltas_by_item:
                                text = "".join(tracker.deltas_by_item[item_id])
                        if text:
                            if phase == "final_answer":
                                tracker.final_parts.append(text)
                            elif phase == "commentary":
                                tracker.commentary_parts.append(text)
                            else:
                                tracker.partial_parts.append(text)
                self._emit_event(
                    ControllerEvent(
                        event_type="agent_message_completed",
                        external_session_id=thread_id,
                        turn_id=turn_id,
                        item_id=item_id,
                        text=text,
                        phase=phase,
                        payload=params,
                    )
                )
            return

        if method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            turn_id = str(turn.get("id") or "")
            status = str(turn.get("status") or "completed")
            err = turn.get("error")
            err_text = ""
            if isinstance(err, dict):
                err_text = str(err.get("message") or err)
            elif err:
                err_text = str(err)

            next_state: ControllerState = "idle"
            if status == "interrupted":
                next_state = "interrupted"
            elif status == "failed":
                next_state = "failed"

            with self._lock:
                info = self._sessions.get(thread_id)
                if info is not None:
                    info.state = next_state
                    info.current_turn_id = ""
                tracker = (
                    self._turn_trackers.setdefault(
                        (thread_id, turn_id),
                        _TurnTracker(thread_id=thread_id, turn_id=turn_id),
                    )
                    if thread_id and turn_id
                    else None
                )
                if tracker is not None:
                    tracker.status = status
                    tracker.raw_turn = dict(turn)
                    if err_text and not tracker.error_text:
                        tracker.error_text = err_text
                    # Also extract any inline items on turn.items if item/completed wasn't emitted
                    if not tracker.final_parts and not tracker.partial_parts:
                        for item in turn.get("items") or []:
                            if isinstance(item, dict) and item.get("type") == "agentMessage":
                                itext = str(item.get("text") or "")
                                iphase = str(item.get("phase") or "")
                                if itext:
                                    if iphase == "final_answer":
                                        tracker.final_parts.append(itext)
                                    elif iphase == "commentary":
                                        tracker.commentary_parts.append(itext)
                                    else:
                                        tracker.partial_parts.append(itext)
                    tracker.done_event.set()
            self._emit_event(
                ControllerEvent(
                    event_type="turn_completed",
                    external_session_id=thread_id,
                    turn_id=turn_id,
                    state=next_state,
                    text=err_text,
                    payload=params,
                )
            )
            return

        if method == "error":
            turn_id = str(params.get("turnId") or "")
            err = params.get("error") if isinstance(params.get("error"), dict) else {}
            err_msg = str(err.get("message") or params.get("message") or "Codex error")
            will_retry = bool(params.get("willRetry", False))
            with self._lock:
                tracker = (
                    self._turn_trackers.setdefault(
                        (thread_id, turn_id),
                        _TurnTracker(thread_id=thread_id, turn_id=turn_id),
                    )
                    if thread_id and turn_id
                    else None
                )
                if tracker is not None and not will_retry:
                    tracker.error_text = err_msg
                    tracker.status = "failed"
                    tracker.done_event.set()
                info = self._sessions.get(thread_id)
                if info is not None and not will_retry:
                    info.state = "failed"
            self._emit_event(
                ControllerEvent(
                    event_type="error",
                    external_session_id=thread_id,
                    turn_id=turn_id,
                    text=err_msg,
                    payload=params,
                )
            )
            return

        if method == "thread/status/changed":
            status_val = params.get("status")
            mapped: Optional[ControllerState] = None
            if status_val == "idle":
                mapped = "idle"
            elif status_val == "active":
                mapped = "running"
            elif status_val == "systemError":
                mapped = "failed"
            with self._lock:
                info = self._sessions.get(thread_id)
                if info is not None and mapped is not None and info.state != "waiting_for_approval":
                    info.state = mapped
            self._emit_event(
                ControllerEvent(
                    event_type="thread_status_changed",
                    external_session_id=thread_id,
                    state=mapped,
                    payload=params,
                )
            )
            return

        if method == "serverRequest/resolved":
            resolved_req_id = params.get("requestId")
            with self._lock:
                info = self._sessions.get(thread_id)
                if info is not None:
                    info.pending_approvals = [
                        req for req in info.pending_approvals if req.get("request_id") != resolved_req_id
                    ]
                    if not info.pending_approvals and info.state == "waiting_for_approval":
                        info.state = "running" if info.current_turn_id else "idle"
            self._emit_event(
                ControllerEvent(
                    event_type="approval_resolved",
                    external_session_id=thread_id,
                    request_id=resolved_req_id,
                    payload=params,
                )
            )

    def create_session(
        self,
        cwd: str,
        model: Optional[str] = None,
        **kwargs: Any,
    ) -> ControllerSessionInfo:
        self._ensure_started()
        params: dict[str, Any] = {
            "cwd": cwd,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
        }
        if model:
            params["model"] = model
        for k in ("sandbox", "personality", "serviceName", "sessionStartSource", "threadSource"):
            if k in kwargs and kwargs[k] is not None:
                params[k] = kwargs[k]

        result = self._send_request("thread/start", params)
        thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(thread, dict) or not thread.get("id"):
            raise ControllerError(f"thread/start returned invalid response: {result!r}")

        thread_id = str(thread["id"])
        info = ControllerSessionInfo(
            external_session_id=thread_id,
            cwd=str(result.get("cwd") or thread.get("cwd") or cwd),
            model=str(result.get("model") or thread.get("model") or model or ""),
            state="idle",
            controller_instance_id=self.instance_id,
            metadata={"thread": thread},
        )
        with self._lock:
            self._sessions[thread_id] = info
            self._attached.add(thread_id)
        return info

    def resume_session(
        self,
        external_session_id: str,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ControllerSessionInfo:
        if not external_session_id:
            raise ValueError("external_session_id is required for resume_session")
        self._ensure_started()
        params: dict[str, Any] = {
            "threadId": external_session_id,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
        }
        if cwd:
            params["cwd"] = cwd
        if model:
            params["model"] = model

        result = self._send_request("thread/resume", params)
        thread = result.get("thread") if isinstance(result, dict) else None
        resolved_id = str((thread or {}).get("id") or "")
        if resolved_id != external_session_id:
            raise ControllerError("Codex resumed an unexpected thread. No prompt was sent.")
        info = ControllerSessionInfo(
            external_session_id=resolved_id,
            cwd=str((result or {}).get("cwd") or (thread or {}).get("cwd") or cwd or ""),
            model=str((result or {}).get("model") or (thread or {}).get("model") or model or ""),
            state="idle",
            controller_instance_id=self.instance_id,
            metadata={"thread": thread or {}},
        )
        with self._lock:
            self._sessions[resolved_id] = info
            self._attached.add(resolved_id)
        return info

    def fork_session(
        self,
        external_session_id: str,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ControllerSessionInfo:
        if not external_session_id:
            raise ValueError("external_session_id is required for fork_session")
        self._ensure_started()
        params: dict[str, Any] = {
            "threadId": external_session_id,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "excludeTurns": True,
        }
        if cwd:
            params["cwd"] = cwd
        if model:
            params["model"] = model

        result = self._send_request("thread/fork", params)
        thread = result.get("thread") if isinstance(result, dict) else None
        forked_id = str((thread or {}).get("id") or "")
        if not forked_id or forked_id == external_session_id:
            raise ControllerError("Codex fork returned an invalid thread. No prompt was sent.")
        info = ControllerSessionInfo(
            external_session_id=forked_id,
            cwd=str((result or {}).get("cwd") or (thread or {}).get("cwd") or cwd or ""),
            model=str((result or {}).get("model") or (thread or {}).get("model") or model or ""),
            state="idle",
            controller_instance_id=self.instance_id,
            metadata={"thread": thread or {}, "forked_from": external_session_id},
        )
        with self._lock:
            self._sessions[forked_id] = info
            self._attached.add(forked_id)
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
        # Attach before dispatch. Never retry a turn after a transport error.
        with self._startup_lock:
            self._ensure_started()
            with self._lock:
                attached = external_session_id in self._attached
            if not attached:
                self.resume_session(external_session_id, cwd=cwd, model=model)
        params: dict[str, Any] = {
            "threadId": external_session_id,
            "input": [{"type": "text", "text": prompt}],
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
        }
        if client_user_message_id:
            params["clientUserMessageId"] = client_user_message_id
        if cwd:
            params["cwd"] = cwd
        if model:
            params["model"] = model

        result = self._send_request("turn/start", params)
        turn = result.get("turn") if isinstance(result, dict) else None
        if not isinstance(turn, dict) or not turn.get("id"):
            raise ControllerError(f"turn/start returned invalid response: {result!r}")

        turn_id = str(turn["id"])
        with self._lock:
            tracker = self._turn_trackers.setdefault(
                (external_session_id, turn_id),
                _TurnTracker(thread_id=external_session_id, turn_id=turn_id),
            )
            info = self._sessions.get(external_session_id)
            if info is not None and not tracker.done_event.is_set():
                if info.state != "waiting_for_approval" and not info.pending_approvals:
                    info.state = "running"
                info.current_turn_id = turn_id

        # If turn/start already returned a terminal turn status
        initial_status = str(turn.get("status") or "inProgress")
        if initial_status in ("completed", "interrupted", "failed"):
            self._handle_notification("turn/completed", {"threadId": external_session_id, "turn": turn})

        completed = tracker.done_event.wait(self._turn_timeout_sec)
        with self._lock:
            self._turn_trackers.pop((external_session_id, turn_id), None)

        if not completed:
            raise UncertainDeliveryError(
                f"Timed out waiting for turn/completed (thread={external_session_id}, turn={turn_id})."
            )
        if tracker.disconnected:
            raise UncertainDeliveryError(
                f"App server disconnected before turn/completed (thread={external_session_id}, turn={turn_id})."
            )

        if tracker.final_parts:
            final_text = "\n\n".join(tracker.final_parts).strip()
        elif tracker.partial_parts:
            final_text = "\n\n".join(tracker.partial_parts).strip()
        elif tracker.deltas_by_item:
            # Fallback if streaming deltas arrived without item/completed
            non_commentary = [
                "".join(chunks)
                for iid, chunks in tracker.deltas_by_item.items()
                if tracker.item_phases.get(iid) != "commentary"
            ]
            final_text = "".join(non_commentary).strip()
        else:
            final_text = ""

        commentary_text = "\n\n".join(tracker.commentary_parts).strip()

        if tracker.status == "failed":
            raise ControllerError(tracker.error_text or "Codex turn failed.")

        return ControllerTurnResult(
            external_session_id=external_session_id,
            turn_id=turn_id,
            status=tracker.status,
            final_text=final_text,
            commentary_text=commentary_text,
            error_text=tracker.error_text,
            raw=tracker.raw_turn,
        )

    def get_status(self, external_session_id: str) -> ControllerSessionInfo:
        with self._lock:
            info = self._sessions.get(external_session_id)
            if info is None:
                raise ControllerError(f"Unknown session in controller: {external_session_id!r}")
            return ControllerSessionInfo(
                external_session_id=info.external_session_id,
                cwd=info.cwd,
                model=info.model,
                state=info.state,
                current_turn_id=info.current_turn_id,
                controller_instance_id=info.controller_instance_id,
                pending_approvals=list(info.pending_approvals),
                metadata=dict(info.metadata),
            )

    def list_desktop_threads(self):
        self._ensure_started()
        cursor = None
        while True:
            page = self._send_request("thread/list", {
                "archived": False, "limit": 100, "cursor": cursor,
                "sourceKinds": ["cli", "vscode", "appServer"],
            })
            for thread in page["data"]:
                if not thread.get("ephemeral") and not thread.get("parentThreadId"):
                    yield thread
            cursor = page.get("nextCursor")
            if not cursor:
                break

    def get_history(self, external_session_id: str) -> list[dict[str, Any]]:
        self._ensure_started()
        result = self._send_request(
            "thread/read",
            {"threadId": external_session_id, "includeTurns": True},
        )
        thread = result.get("thread") if isinstance(result, dict) else {}
        if not thread or thread.get("id") != external_session_id:
            raise ControllerError("Codex returned a different conversation.")
        turns = thread.get("turns") or []
        return list(turns)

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
        self._ensure_started()
        with self._lock:
            info = self._sessions.get(external_session_id)
            if info is not None:
                info.state = "interrupting"
        self._send_request(
            "turn/interrupt",
            {"threadId": external_session_id, "turnId": turn_id},
        )

    def steer_turn(
        self,
        external_session_id: str,
        expected_turn_id: str,
        prompt: str,
        *,
        client_user_message_id: Optional[str] = None,
    ) -> str:
        self._ensure_started()
        params: dict[str, Any] = {
            "threadId": external_session_id,
            "expectedTurnId": expected_turn_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if client_user_message_id:
            params["clientUserMessageId"] = client_user_message_id
        result = self._send_request("turn/steer", params)
        return str((result or {}).get("turnId") or expected_turn_id)

    def close_session(self, external_session_id: str) -> None:
        with self._lock:
            info = self._sessions.get(external_session_id)
            if info is not None:
                info.state = "closed"
                info.current_turn_id = ""

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True
            proc = self._proc
            self._initialized = False
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            self._handle_process_disconnect(proc)
        with self._lock:
            self._proc = None


class IdleCodexController(CodexAppServerController):
    """Dedicated to one Walk thread. Unsubscribe alone retains the writer lock."""

    def __init__(self, *, idle_seconds: float = 5.0, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._idle_seconds = idle_seconds
        self._timer: Optional[threading.Timer] = None
        self._operation = threading.RLock()

    def _arm(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
            timer = threading.Timer(self._idle_seconds, self._release)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def _release(self) -> None:
        with self._operation:
            with self._lock:
                if self._timer is not threading.current_thread():
                    return
                self._timer = None
                if self._pending_requests or any(
                    s.current_turn_id or s.pending_approvals or
                    s.state not in ("idle", "interrupted", "failed", "closed")
                    for s in self._sessions.values()
                ):
                    return
                self._releasing = True
            try:
                super().shutdown()
            finally:
                with self._lock:
                    self._attached.clear()
                    self._releasing = False

    def _handle_notification(self, method: str, params: Any) -> None:
        super()._handle_notification(method, params)
        if method in ("turn/completed", "serverRequest/resolved"):
            self._arm()

    def resume_session(self, external_session_id: str, cwd=None, model=None):
        with self._operation:
            try:
                return super().resume_session(external_session_id, cwd, model)
            finally:
                self._arm()

    def fork_session(self, external_session_id: str, cwd=None, model=None):
        with self._operation:
            try:
                return super().fork_session(external_session_id, cwd, model)
            finally:
                self._arm()

    def submit_turn(self, external_session_id: str, prompt: str, **kwargs: Any):
        # The reader and interrupt/steer RPCs remain independent of this lock.
        with self._operation:
            with self._lock:
                if self._timer:
                    self._timer.cancel()
                    self._timer = None
            try:
                return super().submit_turn(external_session_id, prompt, **kwargs)
            except UncertainDeliveryError:
                # Never stop a writer merely because turn/start timed out.
                with self._lock:
                    if self._timer and not any(t.done_event.is_set() for t in self._turn_trackers.values()):
                        self._timer.cancel()
                        self._timer = None
                raise
            except ControllerError:
                self._arm()
                raise

    def get_history(self, external_session_id: str):
        with self._operation:
            try:
                return super().get_history(external_session_id)
            finally:
                self._arm()

    def close_session(self, external_session_id: str) -> None:
        with self._operation:
            super().close_session(external_session_id)
            self._arm()

    def shutdown(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
        super().shutdown()
