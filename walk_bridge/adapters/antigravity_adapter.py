"""Antigravity adapter using documented local ConversationService (subscription, zero API key)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import httpx

from ..models import AdapterResponse, SessionRecord
from .base import AgentAdapter, clean_for_speech


def _read_antigravity_transcript_context(transcript_path: str, max_entries: int = 8) -> str:
    path = Path(transcript_path)
    if not path.exists():
        return ""
    snippets: list[str] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines()[-60:]:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            role = obj.get("role") or obj.get("type") or ""
            text = obj.get("user_request") or obj.get("text") or obj.get("content") or ""
            if isinstance(text, str) and text.strip():
                label = "User" if "user" in str(role).lower() or obj.get("user_request") else "Assistant"
                snippets.append(f"{label}: {text.strip()[:450]}")
    except OSError:
        return ""
    return "\n".join(snippets[-max_entries:])


def _extract_last_assistant_reply(transcript_path: Path) -> str:
    if not transcript_path.exists():
        return ""
    last_text = ""
    try:
        for raw in transcript_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            src = str(obj.get("source") or "").upper()
            typ = str(obj.get("type") or "").upper()
            if src == "MODEL" and typ == "PLANNER_RESPONSE":
                val = obj.get("content") or obj.get("text") or obj.get("response")
                if isinstance(val, str) and val.strip():
                    last_text = val.strip()
                    continue
            role = str(obj.get("role") or obj.get("author") or obj.get("type") or "").lower()
            if "assistant" in role or "model" in role or "agent" in role:
                for key in ("content", "text", "message", "response"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        last_text = val.strip()
                        break
    except OSError:
        return ""
    return last_text


class AntigravityAdapter(AgentAdapter):
    """Uses Antigravity's documented ConversationService (ANTIGRAVITY_LS_ADDRESS + CSRF token) on subscription."""

    name = "antigravity"

    def _ls_headers(self) -> tuple[str, dict[str, str]]:
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not addr or not csrf:
            raise RuntimeError(
                "Antigravity subscription bridge needs ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN. "
                "Start Walk Voice Bridge from an Antigravity terminal (no Gemini API key needed)."
            )
        base_url = f"http://{addr}" if not addr.startswith("http") else addr
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        }
        return base_url, headers

    def _build_prompt(self, session: SessionRecord, user_text: str) -> str:
        parts = [
            self.config.voice_style_instruction
            + " Do not check car_voice_enabled or create HTML audio players; reply directly with plain spoken text."
        ]
        if not session.history and session.meta.get("transcript_path"):
            candidate = Path(str(session.meta["transcript_path"])).resolve()
            brain_root = self.config.antigravity_brain_dir.resolve()
            if candidate.is_relative_to(brain_root):
                prior = _read_antigravity_transcript_context(str(candidate))
                if prior:
                    parts.append(f"Prior Antigravity conversation context:\n{prior}")
        elif session.history:
            recent = "\n".join(f"{h.role.title()}: {h.text[:450]}" for h in session.history[-8:])
            parts.append(f"Recent walk session context:\n{recent}")
        parts.append(f"Workspace: {session.cwd}\nUser: {user_text}")
        return "\n\n".join(parts)

    async def send(self, session: SessionRecord, user_text: str) -> AdapterResponse:
        base_url, headers = self._ls_headers()
        prompt = self._build_prompt(session, user_text)

        payload: dict[str, Any] = {
            "title": f"Walk: {user_text[:40]}",
            "model": os.environ.get("WALK_ANTIGRAVITY_MODEL", "flash"),
            "tags": ["walk-voice-bridge"],
            "prompt": [{"text": prompt}],
        }
        project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        if project_id:
            payload["projectId"] = project_id

        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{base_url}/product.v1.ConversationService/CreateConversation",
                headers=headers,
                json=payload,
            )
            if r.status_code != 200:
                raise RuntimeError(f"Antigravity CreateConversation failed ({r.status_code}): {r.text[:240]}")
            conv = r.json().get("conversation", {})
            conv_id = str(conv.get("id") or "")
            if not conv_id or "/" in conv_id or "\\" in conv_id or ".." in conv_id:
                raise RuntimeError("Antigravity returned an invalid conversation ID.")

            # Poll until RUN_STATE_IDLE (up to 3 minutes, fast 0.4s interval)
            for _ in range(450):
                await asyncio.sleep(0.4)
                g = await client.post(
                    f"{base_url}/product.v1.ConversationService/GetConversation",
                    headers=headers,
                    json={"conversationId": conv_id},
                )
                if g.status_code != 200:
                    continue
                state = g.json().get("state", {})
                run_state = state.get("runState", "")
                if run_state == "RUN_STATE_IDLE":
                    break

        brain_root = self.config.antigravity_brain_dir.resolve()
        transcript_path = (brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl").resolve()
        if not transcript_path.is_relative_to(brain_root):
            raise RuntimeError("Antigravity transcript path escaped brain directory.")
        full_text = _extract_last_assistant_reply(transcript_path)
        if not full_text:
            full_text = "Antigravity finished the turn, but no spoken reply was found in the transcript."

        # Archive the helper turn conversation so the Antigravity sidebar stays clean
        # while Walk Bridge preserves full rolling memory in one logical session.
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{base_url}/product.v1.ConversationService/UpdateConversation",
                    headers=headers,
                    json={"conversationId": conv_id, "annotations": {"archived": True}},
                )
        except Exception:
            pass

        return AdapterResponse(
            spoken_text=clean_for_speech(full_text),
            full_text=full_text,
            external_session_id=session.external_session_id or conv_id,
        )
