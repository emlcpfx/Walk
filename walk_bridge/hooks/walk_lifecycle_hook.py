"""Repo-local Walk lifecycle hook for Codex, Claude Code, and Antigravity.

Reads lifecycle hook JSON from stdin plus `LPM_PANE_ID`, `LPM_PROJECT_NAME`,
and `LPM_SESSION_ID` (or fallback terminal instance ID env vars), atomically
writes a per-pane Walk lifecycle registration JSON file under
`data/lifecycle-bindings/<provider>_<pane_id>.json`, and optionally reports or
clears per-pane status via `lpm-cli.exe` when `--report-lpm-status` is passed.

Never install or modify global hooks from this module automatically.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..lpm_client import DEFAULT_LIFECYCLE_BINDINGS_DIR, DEFAULT_LPM_EXE, normalize_lpm_provider

_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_EVENT_NORMALIZATION: dict[str, tuple[str, str, bool, str, str]] = {
    # raw_lower -> (normalized_event, agent_state, active, lpm_value, lpm_color)
    "sessionstart": ("SessionStart", "idle", True, "Ready", "blue"),
    "session_start": ("SessionStart", "idle", True, "Ready", "blue"),
    "start": ("SessionStart", "idle", True, "Ready", "blue"),
    "resume": ("Resume", "idle", True, "Ready", "blue"),
    "sessionresume": ("Resume", "idle", True, "Ready", "blue"),
    "session_resume": ("Resume", "idle", True, "Ready", "blue"),
    "turnstart": ("TurnStart", "working", True, "Running", "blue"),
    "turn_start": ("TurnStart", "working", True, "Running", "blue"),
    "preinvocation": ("TurnStart", "working", True, "Running", "blue"),
    "userpromptsubmit": ("TurnStart", "working", True, "Running", "blue"),
    "working": ("TurnStart", "working", True, "Running", "blue"),
    "waiting": ("Waiting", "waiting", True, "Waiting", "yellow"),
    "needsinput": ("Waiting", "waiting", True, "Waiting", "yellow"),
    "needs_input": ("Waiting", "waiting", True, "Waiting", "yellow"),
    "stop": ("Stop", "idle", True, "Done", "green"),
    "turncomplete": ("Stop", "idle", True, "Done", "green"),
    "turn_complete": ("Stop", "idle", True, "Done", "green"),
    "agent-turn-complete": ("Stop", "idle", True, "Done", "green"),
    "afteragent": ("Stop", "idle", True, "Done", "green"),
    "sessionend": ("SessionEnd", "ended", False, "", ""),
    "session_end": ("SessionEnd", "ended", False, "", ""),
    "exit": ("SessionEnd", "ended", False, "", ""),
    "stopsession": ("SessionEnd", "ended", False, "", ""),
}

_STATUS_PREFIX = {
    "codex": "codex",
    "claude": "claude_code",
    "antigravity-cli": "agy",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_stem(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or not _SAFE_STEM_RE.match(text):
        return ""
    return text


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
    try:
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _resolve_provider(
    payload: Mapping[str, Any],
    *,
    provider_override: Optional[str],
    pane_id: str,
) -> str:
    raw = str(
        provider_override
        or payload.get("provider")
        or payload.get("agent")
        or ""
    ).strip()
    transcript_path = str(
        payload.get("transcriptPath") or payload.get("transcript_path") or ""
    ).strip()
    norm_tp = transcript_path.replace("\\", "/").lower()

    if raw:
        norm = normalize_lpm_provider(raw)
        if norm in ("antigravity-cli", "antigravity-desktop"):
            if norm_tp and "antigravity-cli" not in norm_tp:
                return "antigravity-desktop"
            if not pane_id:
                return "antigravity-desktop"
            return "antigravity-cli"
        return norm

    if "conversationId" in payload or "conversation_id" in payload or "antigravity" in norm_tp:
        if "antigravity-cli" in norm_tp and pane_id:
            return "antigravity-cli"
        return "antigravity-desktop"
    if "thread_id" in payload or "threadId" in payload or ".codex" in norm_tp:
        return "codex"
    if ".claude" in norm_tp:
        return "claude"
    return ""


def _resolve_event(
    payload: Mapping[str, Any],
    *,
    event_override: Optional[str],
) -> tuple[str, str, bool, str, str]:
    raw = str(
        event_override
        or payload.get("hookEventName")
        or payload.get("hook_event_name")
        or payload.get("event_type")
        or payload.get("event")
        or payload.get("type")
        or ""
    ).strip()
    if not raw:
        return ("SessionStart", "idle", True, "Ready", "blue")
    key = raw.lower().replace(" ", "")
    if key in _EVENT_NORMALIZATION:
        return _EVENT_NORMALIZATION[key]
    return (raw, "unknown", True, "", "")


def _status_key_for(provider: str, pane_id: str, external_session_id: str) -> str:
    prefix = _STATUS_PREFIX.get(provider, f"walk_{provider}")
    return f"{prefix}_{pane_id}__{external_session_id}"


def _invoke_lpm_status(
    *,
    lpm_exe: Path,
    clear: bool,
    status_key: str,
    status_value: str,
    color: str,
    env: Mapping[str, str],
) -> bool:
    if not status_key or not lpm_exe.exists():
        return False
    if clear:
        cmd = [str(lpm_exe), "clear-status", status_key]
    else:
        if not status_value:
            return False
        cmd = [str(lpm_exe), "set-status", status_key, status_value, "--color", color or "blue"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=3.0,
            env=dict(env),
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def process_lifecycle_event(
    payload: Mapping[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    bindings_dir: Optional[Path] = None,
    lpm_exe: Optional[Path] = None,
    provider_override: Optional[str] = None,
    event_override: Optional[str] = None,
    report_lpm_status: bool = False,
) -> dict[str, Any]:
    """Process one lifecycle hook payload and return a structured summary."""
    active_env = env if env is not None else os.environ
    pane_id = _sanitize_stem(active_env.get("LPM_PANE_ID"))
    project = str(active_env.get("LPM_PROJECT_NAME") or "").strip()
    terminal_instance_id = str(
        active_env.get("LPM_TERMINAL_INSTANCE_ID")
        or active_env.get("LPM_SESSION_ID")
        or active_env.get("WT_SESSION")
        or active_env.get("TERM_SESSION_ID")
        or ""
    ).strip()
    if not terminal_instance_id and pane_id:
        proc_token = str(
            active_env.get("LPM_PTY_PID")
            or active_env.get("LPM_PROCESS_ID")
            or ""
        ).strip()
        if proc_token:
            terminal_instance_id = f"{pane_id}:{proc_token}"

    provider = _resolve_provider(payload, provider_override=provider_override, pane_id=pane_id)
    ext_sid = _sanitize_stem(
        payload.get("external_session_id")
        or payload.get("sessionId")
        or payload.get("session_id")
        or payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("threadId")
        or payload.get("thread_id")
        or active_env.get("LPM_AGENT_SESSION_ID")
    )
    event_type, agent_state, active, lpm_value, lpm_color = _resolve_event(
        payload, event_override=event_override
    )

    target_dir = Path(bindings_dir) if bindings_dir else Path(
        active_env.get("WALK_LIFECYCLE_BINDINGS_DIR") or DEFAULT_LIFECYCLE_BINDINGS_DIR
    )
    resolved_lpm = Path(lpm_exe) if lpm_exe else Path(
        active_env.get("WALK_LPM_EXE") or DEFAULT_LPM_EXE
    )

    wrote_binding = False
    binding_path: Optional[Path] = None
    if provider in ("codex", "claude", "antigravity-cli") and pane_id and ext_sid:
        record = {
            "schema_version": 1,
            "provider": provider,
            "external_session_id": ext_sid,
            "pane_id": pane_id,
            "project": project,
            "terminal_instance_id": terminal_instance_id,
            "event_type": event_type,
            "agent_state": agent_state,
            "recorded_at": _utc_now_iso(),
            "active": active,
        }
        binding_path = target_dir / f"{provider}_{pane_id}.json"
        _atomic_write_json(binding_path, record)
        wrote_binding = True

    status_reported = False
    if report_lpm_status and provider in ("codex", "claude", "antigravity-cli") and pane_id and ext_sid:
        status_key = _status_key_for(provider, pane_id, ext_sid)
        status_reported = _invoke_lpm_status(
            lpm_exe=resolved_lpm,
            clear=not active,
            status_key=status_key,
            status_value=lpm_value,
            color=lpm_color,
            env=active_env,
        )

    return {
        "provider": provider,
        "external_session_id": ext_sid,
        "pane_id": pane_id if provider != "antigravity-desktop" else "",
        "project": project,
        "terminal_instance_id": terminal_instance_id,
        "event_type": event_type,
        "agent_state": agent_state,
        "active": active,
        "wrote_binding": wrote_binding,
        "binding_path": str(binding_path) if binding_path else "",
        "status_reported": status_reported,
    }


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin_text: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    """CLI entrypoint for Walk lifecycle hooks. Always prints `{}` and exits 0."""
    parser = argparse.ArgumentParser(description="Walk repo-local agent lifecycle hook")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--event", default=None)
    parser.add_argument("--bindings-dir", type=Path, default=None)
    parser.add_argument("--lpm-exe", type=Path, default=None)
    parser.add_argument("--report-lpm-status", action="store_true")
    args, _ = parser.parse_known_args(list(argv) if argv is not None else None)

    raw_stdin = stdin_text if stdin_text is not None else sys.stdin.read()
    payload: dict[str, Any] = {}
    if raw_stdin and raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}

    try:
        process_lifecycle_event(
            payload,
            env=env,
            bindings_dir=args.bindings_dir,
            lpm_exe=args.lpm_exe,
            provider_override=args.provider,
            event_override=args.event,
            report_lpm_status=bool(args.report_lpm_status),
        )
    except Exception:
        pass

    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
