"""Repo-local Antigravity (`agy`) hook script for per-pane Walk binding & status.

Reads Antigravity hook JSON from stdin (`conversationId`, `transcriptPath`, `cwd`,
`hookEventName`), distinguishes `antigravity-cli` (inside an `lpm` terminal with
`LPM_PANE_ID` set) from `antigravity-desktop`, atomically writes a sanitized
per-conversation binding JSON file into a configurable directory, and optionally
reports non-colliding per-pane status (`agy_<LPM_PANE_ID>`) to `lpm-cli.exe`.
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

DEFAULT_LPM_EXE = Path.home() / "AppData" / "Local" / "lpm" / "lpm-cli.exe"
DEFAULT_BINDINGS_DIR = Path(__file__).resolve().parents[2] / "data" / "agy-bindings"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_EVENT_STATUS_MAP: dict[str, tuple[str, str]] = {
    "SessionStart": ("Ready", "blue"),
    "PreInvocation": ("Running", "blue"),
    "Stop": ("Done", "green"),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_conversation_id(raw_id: Any) -> str:
    """Return a safe conversation ID filename stem, or empty string if unsafe."""
    cid = str(raw_id or "").strip()
    if not cid or not _SAFE_ID_RE.match(cid):
        return ""
    return cid


def classify_agy_provider(transcript_path: str, pane_id: str) -> str:
    """Classify Antigravity hook origin as `antigravity-cli` or `antigravity-desktop`."""
    norm = str(transcript_path or "").replace("\\", "/").lower()
    if "antigravity-cli" in norm and str(pane_id or "").strip():
        return "antigravity-cli"
    return "antigravity-desktop"


def atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to `target` using a same-directory temp file + os.replace."""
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


def report_pane_status(
    *,
    lpm_exe: Path,
    pane_id: str,
    status_value: str,
    color: str = "blue",
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Report per-pane status (`agy_<LPM_PANE_ID>`) to `lpm-cli.exe` without collisions."""
    if not pane_id or not status_value or not lpm_exe.exists():
        return False
    status_key = f"agy_{pane_id}"
    try:
        proc = subprocess.run(
            [str(lpm_exe), "set-status", status_key, status_value, "--color", color],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=3.0,
            env=dict(env) if env is not None else None,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def process_hook_payload(
    payload: Mapping[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    bindings_dir: Optional[Path] = None,
    lpm_exe: Optional[Path] = None,
    status_override: Optional[str] = None,
    color_override: Optional[str] = None,
    report_status: bool = True,
) -> dict[str, Any]:
    """Process a parsed Antigravity hook JSON payload and return a structured result."""
    active_env = env if env is not None else os.environ
    pane_id = str(active_env.get("LPM_PANE_ID") or "").strip()
    project = str(active_env.get("LPM_PROJECT_NAME") or "").strip()

    cid = sanitize_conversation_id(payload.get("conversationId") or payload.get("conversation_id"))
    transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    hook_event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()

    provider = classify_agy_provider(transcript_path, pane_id)
    target_dir = Path(bindings_dir) if bindings_dir else Path(
        active_env.get("WALK_AGY_BINDINGS_DIR") or DEFAULT_BINDINGS_DIR
    )
    resolved_lpm = Path(lpm_exe) if lpm_exe else Path(
        active_env.get("WALK_LPM_EXE") or DEFAULT_LPM_EXE
    )

    wrote_binding = False
    binding_path: Optional[Path] = None
    if provider == "antigravity-cli" and cid and pane_id:
        record = {
            "schema_version": 1,
            "conversation_id": cid,
            "provider": "antigravity-cli",
            "pane_id": pane_id,
            "project": project,
            "cwd": cwd,
            "transcript_path": transcript_path,
            "hook_event_name": hook_event,
            "updated_at": _utc_now_iso(),
        }
        binding_path = target_dir / f"{cid}.json"
        atomic_write_json(binding_path, record)
        wrote_binding = True

    status_reported = False
    if report_status and project and pane_id and provider == "antigravity-cli":
        mapped_status, mapped_color = _EVENT_STATUS_MAP.get(hook_event, ("", "blue"))
        final_status = status_override or mapped_status
        final_color = color_override or mapped_color
        if final_status:
            status_reported = report_pane_status(
                lpm_exe=resolved_lpm,
                pane_id=pane_id,
                status_value=final_status,
                color=final_color,
                env=active_env,
            )

    return {
        "provider": provider,
        "conversation_id": cid,
        "pane_id": pane_id if provider == "antigravity-cli" else "",
        "project": project,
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
    """CLI entrypoint for Antigravity hooks. Always prints `{}` and exits 0."""
    parser = argparse.ArgumentParser(description="Walk Antigravity per-pane hook")
    parser.add_argument("--bindings-dir", type=Path, default=None)
    parser.add_argument("--lpm-exe", type=Path, default=None)
    parser.add_argument("--status", default=None)
    parser.add_argument("--color", default=None)
    parser.add_argument("--no-status", action="store_true")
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

    if payload:
        try:
            process_hook_payload(
                payload,
                env=env,
                bindings_dir=args.bindings_dir,
                lpm_exe=args.lpm_exe,
                status_override=args.status,
                color_override=args.color,
                report_status=not args.no_status,
            )
        except Exception:
            pass

    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
