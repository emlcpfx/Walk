"""Claude Code CLI adapter (uses existing Claude subscription, zero API keys)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

from ..models import AdapterResponse, SessionRecord
from .base import AgentAdapter, clean_for_speech


class ClaudeAdapter(AgentAdapter):
    name = "claude"

    def _find_cli(self) -> str:
        found = shutil.which("claude")
        if found:
            return found
        fallback = Path.home() / ".local" / "bin" / "claude.exe"
        if fallback.exists():
            return str(fallback)
        raise RuntimeError("Claude Code CLI ('claude') not found on PATH.")

    async def send(self, session: SessionRecord, user_text: str) -> AdapterResponse:
        cli = self._find_cli()
        cwd = session.cwd if session.cwd and Path(session.cwd).exists() else str(self.config.default_cwd)

        prompt = f"{self.config.voice_style_instruction}\n\nUser: {user_text}"
        cmd = [cli, "-p", prompt, "--output-format", "json"]
        if session.external_session_id:
            cmd.extend(["--resume", session.external_session_id])

        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=240,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Claude Code timed out after 4 minutes.")

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()

        if proc.returncode != 0 and not stdout:
            raise RuntimeError(f"Claude Code failed ({proc.returncode}): {stderr[-300:]}")

        full_text = stdout
        new_session_id = session.external_session_id
        raw_meta: dict = {}

        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict):
                full_text = str(payload.get("result") or payload.get("text") or stdout).strip()
                if payload.get("session_id"):
                    new_session_id = str(payload["session_id"])
                raw_meta = {
                    "is_error": payload.get("is_error", False),
                    "duration_ms": payload.get("duration_ms"),
                }
        except json.JSONDecodeError:
            # Fallback if CLI returned plain text
            full_text = stdout or stderr

        return AdapterResponse(
            spoken_text=clean_for_speech(full_text),
            full_text=full_text,
            external_session_id=new_session_id,
            raw_meta=raw_meta,
        )
