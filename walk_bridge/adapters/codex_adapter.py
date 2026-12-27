"""Codex CLI adapter with true persistent session resume (`codex exec resume <thread_id>`)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..models import AdapterResponse, SessionRecord
from .base import AgentAdapter, clean_for_speech


def _extract_json_events(stdout: str) -> tuple[str, str]:
    """Parse `codex exec --json` JSONL lines and return (thread_id, last_agent_message)."""
    thread_id = ""
    last_msg = ""
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = obj.get("type", "")
        if ev_type == "thread.started" and obj.get("thread_id"):
            thread_id = str(obj["thread_id"])
        elif ev_type == "item.completed":
            item = obj.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                last_msg = str(item["text"]).strip()
    return thread_id, last_msg


class CodexAdapter(AgentAdapter):
    name = "codex"

    def _find_cli(self) -> str:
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

    async def send(self, session: SessionRecord, user_text: str) -> AdapterResponse:
        cli = self._find_cli()
        cwd = session.cwd if session.cwd and Path(session.cwd).exists() else str(self.config.default_cwd)
        prompt = f"{self.config.voice_style_instruction}\n\nUser: {user_text}"

        common_opts = [
            "-c",
            'model_reasoning_effort="low"',
            "-c",
            "mcp_servers.node_repl.enabled=false",
            "-c",
            "mcp_servers.davinci_resolve.enabled=false",
            "--skip-git-repo-check",
            "--json",
        ]

        with tempfile.TemporaryDirectory(prefix="walk_codex_") as tmpdir:
            last_msg_path = Path(tmpdir) / "last_message.txt"

            if session.external_session_id:
                if session.external_session_id.startswith("-"):
                    raise RuntimeError("Invalid Codex session ID.")
                # Native session resume: continues the exact same Codex session!
                cmd = [
                    cli,
                    "exec",
                    "resume",
                    *common_opts,
                    "-o",
                    str(last_msg_path),
                    "--",
                    session.external_session_id,
                    prompt,
                ]
            else:
                cmd = [
                    cli,
                    "exec",
                    "-C",
                    cwd,
                    *common_opts,
                    "--output-last-message",
                    str(last_msg_path),
                    "--",
                    prompt,
                ]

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
                raise RuntimeError("Codex CLI timed out after 4 minutes.")

            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()

            thread_id, json_msg = _extract_json_events(stdout)
            file_msg = (
                last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
                if last_msg_path.exists()
                else ""
            )
            full_text = file_msg or json_msg

            if not full_text:
                err_tail = re.sub(r"(?i)(bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S+)", "[REDACTED]", (stderr or stdout)[-300:])
                raise RuntimeError(f"Codex returned no message ({proc.returncode}): {err_tail}")

            return AdapterResponse(
                spoken_text=clean_for_speech(full_text),
                full_text=full_text,
                external_session_id=thread_id or session.external_session_id,
            )
