"""Walk Bridge router: handles voice commands, backend switching, STT, and TTS."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Literal, Optional

from .adapters import AgentAdapter, AntigravityAdapter, ClaudeAdapter, CodexAdapter
from . import live
from .config import BridgeConfig
from .delivery import DeliveryService
from .models import BackendName, SessionRecord, TurnOutput
from .playback import PlaybackService
from .session_controller import DIRECT_CONTROL_METHODS, DirectSessionManager
from .session_store import SessionStore
from .stt import LocalWhisperSTT
from .tts import LocalKokoroTTS
from .voice_commands import ParsedCommand, parse_voice_command
from .watcher import SessionWatcher

_DEFAULT_LIVE_RESOLVE = live.resolve
_DEFAULT_LIVE_SEND = live.send


class WalkRouter:
    """Orchestrates speech -> command/agent -> Kokoro TTS playback."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self.store = SessionStore(config)
        self.live_registry = live.configure_registry(self.store.db)
        self.delivery = DeliveryService(self.store.db, self.live_registry)
        self.delivery.recover_interrupted_submissions()
        self.delivery.reconcile_persisted_user_messages()
        self.stt = LocalWhisperSTT(config)
        self.tts = LocalKokoroTTS(config)
        self.playback = PlaybackService(
            self.store.db,
            self.tts,
            audio_dir=self.config.audio_cache_dir,
        )
        self.direct = DirectSessionManager(self.store.db, playback=self.playback)
        self.watcher = SessionWatcher(
            config,
            self.store,
            self.tts,
            playback=self.playback,
            delivery_service=self.delivery,
        )
        self.adapters: dict[BackendName, AgentAdapter] = {
            "claude": ClaudeAdapter(config),
            "codex": CodexAdapter(config),
            "antigravity": AntigravityAdapter(config),
        }
        self._turn_lock = asyncio.Lock()

    def _resolve_project_cwd(self, query: str) -> Optional[str]:
        if not query:
            return None
        root = self.config.workspaces_root
        if not root.exists():
            return None
        needle = query.lower().replace(" ", "").replace("-", "").replace("_", "")
        best: Optional[Path] = None
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            norm = entry.name.lower().replace("-", "").replace("_", "")
            if norm == needle:
                return str(entry)
            if needle in norm and best is None:
                best = entry
        return str(best) if best else None

    async def _synthesize(self, spoken_text: str) -> tuple[str, int]:
        t0 = time.perf_counter()
        mp3_path = await asyncio.to_thread(self.tts.synthesize_mp3, spoken_text)
        ms = int((time.perf_counter() - t0) * 1000)
        return f"/api/audio/{mp3_path.name}", ms

    def _execute_command(self, cmd: ParsedCommand) -> tuple[str, SessionRecord]:
        active = self.store.get_or_create_active()

        if cmd.action == "status":
            folder = Path(active.cwd).name or active.cwd
            msg = f"You are talking to {active.backend.title()} in {folder}, session {active.title}."
            return msg, active

        if cmd.action == "list_sessions":
            unified = self.store.list_unified_sessions(limit_per_backend=6)
            if cmd.backend:
                unified = [s for s in unified if s["backend"] == cmd.backend]
            if not unified:
                return "No active sessions found. Say new Claude, Codex, or Antigravity session to start one.", active
            items = [f"Number {s['index']}, {s['title'][:55]}" for s in unified[:6]]
            return "Active sessions: " + ". ".join(items) + ". Say switch to session followed by a number.", active

        if cmd.action == "switch_session_index" and cmd.index is not None:
            unified = self.store.list_unified_sessions(limit_per_backend=8)
            match = next((s for s in unified if s["index"] == cmd.index), None)
            if match:
                if match.get("id"):
                    chosen = self.store.set_active(match["id"])
                else:
                    chosen = self.store.attach_discovered(
                        backend=match["backend"],
                        external_id=match["external_session_id"],
                        title=match["title"],
                        cwd=match["cwd"],
                        meta=match.get("meta"),
                    )
                assert chosen is not None
                return f"Switched to {chosen.title[:60]}.", chosen
            return f"I only see {len(unified)} sessions. Say list sessions to hear them.", active

        if cmd.action == "new_session":
            backend = cmd.backend or active.backend
            cwd = self._resolve_project_cwd(cmd.query) or active.cwd
            rec = self.store.create_session(backend=backend, cwd=cwd)
            folder = Path(rec.cwd).name or rec.cwd
            return f"Started a new {backend.title()} session in {folder}. Go ahead.", rec

        if cmd.action == "switch_backend" and cmd.backend:
            target_cwd = self._resolve_project_cwd(cmd.query)
            unified = [s for s in self.store.list_unified_sessions(limit_per_backend=6) if s["backend"] == cmd.backend]
            if target_cwd:
                matching = [s for s in unified if Path(s["cwd"]) == Path(target_cwd)]
                if matching:
                    m = matching[0]
                    chosen = self.store.set_active(m["id"]) if m.get("id") else self.store.attach_discovered(
                        backend=m["backend"], external_id=m["external_session_id"], title=m["title"], cwd=m["cwd"], meta=m.get("meta")
                    )
                    assert chosen is not None
                    return f"Switched to {chosen.title[:60]}.", chosen
                rec = self.store.create_session(backend=cmd.backend, cwd=target_cwd)
                return f"Started {cmd.backend.title()} in {Path(target_cwd).name}. Go ahead.", rec
            if unified:
                m = unified[0]
                chosen = self.store.set_active(m["id"]) if m.get("id") else self.store.attach_discovered(
                    backend=m["backend"], external_id=m["external_session_id"], title=m["title"], cwd=m["cwd"], meta=m.get("meta")
                )
                assert chosen is not None
                return f"Switched to {chosen.title[:60]}.", chosen
            rec = self.store.create_session(backend=cmd.backend, cwd=active.cwd)
            return f"Started a new {cmd.backend.title()} session in {Path(rec.cwd).name}. Go ahead.", rec

        if cmd.action == "switch_project" and cmd.query:
            target_cwd = self._resolve_project_cwd(cmd.query)
            if not target_cwd:
                return f"I couldn't find a project matching {cmd.query} in your coding folder.", active
            rec = self.store.create_session(backend=active.backend, cwd=target_cwd)
            return f"Opened a {active.backend.title()} session in {Path(target_cwd).name}. Go ahead.", rec

        return "Command not recognized. Try switch to Claude, switch to Codex, or list sessions.", active

    def _resolve_target_session(self, session_id: Optional[str]) -> tuple[Optional[SessionRecord], Optional[str]]:
        if session_id:
            target = self.store.get(session_id)
            if target is None:
                return None, f"Pinned session {session_id!r} not found."
            return target, None
        if self.config.mobile_only and not self.store.active_session_id:
            return None, "Choose a project in Sessions first."
        return self.store.get_or_create_active(), None

    async def handle_text_turn(
        self,
        transcript: str,
        speak: bool = True,
        session_id: Optional[str] = None,
        request_id: Optional[str] = None,
        input_method: Literal["voice", "text"] = "text",
    ) -> TurnOutput:
        async with self._turn_lock:
            timings: dict[str, int] = {}
            cleaned = transcript.strip()
            active, target_err = self._resolve_target_session(session_id)
            if active is None:
                err_msg = target_err or "Target session not found."
                return TurnOutput(
                    transcript=cleaned,
                    reply_text=err_msg,
                    spoken_text=err_msg,
                    backend="codex",
                    session_id=session_id or "",
                    session_title="",
                    cwd="",
                    error=err_msg,
                    timing_ms=timings,
                )
            if not cleaned:
                return TurnOutput(
                    transcript="",
                    reply_text="",
                    spoken_text="",
                    backend=active.backend,
                    session_id=active.id,
                    session_title=active.title,
                    cwd=active.cwd,
                )

            cmd = parse_voice_command(cleaned)
            if self.config.mobile_only and cmd and cmd.action in ("switch_project", "switch_backend", "new_session") and not (cmd.action == "new_session" and cmd.backend == "codex"):
                return TurnOutput(cleaned, "Choose a project in Sessions to start Walk Codex.", "", active.backend, active.id, active.title, active.cwd, is_command=True)
            if cmd is not None:
                if cmd.action == "new_session" and cmd.backend == "codex":
                    cwd = self._resolve_project_cwd(cmd.query) or active.cwd
                    try:
                        created = await asyncio.to_thread(self.direct.create_session, cwd=cwd)
                        active = self.store.set_active(created["id"])
                        reply = f"Started a Walk Codex session in {Path(cwd).name}. Go ahead."
                    except Exception as exc:
                        reply = f"Could not start Codex: {str(exc)[:150]}"
                else:
                    reply, active = self._execute_command(cmd)
                audio_url = ""
                if speak:
                    try:
                        audio_url, timings["tts_ms"] = await self._synthesize(reply)
                    except Exception:
                        audio_url = ""
                return TurnOutput(
                    transcript=cleaned,
                    reply_text=reply,
                    spoken_text=reply,
                    backend=active.backend,
                    session_id=active.id,
                    session_title=active.title,
                    cwd=active.cwd,
                    audio_url=audio_url,
                    is_command=True,
                    timing_ms=timings,
                )

            adapter = self.adapters[active.backend]
            t_agent = time.perf_counter()
            try:
                db_sess = self.store.db.get_session(active.id)
                control_method = str(db_sess.get("control_method") or "") if db_sess else ""
                if control_method in DIRECT_CONTROL_METHODS:
                    self.watcher.suppress(active.backend, active.external_session_id, seconds=30.0)
                    direct_res = await asyncio.to_thread(
                        self.direct.submit_turn,
                        active.id,
                        cleaned,
                        request_id=(request_id or "").strip() or None,
                        input_method=input_method,
                    )
                    timings["agent_ms"] = int((time.perf_counter() - t_agent) * 1000)
                    updated_sess = direct_res.get("session") or {}
                    resolved_ext_id = str(updated_sess.get("external_session_id") or active.external_session_id)
                    if resolved_ext_id:
                        self.watcher.suppress(active.backend, resolved_ext_id, seconds=20.0)
                    if direct_res.get("duplicate"):
                        return TurnOutput(
                            transcript=cleaned,
                            reply_text="",
                            spoken_text="",
                            backend=active.backend,
                            session_id=active.id,
                            session_title=active.title,
                            cwd=active.cwd,
                            timing_ms=timings,
                        )
                    assistant_msg = direct_res.get("assistant_message") or {}
                    result_obj = direct_res.get("result")
                    reply_text = str(
                        assistant_msg.get("markdown_text")
                        or getattr(result_obj, "final_text", "")
                        or ""
                    )
                    spoken_text = str(assistant_msg.get("speech_text") or "")
                    audio_url = ""
                    # Direct answers already have a durable segmented playback item.
                    # Returning a second, one-shot clip would play the same answer twice.
                    return TurnOutput(
                        transcript=cleaned,
                        reply_text=reply_text,
                        spoken_text=spoken_text,
                        backend=active.backend,
                        session_id=active.id,
                        session_title=active.title,
                        cwd=active.cwd,
                        audio_url=audio_url,
                        timing_ms=timings,
                    )

                use_legacy_live_hooks = (
                    live.resolve is not _DEFAULT_LIVE_RESOLVE
                    or live.send is not _DEFAULT_LIVE_SEND
                )
                if use_legacy_live_hooks:
                    pane = live.resolve(active)
                    if pane:
                        updated = self.store.update_session_metadata(active.id, lpm_bound=True)
                        if updated is not None:
                            active.meta["lpm_bound"] = True
                        await asyncio.to_thread(live.send, pane, cleaned)
                        msg = f"Queued in lpm for {active.backend.title()}."
                        audio_url = ""
                        if speak:
                            try:
                                audio_url, timings["tts_ms"] = await self._synthesize(msg)
                            except Exception:
                                pass
                        return TurnOutput(cleaned, msg, msg, active.backend, active.id,
                                          active.title, active.cwd, audio_url, timing_ms=timings)
                else:
                    is_protected = live._is_protected_session(active, self.live_registry)
                    binding = self.live_registry.resolve(active, auto_refresh=True)
                    if is_protected or binding.identity_confidence == "verified":
                        req_id = (request_id or "").strip() or str(uuid.uuid4())
                        self.delivery.create_pinned_request(
                            request_id=req_id,
                            session_id=active.id,
                            expected_provider=active.provider,
                            expected_external_session_id=active.external_session_id,
                            prompt_text=cleaned,
                            input_method=input_method,
                        )
                        delivery_res = await asyncio.to_thread(self.delivery.submit_request, req_id)
                        if delivery_res.status in ("queued", "confirmed"):
                            updated = self.store.update_session_metadata(active.id, lpm_bound=True)
                            if updated is not None:
                                active.meta["lpm_bound"] = True
                            msg = f"Queued in lpm for {active.backend.title()}."
                            audio_url = ""
                            if speak:
                                try:
                                    audio_url, timings["tts_ms"] = await self._synthesize(msg)
                                except Exception:
                                    pass
                            return TurnOutput(
                                cleaned,
                                msg,
                                msg,
                                active.backend,
                                active.id,
                                active.title,
                                active.cwd,
                                audio_url,
                                timing_ms=timings,
                            )
                        raise RuntimeError(
                            delivery_res.error_text
                            or delivery_res.diagnostic
                            or f"Live delivery failed ({delivery_res.status})."
                        )
                self.watcher.suppress(active.backend, active.external_session_id, seconds=30.0)
                resp = await adapter.send(active, cleaned)
                timings["agent_ms"] = int((time.perf_counter() - t_agent) * 1000)
                self.watcher.suppress(active.backend, resp.external_session_id or active.external_session_id, seconds=20.0)
                self.store.record_turn(
                    active,
                    user_text=cleaned,
                    assistant_text=resp.full_text,
                    external_session_id=resp.external_session_id,
                )
                audio_url = ""
                if speak and resp.spoken_text:
                    try:
                        audio_url, timings["tts_ms"] = await self._synthesize(resp.spoken_text)
                    except Exception:
                        audio_url = ""
                return TurnOutput(
                    transcript=cleaned,
                    reply_text=resp.full_text,
                    spoken_text=resp.spoken_text,
                    backend=active.backend,
                    session_id=active.id,
                    session_title=active.title,
                    cwd=active.cwd,
                    audio_url=audio_url,
                    timing_ms=timings,
                )
            except Exception as exc:
                timings["agent_ms"] = int((time.perf_counter() - t_agent) * 1000)
                err_msg = f"{active.backend.title()} hit an error: {str(exc)[:180]}"
                audio_url = ""
                if speak:
                    try:
                        audio_url, timings["tts_ms"] = await self._synthesize(err_msg)
                    except Exception:
                        audio_url = ""
                return TurnOutput(
                    transcript=cleaned,
                    reply_text=err_msg,
                    spoken_text=err_msg,
                    backend=active.backend,
                    session_id=active.id,
                    session_title=active.title,
                    cwd=active.cwd,
                    audio_url=audio_url,
                    error=str(exc),
                    timing_ms=timings,
                )

    async def handle_voice_turn(
        self,
        audio_bytes: bytes,
        filename: str = "clip.webm",
        session_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> TurnOutput:
        t0 = time.perf_counter()
        # Pin target session BEFORE async STT so background switches never redirect the reply.
        pinned_session_id = session_id or self.store.active_session_id
        if pinned_session_id:
            active, target_err = self._resolve_target_session(pinned_session_id)
            if active is None:
                err_msg = target_err or "Target session not found."
                return TurnOutput(
                    transcript="",
                    reply_text=err_msg,
                    spoken_text=err_msg,
                    backend="codex",
                    session_id=pinned_session_id,
                    session_title="",
                    cwd="",
                    error=err_msg,
                    timing_ms={"stt_ms": 0},
                )
        else:
            active = self.store.get_or_create_active()
            pinned_session_id = active.id

        try:
            transcript = await asyncio.to_thread(self.stt.transcribe_bytes, audio_bytes, filename)
        except Exception as exc:
            return TurnOutput(
                transcript="",
                reply_text="",
                spoken_text="",
                backend=active.backend,
                session_id=active.id,
                session_title=active.title,
                cwd=active.cwd,
                error=f"Audio decode/STT skipped: {exc}",
                timing_ms={"stt_ms": int((time.perf_counter() - t0) * 1000)},
            )
        stt_ms = int((time.perf_counter() - t0) * 1000)
        result = await self.handle_text_turn(
            transcript,
            speak=True,
            session_id=pinned_session_id,
            request_id=request_id,
            input_method="voice",
        )
        result.timing_ms["stt_ms"] = stt_ms
        return result

    async def shutdown(self) -> None:
        await self.watcher.stop()
        if live.get_registry() is self.live_registry:
            live.configure_registry(None)
        self.direct.shutdown()
        for adapter in self.adapters.values():
            await adapter.close()
        self.tts.shutdown()
