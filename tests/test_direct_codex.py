"""Comprehensive offline mocked regression suite for direct Codex session ownership."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import pytest
from fastapi.testclient import TestClient

from walk_bridge.config import BridgeConfig
from walk_bridge.controllers.base import (
    ControllerError,
    UncertainDeliveryError,
    UnsupportedCapabilityError,
)
from walk_bridge.controllers.codex_app_server import (
    APPROVAL_REQUEST_METHODS,
    CodexAppServerController,
)
from walk_bridge.controllers.codex_cli import CodexCliController
from walk_bridge.database import WalkDatabase
from walk_bridge.playback import PlaybackService
from walk_bridge.router import WalkRouter
from walk_bridge.server import create_app
from walk_bridge.session_controller import DirectSessionManager


class _QueueTextStream:
    """Thread-safe line-oriented stream backed by a Queue (EOF on None)."""

    def __init__(self) -> None:
        self._q: queue.Queue[Optional[str]] = queue.Queue()
        self._closed = False

    def push_line(self, line: str) -> None:
        if not self._closed:
            self._q.put(line if line.endswith("\n") else line + "\n")

    def push_json(self, obj: dict[str, Any]) -> None:
        self.push_line(json.dumps(obj, separators=(",", ":")))

    def close_eof(self) -> None:
        if not self._closed:
            self._closed = True
            self._q.put(None)

    def __iter__(self) -> _QueueTextStream:
        return self

    def __next__(self) -> str:
        item = self._q.get()
        if item is None:
            raise StopIteration
        return item

    def read(self) -> str:
        lines: list[str] = []
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                break
            lines.append(item)
        return "".join(lines)


class _CallbackWriter(io.TextIOBase):
    """Captures written JSON lines and invokes handler per complete line."""

    def __init__(self, on_line: Callable[[str], None]) -> None:
        super().__init__()
        self._on_line = on_line
        self._buf = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._on_line(line)
        return len(s)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        super().close()


class FakeAppServerProc:
    """Mock subprocess for `codex.exe app-server --stdio`."""

    def __init__(self, handler: Callable[[FakeAppServerProc, dict[str, Any]], None]) -> None:
        self.stdout = _QueueTextStream()
        self.stderr = _QueueTextStream()
        self.stdin = _CallbackWriter(self._handle_raw_line)
        self._handler = handler
        self.received: list[dict[str, Any]] = []
        self.returncode: Optional[int] = None
        self.terminated = False
        self.killed = False

    def _handle_raw_line(self, line: str) -> None:
        msg = json.loads(line)
        self.received.append(msg)
        self._handler(self, msg)

    def poll(self) -> Optional[int]:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0
        self.stdout.close_eof()
        self.stderr.close_eof()

    def kill(self) -> None:
        self.killed = True
        self.terminate()

    def wait(self, timeout: Optional[float] = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class FakeCliProc:
    """Mock subprocess for `codex.exe exec` / `codex.exe exec resume`."""

    def __init__(
        self,
        *,
        stdout_lines: list[dict[str, Any]],
        stderr_text: str = "",
        returncode: int = 0,
        block_until_terminated: bool = False,
    ) -> None:
        self.stdout = _QueueTextStream()
        self.stderr = _QueueTextStream()
        self.returncode: Optional[int] = None
        self._final_rc = returncode
        self.terminated = False
        self._block = block_until_terminated
        self._done = threading.Event()

        for obj in stdout_lines:
            self.stdout.push_json(obj)
        if not block_until_terminated:
            self.stdout.close_eof()
        if stderr_text:
            self.stderr.push_line(stderr_text)
        self.stderr.close_eof()

    def poll(self) -> Optional[int]:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self.stdout.close_eof()
        self._done.set()

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout: Optional[float] = None) -> int:
        if self._block:
            self._done.wait(timeout=timeout or 5.0)
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode


class _DummyTts:
    audio_dir = None

    def synthesize(self, *args: Any, **kwargs: Any) -> Any:
        return None


def _make_default_app_handler(
    *,
    thread_counter_start: int = 1,
    turn_counter_start: int = 1,
    emit_commentary: bool = False,
    markdown_reply: str = "Final **Markdown** answer.",
) -> Callable[[FakeAppServerProc, dict[str, Any]], None]:
    state = {"thread_n": thread_counter_start - 1, "turn_n": turn_counter_start - 1}
    lock = threading.Lock()

    def _handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {
                        "codexHome": "C:/Users/test/.codex",
                        "platformFamily": "windows",
                        "platformOs": "windows",
                        "userAgent": "codex-cli/0.171.0-alpha.13.2",
                    },
                }
            )
            return
        if method == "initialized":
            return
        if method == "thread/start":
            with lock:
                state["thread_n"] += 1
                tid = f"00000000-0000-4000-8000-00000000000{state['thread_n']}"
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid, "cwd": params.get("cwd", "")},
                        "cwd": params.get("cwd", ""),
                        "model": params.get("model", "gpt-5.4"),
                        "approvalPolicy": params.get("approvalPolicy"),
                        "approvalsReviewer": params.get("approvalsReviewer"),
                    },
                }
            )
            return
        if method == "thread/resume":
            tid = params["threadId"]
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {
                        "thread": {"id": tid, "cwd": params.get("cwd", "D:/repo")},
                        "cwd": params.get("cwd", "D:/repo"),
                        "model": params.get("model", "gpt-5.4"),
                    },
                }
            )
            return
        if method == "turn/start":
            tid = params["threadId"]
            with lock:
                state["turn_n"] += 1
                turn_id = f"turn-{state['turn_n']}"
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}},
                }
            )
            proc.stdout.push_json(
                {"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}}
            )
            if emit_commentary:
                proc.stdout.push_json(
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": {
                                "id": f"item-comm-{turn_id}",
                                "type": "agentMessage",
                                "phase": "commentary",
                                "text": "Thinking through files...",
                            },
                        },
                    }
                )
            proc.stdout.push_json(
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "itemId": f"item-final-{turn_id}",
                        "delta": markdown_reply,
                    },
                }
            )
            proc.stdout.push_json(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "item": {
                            "id": f"item-final-{turn_id}",
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "text": markdown_reply,
                        },
                    },
                }
            )
            proc.stdout.push_json(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": tid,
                        "turn": {"id": turn_id, "status": "completed", "items": []},
                    },
                }
            )
            return
        if method == "thread/read":
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {
                        "thread": {
                            "id": params["threadId"],
                            "turns": [{"id": "turn-1", "status": "completed", "items": []}],
                        }
                    },
                }
            )
            return
        if method == "turn/interrupt":
            proc.stdout.push_json({"id": req_id, "result": {}})
            return
        if method == "turn/steer":
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {"turnId": params.get("expectedTurnId", "turn-1")},
                }
            )

    return _handler


# 1. Initialization handshake & 11. Process termination
def test_app_server_initialization_handshake_and_shutdown() -> None:
    procs: list[FakeAppServerProc] = []

    def factory(cmd: list[str], **kwargs: Any) -> FakeAppServerProc:
        assert cmd == ["mock-codex.exe", "app-server", "--stdio"]
        p = FakeAppServerProc(_make_default_app_handler())
        procs.append(p)
        return p

    ctrl = CodexAppServerController(executable_path="mock-codex.exe", popen_factory=factory)
    info = ctrl.create_session("D:/Work/repo", model="gpt-5.4")
    assert info.external_session_id.startswith("00000000-")

    proc = procs[0]
    assert proc.received[0] == {
        "id": 1,
        "method": "initialize",
        "params": {
            "clientInfo": {
                "name": "walk-voice-bridge",
                "version": "0.1.0",
                "title": "Walk Voice Bridge",
            },
            "capabilities": {"experimentalApi": False},
        },
    }
    assert proc.received[1] == {"method": "initialized"}
    assert proc.received[2]["method"] == "thread/start"
    assert proc.received[2]["params"]["approvalPolicy"] == "on-request"
    assert proc.received[2]["params"]["approvalsReviewer"] == "user"

    ctrl.shutdown()
    assert proc.terminated is True


# 2. Request/response ID correlation & 3. Interleaved notifications
def test_request_id_correlation_and_interleaved_notifications() -> None:
    def handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            proc.stdout.push_json({"id": req_id, "result": {"platformOs": "windows"}})
        elif method == "thread/start":
            # Interleave unrelated notification BEFORE response
            proc.stdout.push_json(
                {
                    "method": "thread/status/changed",
                    "params": {"threadId": "other-thread", "status": "idle"},
                }
            )
            proc.stdout.push_json(
                {
                    "id": req_id,
                    "result": {"thread": {"id": f"thread-for-{req_id}", "cwd": "D:/repo"}},
                }
            )
        elif method == "thread/read":
            # Delay response slightly so out-of-order responses can happen
            def _reply() -> None:
                time.sleep(0.03 if params_id(msg) == "A" else 0.005)
                proc.stdout.push_json(
                    {
                        "id": req_id,
                        "result": {"thread": {"id": params_id(msg), "turns": [{"id": params_id(msg)}]}},
                    }
                )

            threading.Thread(target=_reply, daemon=True).start()

    def params_id(m: dict[str, Any]) -> str:
        return str((m.get("params") or {}).get("threadId") or "")

    ctrl = CodexAppServerController(
        executable_path="mock-codex.exe",
        popen_factory=lambda *a, **kw: FakeAppServerProc(handler),
    )
    ctrl.create_session("D:/repo")

    results: dict[str, Any] = {}
    t1 = threading.Thread(target=lambda: results.__setitem__("A", ctrl.get_history("A")))
    t2 = threading.Thread(target=lambda: results.__setitem__("B", ctrl.get_history("B")))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert results["A"] == [{"id": "A"}]
    assert results["B"] == [{"id": "B"}]
    ctrl.shutdown()


# 4. Multiple simultaneous conversations without blocking
def test_multiple_simultaneous_conversations() -> None:
    def handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            proc.stdout.push_json({"id": req_id, "result": {}})
        elif method == "thread/start":
            proc.stdout.push_json(
                {"id": req_id, "result": {"thread": {"id": params["cwd"], "cwd": params["cwd"]}}}
            )
        elif method == "turn/start":
            tid = params["threadId"]
            turn_id = f"turn-{tid}"
            proc.stdout.push_json({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})

            def _finish() -> None:
                # Slow down thread-1 so thread-2 finishes first
                time.sleep(0.05 if tid == "D:/p1" else 0.005)
                proc.stdout.push_json(
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": {
                                "id": f"item-{tid}",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": f"reply-{tid}",
                            },
                        },
                    }
                )
                proc.stdout.push_json(
                    {
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}},
                    }
                )

            threading.Thread(target=_finish, daemon=True).start()

    ctrl = CodexAppServerController(
        executable_path="mock-codex.exe",
        popen_factory=lambda *a, **kw: FakeAppServerProc(handler),
    )
    s1 = ctrl.create_session("D:/p1")
    s2 = ctrl.create_session("D:/p2")

    out: dict[str, str] = {}
    t1 = threading.Thread(
        target=lambda: out.__setitem__("1", ctrl.submit_turn(s1.external_session_id, "p1").final_text)
    )
    t2 = threading.Thread(
        target=lambda: out.__setitem__("2", ctrl.submit_turn(s2.external_session_id, "p2").final_text)
    )
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert out == {"1": "reply-D:/p1", "2": "reply-D:/p2"}
    ctrl.shutdown()


# 5. Ownership routing, 6. Explicit UUID resume, 7. cwd continuity, 8. Verbatim prompt
def test_ownership_routing_explicit_uuid_cwd_and_verbatim_prompt(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    app_procs: list[FakeAppServerProc] = []
    cli_cmds: list[tuple[list[str], str]] = []

    def app_factory(cmd: list[str], **kwargs: Any) -> FakeAppServerProc:
        p = FakeAppServerProc(_make_default_app_handler(emit_commentary=True))
        app_procs.append(p)
        return p

    def cli_factory(cmd: list[str], **kwargs: Any) -> FakeCliProc:
        cli_cmds.append((list(cmd), str(kwargs.get("cwd") or "")))
        return FakeCliProc(
            stdout_lines=[
                {"type": "thread.started", "thread_id": "11111111-1111-4111-8111-111111111111"},
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "CLI reply"},
                },
            ]
        )

    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(executable_path="mock-codex.exe", popen_factory=app_factory),
        cli_controller=CodexCliController(executable_path="mock-codex.exe", popen_factory=cli_factory),
    )

    # App-server session
    s_app = mgr.create_session(cwd="D:/Work/app-proj", model="gpt-5.4", control_method="walk-app-server")
    raw_prompt = "Explain why this function returns None.\nKeep all details."
    res_app = mgr.submit_turn(s_app["id"], raw_prompt, request_id="req-app-1")
    assert res_app["user_message"]["markdown_text"] == raw_prompt
    assert res_app["assistant_message"]["markdown_text"] == "Final **Markdown** answer."

    turn_start_req = [m for m in app_procs[0].received if m.get("method") == "turn/start"][0]
    assert turn_start_req["params"]["input"] == [{"type": "text", "text": raw_prompt}]
    assert "35 words" not in turn_start_req["params"]["input"][0]["text"].lower()

    # CLI-resume session: first turn uses `exec -C`, second turn uses `exec resume <UUID>` (never --last)
    s_cli = mgr.create_session(cwd="D:/Work/cli-proj", model="gpt-5.4", control_method="walk-cli-resume")
    mgr.submit_turn(s_cli["id"], "First CLI prompt", request_id="req-cli-1")
    mgr.submit_turn(s_cli["id"], "Second CLI prompt", request_id="req-cli-2")

    cmd1, cwd1 = cli_cmds[0]
    cmd2, cwd2 = cli_cmds[1]
    assert cmd1[:6] == ["mock-codex.exe", "exec", "--json", "--skip-git-repo-check", "-C", "D:/Work/cli-proj"]
    assert cmd1[-1] == "First CLI prompt"
    assert cwd1 == "D:/Work/cli-proj"
    assert "--last" not in cmd2
    assert cmd2[:4] == ["mock-codex.exe", "exec", "resume", "--json"]
    assert "11111111-1111-4111-8111-111111111111" in cmd2
    assert cmd2[-1] == "Second CLI prompt"
    assert cwd2 == "D:/Work/cli-proj"

    mgr.shutdown()


# 9. Duplicate request_id prevention
def test_duplicate_request_id_is_never_dispatched_twice(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    app_procs: list[FakeAppServerProc] = []

    def app_factory(cmd: list[str], **kwargs: Any) -> FakeAppServerProc:
        p = FakeAppServerProc(_make_default_app_handler())
        app_procs.append(p)
        return p

    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(executable_path="mock-codex.exe", popen_factory=app_factory),
        cli_controller=CodexCliController(executable_path="mock-codex.exe"),
    )
    sess = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")
    first = mgr.submit_turn(sess["id"], "Hello", request_id="dedupe-req-1")
    second = mgr.submit_turn(sess["id"], "Hello", request_id="dedupe-req-1")

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    turn_starts = [m for m in app_procs[0].received if m.get("method") == "turn/start"]
    assert len(turn_starts) == 1
    mgr.shutdown()


# 10. Unknown delivery on disconnect/timeout (no auto-retry, no controller switch)
def test_unknown_delivery_on_disconnect_no_retry_no_switch(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")

    def handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            proc.stdout.push_json({"id": req_id, "result": {}})
        elif method == "thread/start":
            proc.stdout.push_json({"id": req_id, "result": {"thread": {"id": "t-drop", "cwd": "D:/repo"}}})
        elif method == "turn/start":
            # Simulate abrupt EOF / disconnect before response
            proc.stdout.close_eof()

    cli_called = False

    def cli_factory(*a: Any, **kw: Any) -> FakeCliProc:
        nonlocal cli_called
        cli_called = True
        return FakeCliProc(stdout_lines=[])

    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(handler),
            request_timeout_sec=1.0,
        ),
        cli_controller=CodexCliController(executable_path="mock-codex.exe", popen_factory=cli_factory),
    )
    sess = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")
    with pytest.raises(UncertainDeliveryError):
        mgr.submit_turn(sess["id"], "Did you get this?", request_id="req-drop-1")

    outbox = db.get_outbox_item("req-drop-1")
    assert outbox is not None
    assert outbox["status"] == "unknown"
    reloaded = db.get_session(sess["id"])
    assert reloaded is not None
    assert reloaded["control_method"] == "walk-app-server"
    assert reloaded["execution_state"] == "disconnected"
    assert cli_called is False
    mgr.shutdown()


# 12. Controller restart recovery (re-attaches via resume_session without duplicating Walk session)
def test_controller_restart_recovery_preserves_session_and_history(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    mgr1 = DirectSessionManager(
        db,
        app_server=CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(_make_default_app_handler()),
        ),
    )
    sess = mgr1.create_session(cwd="D:/repo", control_method="walk-app-server")
    mgr1.submit_turn(sess["id"], "Turn 1", request_id="req-r1")
    mgr1.shutdown()

    # Simulate process restart with a fresh DirectSessionManager + CodexAppServerController
    app_procs2: list[FakeAppServerProc] = []

    def factory2(cmd: list[str], **kwargs: Any) -> FakeAppServerProc:
        p = FakeAppServerProc(_make_default_app_handler(turn_counter_start=2))
        app_procs2.append(p)
        return p

    mgr2 = DirectSessionManager(
        db,
        app_server=CodexAppServerController(executable_path="mock-codex.exe", popen_factory=factory2),
    )
    resumed = mgr2.resume_session(sess["id"])
    assert resumed["id"] == sess["id"]
    assert resumed["external_session_id"] == sess["external_session_id"]
    assert resumed["execution_state"] == "idle"
    assert len(db.list_sessions()) == 1

    resume_msgs = [m for m in app_procs2[0].received if m.get("method") == "thread/resume"]
    assert len(resume_msgs) == 1
    assert resume_msgs[0]["params"]["threadId"] == sess["external_session_id"]

    mgr2.submit_turn(sess["id"], "Turn 2", request_id="req-r2")
    assert db.count_messages(sess["id"]) == 4  # 2 user + 2 assistant, zero duplicates
    mgr2.shutdown()


# 13. Native error propagation & 14. Unsupported capability on CLI
def test_native_error_and_unsupported_steer_on_cli(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")

    def err_handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            proc.stdout.push_json({"id": req_id, "result": {}})
        elif method == "thread/start":
            proc.stdout.push_json({"id": req_id, "result": {"thread": {"id": "t-err", "cwd": "D:/repo"}}})
        elif method == "turn/start":
            proc.stdout.push_json(
                {"id": req_id, "error": {"code": -32000, "message": "Model overloaded"}}
            )

    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(err_handler),
        ),
        cli_controller=CodexCliController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeCliProc(
                stdout_lines=[
                    {"type": "thread.started", "thread_id": "cli-uuid-1"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                ]
            ),
        ),
    )
    s_app = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")
    with pytest.raises(ControllerError, match="Model overloaded"):
        mgr.submit_turn(s_app["id"], "Run", request_id="req-err-1")
    assert db.get_outbox_item("req-err-1")["status"] == "failed"

    s_cli = mgr.create_session(cwd="D:/repo", control_method="walk-cli-resume")
    mgr.submit_turn(s_cli["id"], "Start CLI", request_id="req-cli-start")
    with pytest.raises(UnsupportedCapabilityError):
        mgr.steer_turn(s_cli["id"], "Steer attempt", expected_turn_id="t1", request_id="req-steer-fail")
    mgr.shutdown()


# 15. Approval request -> waiting_for_approval (never auto-approved)
def test_approval_request_never_auto_approved_and_sets_waiting_state(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    procs: list[FakeAppServerProc] = []

    def handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            proc.stdout.push_json({"id": req_id, "result": {}})
        elif method == "thread/start":
            proc.stdout.push_json({"id": req_id, "result": {"thread": {"id": "t-appr", "cwd": "D:/repo"}}})
        elif method == "turn/start":
            proc.stdout.push_json({"id": req_id, "result": {"turn": {"id": "turn-a1", "status": "inProgress"}}})
            # Server sends approval request
            proc.stdout.push_json(
                {
                    "id": 9001,
                    "method": "item/commandExecution/requestApproval",
                    "params": {
                        "threadId": "t-appr",
                        "turnId": "turn-a1",
                        "itemId": "cmd-1",
                        "command": "rm -rf build",
                    },
                }
            )

    def factory(cmd: list[str], **kwargs: Any) -> FakeAppServerProc:
        p = FakeAppServerProc(handler)
        procs.append(p)
        return p

    ctrl = CodexAppServerController(
        executable_path="mock-codex.exe",
        popen_factory=factory,
        turn_timeout_sec=0.25,
    )
    mgr = DirectSessionManager(db, app_server=ctrl)
    sess = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")

    # Submit in background thread so we can inspect waiting_for_approval while turn is paused
    def _run() -> None:
        try:
            mgr.submit_turn(sess["id"], "Clean build", request_id="req-appr-1")
        except UncertainDeliveryError:
            pass

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    deadline = time.time() + 2.0
    while time.time() < deadline:
        cur = db.get_session(sess["id"])
        if cur and cur["execution_state"] == "waiting_for_approval":
            break
        time.sleep(0.01)

    cur = db.get_session(sess["id"])
    assert cur is not None
    assert cur["execution_state"] == "waiting_for_approval"

    status = ctrl.get_status("t-appr")
    assert status.state == "waiting_for_approval"
    assert len(status.pending_approvals) == 1
    assert status.pending_approvals[0]["method"] in APPROVAL_REQUEST_METHODS

    # Verify NO approval response was sent automatically by client
    client_replies = [m for m in procs[0].received if "id" in m and m["id"] == 9001]
    assert client_replies == []

    events = list(ctrl.stream_events("t-appr"))
    assert any(ev.event_type == "approval_requested" for ev in events)
    t.join(timeout=2.0)
    mgr.shutdown()


# 16. Active-turn interrupt & 17. Active-turn steer
def test_active_turn_interrupt_and_steer(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    procs: list[FakeAppServerProc] = []

    def handler(proc: FakeAppServerProc, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            proc.stdout.push_json({"id": req_id, "result": {}})
        elif method == "thread/start":
            proc.stdout.push_json({"id": req_id, "result": {"thread": {"id": "t-live", "cwd": "D:/repo"}}})
        elif method == "turn/start":
            proc.stdout.push_json({"id": req_id, "result": {"turn": {"id": "turn-live-1", "status": "inProgress"}}})
            proc.stdout.push_json(
                {"method": "turn/started", "params": {"threadId": "t-live", "turn": {"id": "turn-live-1"}}}
            )
        elif method == "turn/steer":
            proc.stdout.push_json({"id": req_id, "result": {"turnId": params["expectedTurnId"]}})
        elif method == "turn/interrupt":
            proc.stdout.push_json({"id": req_id, "result": {}})
            proc.stdout.push_json(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "t-live",
                        "turn": {"id": params["turnId"], "status": "interrupted", "items": []},
                    },
                }
            )

    def factory(cmd: list[str], **kwargs: Any) -> FakeAppServerProc:
        p = FakeAppServerProc(handler)
        procs.append(p)
        return p

    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(executable_path="mock-codex.exe", popen_factory=factory),
    )
    sess = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")

    turn_holder: dict[str, Any] = {}
    t = threading.Thread(
        target=lambda: turn_holder.__setitem__("res", mgr.submit_turn(sess["id"], "Long task", request_id="req-live")),
        daemon=True,
    )
    t.start()

    deadline = time.time() + 2.0
    while time.time() < deadline:
        cur = db.get_session(sess["id"])
        if cur and cur["current_turn_id"] == "turn-live-1":
            break
        time.sleep(0.01)

    steered_id = mgr.steer_turn(sess["id"], "Focus on tests only", request_id="req-steer-1")
    assert steered_id == "turn-live-1"

    mgr.interrupt_turn(sess["id"])
    t.join(timeout=3.0)

    assert turn_holder["res"]["status"] == "interrupted"
    assert db.get_session(sess["id"])["execution_state"] == "interrupted"

    steer_reqs = [m for m in procs[0].received if m.get("method") == "turn/steer"]
    assert len(steer_reqs) == 1
    assert steer_reqs[0]["params"]["expectedTurnId"] == "turn-live-1"
    assert steer_reqs[0]["params"]["input"] == [{"type": "text", "text": "Focus on tests only"}]
    mgr.shutdown()


# 18. Native+transcript dedupe, 19. Complete Markdown preservation, 20. Single playback queue item
def test_native_and_transcript_dedupe_markdown_and_single_playback(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    playback = PlaybackService(db, _DummyTts())
    rich_md = "# Heading\n\n- Item 1\n- Item 2\n\n```python\nprint('hello')\n```\n\nSee [docs](https://example.com)."

    mgr = DirectSessionManager(
        db,
        playback=playback,
        app_server=CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(
                _make_default_app_handler(markdown_reply=rich_md)
            ),
        ),
    )
    sess = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")
    res = mgr.submit_turn(sess["id"], "Give me markdown", request_id="req-md-1")
    turn_id = res["turn_id"]

    # Complete Markdown preserved verbatim
    assert res["assistant_message"]["markdown_text"] == rich_md
    assert res["assistant_message"]["source_message_id"] == f"codex:turn:{turn_id}"

    # Exactly one playback_queue item
    pq = db.list_playback_queue()
    assert len(pq) == 1
    assert pq[0]["message_id"] == res["assistant_message"]["id"]

    # Simulate SessionWatcher ingesting the exact same turn from rollout-*.jsonl
    inserted, stale = db.ingest_messages_and_advance_cursor_with_status(
        source_path="C:/Users/test/.codex/sessions/2026/12/27/rollout.jsonl",
        session_id=sess["id"],
        provider="codex",
        byte_offset=1024,
        file_size=1024,
        mtime_ns=123456,
        messages=[
            {
                "role": "user",
                "markdown_text": "Give me markdown",
                "source_message_id": f"codex:user:turn:{turn_id}",
                "turn_id": turn_id,
            },
            {
                "role": "assistant",
                "markdown_text": rich_md,
                "speech_text": "Heading Item 1",
                "source_message_id": f"codex:turn:{turn_id}",
                "is_authoritative": True,
                "playback_eligible": True,
                "turn_id": turn_id,
            },
        ],
    )
    assert inserted == []
    assert stale is False
    assert db.count_messages(sess["id"]) == 2
    assert len(db.list_playback_queue()) == 1
    mgr.shutdown()


# 21. Existing lpm behavior unchanged & 22. Refusal to take over external/lpm session
def test_refuses_external_and_lpm_sessions_while_allowing_coexistence(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(_make_default_app_handler()),
        ),
    )

    ext_sess = db.create_session(
        provider="codex",
        external_session_id="desktop-uuid-1",
        source="discovered",
        control_method="external-read-only",
        title="Codex Desktop",
    )
    lpm_sess = db.create_session(
        provider="claude",
        external_session_id="lpm-uuid-1",
        source="bridge",
        control_method="lpm",
        title="LPM Claude",
    )

    for forbidden_id in (ext_sess["id"], lpm_sess["id"]):
        with pytest.raises(PermissionError):
            mgr.submit_turn(forbidden_id, "Take over")
        with pytest.raises(PermissionError):
            mgr.resume_session(forbidden_id)
        with pytest.raises(PermissionError):
            mgr.interrupt_turn(forbidden_id)
        with pytest.raises(PermissionError):
            mgr.steer_turn(forbidden_id, "Steer")
        with pytest.raises(PermissionError):
            mgr.close_session(forbidden_id)

    # Direct session coexists cleanly
    direct = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")
    assert len(db.list_sessions()) == 3
    assert db.get_session(lpm_sess["id"])["control_method"] == "lpm"
    assert db.get_session(direct["id"])["control_method"] == "walk-app-server"
    mgr.shutdown()


# 23. No production DB mutation
def test_direct_codex_tests_never_touch_real_walk_db(isolated_config: BridgeConfig) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    real_db = repo_root / "data" / "walk.db"
    existed_before = real_db.exists()
    stat_before = (real_db.stat().st_mtime_ns, real_db.stat().st_size) if existed_before else None

    db = WalkDatabase(isolated_config.db_path)
    mgr = DirectSessionManager(
        db,
        app_server=CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(_make_default_app_handler()),
        ),
    )
    sess = mgr.create_session(cwd="D:/repo", control_method="walk-app-server")
    mgr.submit_turn(sess["id"], "Isolated check", request_id="req-iso-1")
    mgr.shutdown()

    if existed_before:
        assert (real_db.stat().st_mtime_ns, real_db.stat().st_size) == stat_before
    else:
        assert not real_db.exists()


def _create_authed_test_app(
    isolated_config: BridgeConfig,
    capsys: pytest.CaptureFixture[str],
    *,
    app_server_handler: Optional[Callable[[FakeAppServerProc, dict[str, Any]], None]] = None,
    cli_popen_factory: Optional[Callable[..., Any]] = None,
):
    app = create_app(isolated_config)
    captured = capsys.readouterr().out
    match = re.search(r"Password:\s+(\S+)", captured)
    assert match is not None, "Expected create_app to print generated Basic Auth password"
    password = match.group(1)
    headers = {
        "Authorization": "Basic " + base64.b64encode(f"walk:{password}".encode()).decode()
    }
    router: WalkRouter = app.state.router
    router.direct.app_server = CodexAppServerController(
        executable_path="mock-codex.exe",
        popen_factory=lambda *a, **kw: FakeAppServerProc(
            app_server_handler or _make_default_app_handler()
        ),
    )
    router.direct.app_server.add_event_listener(router.direct._on_controller_event)
    if cli_popen_factory is not None:
        router.direct.cli_controller = CodexCliController(
            executable_path="mock-codex.exe",
            popen_factory=cli_popen_factory,
        )
    return app, router, headers


def test_router_wires_direct_manager_lazily_and_routes_owned_turns(
    isolated_config: BridgeConfig,
) -> None:
    async def _run() -> None:
        router = WalkRouter(isolated_config)
        assert isinstance(router.direct, DirectSessionManager)
        assert router.direct.app_server._proc is None  # Lazy: no codex.exe spawned on init

        router.direct.app_server = CodexAppServerController(
            executable_path="mock-codex.exe",
            popen_factory=lambda *a, **kw: FakeAppServerProc(_make_default_app_handler()),
        )
        router.direct.app_server.add_event_listener(router.direct._on_controller_event)

        sess = router.direct.create_session(cwd="D:/repo", control_method="walk-app-server")
        out = await router.handle_text_turn(
            "Hello via router",
            speak=False,
            session_id=sess["id"],
            request_id="req-router-1",
        )
        assert out.error == ""
        assert out.session_id == sess["id"]
        assert out.reply_text == "Final **Markdown** answer."

        msgs = router.store.get_messages(sess["id"])
        assert len(msgs) == 2
        assert msgs[0]["role"] == "user"
        assert msgs[1]["role"] == "assistant"

        await router.shutdown()

    asyncio.run(_run())


def test_direct_http_routes_auth_crud_turns_interrupt_steer_and_ownership(
    isolated_config: BridgeConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, router, headers = _create_authed_test_app(
        isolated_config,
        capsys,
        cli_popen_factory=lambda *a, **kw: FakeCliProc(
            stdout_lines=[
                {"type": "thread.started", "thread_id": "cli-thread-1"},
                {"type": "turn.started", "turn_id": "cli-turn-1"},
                {
                    "type": "item.completed",
                    "item": {"id": "i1", "type": "agent_message", "text": "CLI reply."},
                },
                {"type": "turn.completed"},
            ]
        ),
    )

    with TestClient(app) as client:
        # 1. Basic Auth enforcement (401 when missing)
        assert client.post("/api/direct/sessions", json={"cwd": "D:/repo"}).status_code == 401
        assert client.get("/api/direct/sessions/missing").status_code == 401

        # 2. Create walk-app-server session
        create_resp = client.post(
            "/api/direct/sessions",
            json={"cwd": "D:/repo", "control_method": "walk-app-server", "title": "Direct App"},
            headers=headers,
        )
        assert create_resp.status_code == 200
        sess = create_resp.json()["session"]
        sid = sess["id"]
        assert sess["control_method"] == "walk-app-server"

        # 3. Submit pinned turn
        turn_resp = client.post(
            f"/api/direct/sessions/{sid}/turns",
            json={"prompt": "Inspect files", "request_id": "http-req-1", "input_method": "text"},
            headers=headers,
        )
        assert turn_resp.status_code == 200
        turn_data = turn_resp.json()
        assert turn_data["duplicate"] is False
        assert turn_data["assistant_message"]["markdown_text"] == "Final **Markdown** answer."

        # 4. Duplicate request_id returns 409 Conflict
        dup_resp = client.post(
            f"/api/direct/sessions/{sid}/turns",
            json={"prompt": "Inspect files", "request_id": "http-req-1"},
            headers=headers,
        )
        assert dup_resp.status_code == 409

        # 5. Missing session returns 404
        assert (
            client.post(
                "/api/direct/sessions/nonexistent/turns",
                json={"prompt": "Hello"},
                headers=headers,
            ).status_code
            == 404
        )

        # 6. Status + capabilities + ownership metadata
        status_resp = client.get(f"/api/direct/sessions/{sid}", headers=headers)
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["session"]["control_method"] == "walk-app-server"
        assert status_body["capabilities"]["interrupt"] is True
        assert status_body["capabilities"]["steer"] is True
        assert status_body["status"]["external_session_id"] == sess["external_session_id"]

        # 7. Paginated messages from SQLite
        msgs_resp = client.get(f"/api/direct/sessions/{sid}/messages?limit=1", headers=headers)
        assert msgs_resp.status_code == 200
        assert len(msgs_resp.json()["messages"]) == 1

        msgs_all = client.get(f"/api/direct/sessions/{sid}/messages?limit=10", headers=headers)
        assert msgs_all.status_code == 200
        assert len(msgs_all.json()["messages"]) == 2

        # 8. Interrupt on walk-app-server
        intr_resp = client.post(f"/api/direct/sessions/{sid}/interrupt", headers=headers)
        assert intr_resp.status_code == 200
        assert intr_resp.json()["ok"] is True

        # 9. Steer with no active turn returns 409; with active turn returns 200
        steer_idle = client.post(
            f"/api/direct/sessions/{sid}/steer",
            json={"prompt": "Focus on tests"},
            headers=headers,
        )
        assert steer_idle.status_code == 409

        router.store.db.update_session(sid, execution_state="running", current_turn_id="turn-active-1")
        steer_active = client.post(
            f"/api/direct/sessions/{sid}/steer",
            json={"prompt": "Focus on tests", "request_id": "steer-req-1"},
            headers=headers,
        )
        assert steer_active.status_code == 200
        assert steer_active.json()["ok"] is True

        # 10. walk-cli-resume returns 501 on steer (UnsupportedCapabilityError)
        cli_create = client.post(
            "/api/direct/sessions",
            json={"cwd": "D:/repo", "control_method": "walk-cli-resume"},
            headers=headers,
        )
        assert cli_create.status_code == 200
        cli_sid = cli_create.json()["session"]["id"]
        cli_steer = client.post(
            f"/api/direct/sessions/{cli_sid}/steer",
            json={"prompt": "Cannot steer CLI"},
            headers=headers,
        )
        assert cli_steer.status_code == 501

        # 11. Refusal (403) when trying to hijack an lpm-owned session
        lpm_sess = router.store.db.create_session(
            provider="claude",
            external_session_id="lpm-uuid-http-1",
            source="bridge",
            control_method="lpm",
            title="LPM Claude",
        )
        lpm_id = lpm_sess["id"]
        assert (
            client.post(
                f"/api/direct/sessions/{lpm_id}/turns",
                json={"prompt": "Hijack"},
                headers=headers,
            ).status_code
            == 403
        )
        assert client.get(f"/api/direct/sessions/{lpm_id}", headers=headers).status_code == 403
        assert client.get(f"/api/direct/sessions/{lpm_id}/messages", headers=headers).status_code == 403
        assert client.post(f"/api/direct/sessions/{lpm_id}/interrupt", headers=headers).status_code == 403
        assert (
            client.post(
                f"/api/direct/sessions/{lpm_id}/steer",
                json={"prompt": "Hijack steer"},
                headers=headers,
            ).status_code
            == 403
        )


def test_first_http_followup_resumes_once_after_restart(isolated_config, capsys):
    app, router, headers = _create_authed_test_app(isolated_config, capsys)
    with TestClient(app, headers=headers) as client:
        created = client.post("/api/text-turn", json={"text": "new Codex session", "speak": False}).json()
        sid = created["session_id"]
        session = router.store.db.get_session(sid)
        assert session["control_method"] == "walk-app-server"
        url = f"/api/direct/sessions/{sid}/turns"
        assert client.post(url, json={"prompt": "First"}).status_code == 200

    app, router, headers = _create_authed_test_app(
        isolated_config, capsys, app_server_handler=_make_default_app_handler(turn_counter_start=2)
    )
    with TestClient(app, headers=headers) as client:
        assert client.post(url, json={"prompt": "Second"}).status_code == 200
        response = client.post("/api/text-turn", json={"text": "Third", "session_id": sid, "speak": True})
        assert response.json()["reply_text"] == "Final **Markdown** answer."
        assert not response.json()["audio_url"]
        calls = router.direct.app_server._proc.received
        assert [m["method"] for m in calls if m["method"] in ("thread/resume", "turn/start")] == [
            "thread/resume", "turn/start", "turn/start"
        ]
        assert all(m["params"]["threadId"] == session["external_session_id"]
                   for m in calls if m["method"] in ("thread/resume", "turn/start"))
        assert router.store.db.count_messages(sid) == 6
        assert len(router.store.db.list_playback_queue()) == 3


def test_resume_rejects_different_thread_before_dispatch():
    def handler(proc, msg):
        if msg.get("method") == "thread/resume":
            proc.stdout.push_json({"id": msg["id"], "result": {"thread": {"id": "wrong"}}})
        else:
            default(proc, msg)
    default = _make_default_app_handler()
    ctrl = CodexAppServerController(executable_path="mock-codex.exe",
                                    popen_factory=lambda *a, **kw: FakeAppServerProc(handler))
    try:
        with pytest.raises(ControllerError, match="unexpected thread"):
            ctrl.submit_turn("original", "hello")
        assert not any(m.get("method") == "turn/start" for m in ctrl._proc.received)
    finally:
        ctrl.shutdown()


def test_idle_release_preserves_status_and_resumes_exact_thread():
    from walk_bridge.controllers.codex_app_server import IdleCodexController

    procs = []
    handler = _make_default_app_handler()
    def spawn(*args, **kwargs):
        procs.append(FakeAppServerProc(handler))
        return procs[-1]

    ctrl = IdleCodexController(executable_path="mock-codex.exe", popen_factory=spawn,
                               idle_seconds=0.05)
    try:
        tid = ctrl.create_session("D:/repo").external_session_id
        ctrl.submit_turn(tid, "first")
        deadline = time.monotonic() + 3
        while ctrl._proc is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ctrl._proc is None
        assert ctrl.get_status(tid).state == "idle"
        ctrl.submit_turn(tid, "second")
        calls = [m for m in procs[1].received if m.get("method") in
                 ("thread/resume", "thread/start", "turn/start")]
        assert [m["method"] for m in calls] == ["thread/resume", "turn/start"]
        assert all(m["params"]["threadId"] == tid for m in calls)
    finally:
        ctrl.shutdown()


def test_idle_release_skips_approval_and_isolates_other_sessions(tmp_path):
    db = WalkDatabase(tmp_path / "walk.db")
    mgr = DirectSessionManager(db)
    try:
        a = mgr._controller_for("walk-app-server", "a")
        b = mgr._controller_for("walk-app-server", "b")
        assert a is not b
        assert mgr._controller_for("walk-app-server", "a") is a
        for ctrl in (a, b):
            ctrl._explicit_executable = "mock-codex.exe"
            ctrl._popen_factory = lambda *args, **kwargs: FakeAppServerProc(_make_default_app_handler())
            ctrl._idle_seconds = 0.05
        with a._operation, b._operation:
            a.resume_session("a")
            b.resume_session("b")
            b._sessions["b"].pending_approvals.append({"request_id": 1})
            timers = (a._timer, b._timer)
        for timer in timers:
            timer.join(2)
            assert not timer.is_alive()
        assert a._proc is None
        assert b._proc is not None
    finally:
        mgr.shutdown()
