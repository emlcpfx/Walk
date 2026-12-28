"""FastAPI server for Walk Voice Bridge."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import logging
import os
import secrets
import subprocess
import hmac
import time
import threading
from collections import OrderedDict
from fastapi.responses import Response
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .adapters.base import clean_for_speech
from .speech_formatter import markdown_to_speech_paragraphs
from .projects import recent_projects
from .config import BridgeConfig
from .controllers.base import (
    ControllerError,
    UncertainDeliveryError,
    UnsupportedCapabilityError,
)
from .models import BackendName
from .desktop import Desktop, DesktopTurn
from .playback import StaleContentVersionError
from .router import WalkRouter


class TextTurnRequest(BaseModel):
    text: str = Field(min_length=1, max_length=16000)
    speak: bool = True
    session_id: Optional[str] = Field(default=None, max_length=128)
    request_id: Optional[str] = Field(default=None, max_length=128)


class NewSessionRequest(BaseModel):
    backend: BackendName = "claude"
    cwd: str = Field(default="", max_length=512)
    title: str = Field(default="", max_length=256)


class SelectSessionRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)


class AttachDiscoveredRequest(BaseModel):
    backend: BackendName
    external_session_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=256)
    cwd: str = Field(default="", max_length=512)
    meta: dict = {}


class PlaybackAckRequest(BaseModel):
    event: str
    segment_index: int = 0
    offset_sec: float = 0.0
    content_version: Optional[int] = None
    error_text: str = ""


class PlaybackControlRequest(BaseModel):
    action: str
    message_id: Optional[str] = None
    mode: Optional[str] = None
    read_code: bool = False


class DirectSessionCreateRequest(BaseModel):
    cwd: str = Field(default="", max_length=512)
    control_method: str = Field(default="walk-app-server", max_length=64)
    model: Optional[str] = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9._:-]{1,64}$")
    title: str = Field(default="", max_length=256)


class DirectTurnRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=16000)
    request_id: Optional[str] = Field(default=None, max_length=128)
    input_method: str = Field(default="text", max_length=32)


class WristReply(BaseModel):
    message_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4000)


class WristSpeech(BaseModel):
    text: str = Field(min_length=1, max_length=32000)


class DirectSteerRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=16000)
    request_id: Optional[str] = Field(default=None, max_length=128)
    expected_turn_id: Optional[str] = Field(default=None, max_length=128)


def create_app(config: Optional[BridgeConfig] = None, *, mobile_password: Optional[str] = None, pairing_key: Optional[str] = None) -> FastAPI:
    cfg = config or BridgeConfig()
    router = WalkRouter(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        router.watcher.start()
        try:
            yield
        finally:
            await router.shutdown()
            if wrist_jobs:
                await asyncio.gather(*list(wrist_jobs.values()), return_exceptions=True)

    app = FastAPI(title="Walk Voice Bridge", version="0.1.0", lifespan=lifespan)
    app.state.router = router
    desktop = Desktop(router) if cfg.mobile_only else None

    if desktop:
        def desktop_call(fn, *args):
            try:
                return fn(*args)
            except (ControllerError, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                raise HTTPException(502, "Desktop provider unavailable. Check its login and history.") from exc

        @app.get("/api/desktop/{provider}")
        def desktop_threads(provider: str):
            return desktop_call(desktop.listing, provider)

        @app.get("/api/desktop/{provider}/{key}")
        def desktop_open(provider: str, key: str):
            return desktop_call(desktop.open, provider, key)

        @app.post("/api/desktop/turn")
        def desktop_turn(req: DesktopTurn):
            return desktop_call(desktop.turn, req)


    password = mobile_password or secrets.token_urlsafe(15)
    if not mobile_password:
        print(f"Walk Voice login: walk   Password: {password}", flush=True)
    expected = b"Basic " + base64.b64encode(("walk:" + password).encode())

    pair_until = time.time() + 3600
    cookie_secret_path = cfg.data_dir / ".cookie_secret"
    if cookie_secret_path.exists():
        cookie_salt = cookie_secret_path.read_text(encoding="utf-8").strip().encode()
    else:
        cookie_salt = secrets.token_hex(32).encode()
        try:
            cookie_secret_path.write_text(cookie_salt.decode(), encoding="utf-8")
            os.chmod(cookie_secret_path, 0o600)
        except OSError:
            pass
    cookie = hmac.digest(password.encode(), b"walk-browser-v2:" + cookie_salt, "sha256").hex()
    auth_failures: dict[str, list[float]] = {}
    pair_failures = 0
    _auth_logger = logging.getLogger(__name__)

    def _client_ip(request: Request) -> str:
        return (request.client.host if request.client else "unknown") or "unknown"

    def _is_rate_limited(ip: str, now: float) -> bool:
        recent = [t for t in auth_failures.get(ip, []) if now - t < 60.0]
        if recent:
            auth_failures[ip] = recent
        else:
            auth_failures.pop(ip, None)
        return len(recent) >= 20

    def _record_auth_failure(ip: str, path: str, now: float) -> None:
        recent = [t for t in auth_failures.get(ip, []) if now - t < 60.0]
        recent.append(now)
        auth_failures[ip] = recent
        _auth_logger.warning("Walk auth failure from %s on %s (%d/min)", ip, path, len(recent))

    @app.middleware("http")
    async def authenticate(request, call_next):
        nonlocal pairing_key, pair_failures
        now = time.monotonic()
        ip = _client_ip(request)
        if _is_rate_limited(ip, now):
            return Response(status_code=429, headers={"Retry-After": "60"})
        if cfg.mobile_only and request.headers.get("sec-fetch-site") == "cross-site" and request.method != "GET":
            return Response(status_code=403)
        if cfg.mobile_only and request.url.path == "/pair":
            if request.method == "GET":
                return Response("""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
                <body style="background:#10151d;color:white;font:18px system-ui;padding:24px">
                <h2>Walk</h2><p id="status">Pairing this device…</p>
                <script>const key=location.hash.slice(1); history.replaceState(null,"","/pair");
                fetch("/pair",{method:"POST",headers:{"X-Walk-Pair":key}}).then(r=>{
                if(r.ok)location.replace("/");else document.querySelector("p").textContent="Code used or expired. Open Walk and sign in with your desktop password."})</script>
                <a style="color:#93c5fd" href="/">Open Walk</a>""", media_type="text/html", headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "no-referrer",
                })
            if (request.method == "POST" and pairing_key and time.time() < pair_until
                    and secrets.compare_digest(request.headers.get("x-walk-pair","").encode(), pairing_key.encode())):
                pairing_key = None
                response = Response(status_code=204)
                response.set_cookie("walk_access", cookie, max_age=30*86400, httponly=True,
                                    secure=True, samesite="strict")
                return response
            pair_failures += 1
            if pair_failures >= 5:
                pairing_key = None
            _record_auth_failure(ip, "/pair", now)
            return Response(status_code=403)
        basic_ok = secrets.compare_digest(request.headers.get("authorization", "").encode(), expected)
        paired = cfg.mobile_only and secrets.compare_digest(request.cookies.get("walk_access","").encode(), cookie.encode())
        if (not paired or request.url.path.startswith("/api/desktop/")) and not basic_ok:
            _record_auth_failure(ip, request.url.path, now)
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Walk Voice"'})
        request.state.cookie_only_auth = paired and not basic_ok
        if cfg.mobile_only and request.url.path in ("/api/sessions/new", "/api/sessions/attach"):
            return Response(status_code=403)
        if cfg.mobile_only and request.method == "POST" and request.url.path in ("/api/voice-turn", "/api/text-turn") and not router.store.active_session_id:
            return Response('{"detail":"Choose a project in Sessions first."}',status_code=409,media_type="application/json")
        if request.method != "GET":
            origin = request.headers.get("origin")
            host = request.headers.get("host")
            if origin and origin not in (f"https://{host}", f"http://{host}"):
                return Response(status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith("/api/"):
            response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
        return response

    @app.get("/api/health")
    async def health():
        return {"ok": True, "version": "0.1.0"}

    def last_project():
        with router.store.db.connection() as conn:
            row = conn.execute("""
                SELECT cwd FROM sessions
                WHERE control_method='walk-app-server' OR json_extract(meta_json,'$.desktop')=1
                ORDER BY updated_at DESC LIMIT 1
            """).fetchone()
        return Path(row["cwd"]).name if row and row["cwd"] else ""

    @app.get("/api/state")
    async def get_state():
        if cfg.mobile_only and not router.store.active_session_id:
            return {"mobile_only": True, "active_session": None, "unified_sessions": [],
                    "workspaces": workspace_names(), "last_project": last_project(), "latest_event_id": router.watcher.latest_event_id()}
        active = router.store.get_or_create_active()
        return {
            "mobile_only": cfg.mobile_only,
            "active_session": active.to_dict(),
            "unified_sessions": router.store.list_unified_sessions(limit_per_backend=8),
            "sessions": [s.to_dict() for s in router.store.list_bridge_sessions()],
            "discovered": router.store.discover_external_sessions(limit_per_backend=6),
            "latest_event_id": router.watcher.latest_event_id(),
            "workspaces": workspace_names(), "last_project": last_project(),
            "workspaces_root": str(cfg.workspaces_root),
        }

    def workspace_names():
        workspaces = []
        if cfg.workspaces_root.exists():
            workspaces = sorted(
                [p.name for p in cfg.workspaces_root.iterdir() if p.is_dir() and not p.name.startswith(".")]
            )
        return workspaces

    project_lock = threading.Lock()
    project_order = []
    expires = 0.0

    @app.get("/api/mobile/projects")
    def mobile_projects():
        nonlocal expires, project_order
        with project_lock:
            if time.monotonic() >= expires:
                project_order = recent_projects(cfg.workspaces_root)
                expires = time.monotonic() + 20
            return {"workspaces": project_order}

    def _is_desktop_session(session: dict) -> bool:
        if not session:
            return False
        if session["meta"].get("desktop"):
            return True
        return (
            not session.get("is_subagent")
            and session.get("provider") in ("codex", "claude", "antigravity-desktop")
            and bool(session.get("external_session_id"))
        )

    @app.get("/api/mobile/inbox")
    async def mobile_inbox(request: Request):
        cookie_only = getattr(request.state, "cookie_only_auth", False)
        desktop_clause = "" if cookie_only else "OR json_extract(s.meta_json,'$.desktop')=1 OR (s.is_subagent = 0 AND s.provider IN ('codex', 'claude', 'antigravity-desktop'))"
        with router.store.db.connection() as conn:
            answers = conn.execute(f"""
                SELECT m.id, m.session_id, m.markdown_text AS body, m.created_at,
                       s.title, s.project, s.provider, s.external_session_id, m.listened_at
                FROM messages m
                JOIN sessions s ON m.session_id = s.id
                JOIN (
                    SELECT session_id, MAX(seq) AS max_seq
                    FROM messages
                    WHERE role = 'assistant'
                    GROUP BY session_id
                ) latest ON latest.session_id = m.session_id AND latest.max_seq = m.seq
                WHERE m.role = 'assistant'
                  AND (s.control_method = 'walk-app-server' {desktop_clause})
                ORDER BY m.seq DESC LIMIT 50
            """).fetchall()
        return {"answers": [dict(row) for row in answers]}

    @app.get("/api/wrist")
    async def wrist_inbox(request: Request):
        # Keep WCSession messages within its interactive payload limit (1 latest reply per session).
        cookie_only = getattr(request.state, "cookie_only_auth", False)
        desktop_clause = "" if cookie_only else "OR json_extract(s.meta_json,'$.desktop')=1 OR (s.is_subagent = 0 AND s.provider IN ('codex', 'claude', 'antigravity-desktop'))"
        with router.store.db.connection() as conn:
            answers = conn.execute(f"""
                SELECT m.id, m.session_id AS session, substr(m.markdown_text,1,520) AS body,
                       substr(s.title,1,64) AS title, CAST(m.created_at AS TEXT) AS date
                FROM messages m
                JOIN sessions s ON m.session_id = s.id
                JOIN (
                    SELECT session_id, MAX(seq) AS max_seq
                    FROM messages
                    WHERE role = 'assistant'
                    GROUP BY session_id
                ) latest ON latest.session_id = m.session_id AND latest.max_seq = m.seq
                WHERE m.role = 'assistant'
                  AND (s.control_method = 'walk-app-server' {desktop_clause})
                ORDER BY m.seq DESC LIMIT 10
            """).fetchall()
        return [dict(row) for row in answers]

    @app.get("/api/wrist/{message_id}")
    async def wrist_read(message_id: str, request: Request, offset: int = 0):
        msg = router.store.db.get_message(message_id)
        if not msg or msg["role"] != "assistant" or offset < 0:
            raise HTTPException(404, "Answer not found")
        session = router.store.db.get_session(msg["session_id"])
        allow_desktop = bool(desktop and not getattr(request.state, "cookie_only_auth", False))
        if not session or (session["control_method"] != "walk-app-server" and not (allow_desktop and _is_desktop_session(session))):
            raise HTTPException(403, "Walk conversations only")
        text = msg["markdown_text"]
        return {"body": text[offset:offset+3000], "next": offset+3000 if len(text)>offset+3000 else 0}

    def _format_wrist_speech_text(raw: str) -> str:
        paragraphs, _ = markdown_to_speech_paragraphs(raw)
        formatted = []
        for para in paragraphs:
            s = " ".join(para.split()).strip()
            if not s:
                continue
            if s[-1] not in ".!?:;":
                s += "."
            formatted.append(s)
        return "\n".join(formatted) if formatted else clean_for_speech(raw, max_chars=None)

    wrist_speech_cache: OrderedDict[str, Path] = OrderedDict()
    wrist_speech_locks: dict[str, asyncio.Lock] = {}

    async def _synthesize_wrist_speech(raw_text: str) -> Path:
        text = _format_wrist_speech_text(raw_text)
        if not text:
            raise ValueError("There is no text to read.")
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        lock = wrist_speech_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                cached = wrist_speech_cache.get(key)
                if cached is not None and cached.exists() and cached.stat().st_size > 0:
                    wrist_speech_cache.move_to_end(key)
                    return cached
                path = await asyncio.to_thread(router.tts.synthesize_mp3, text)
                wrist_speech_cache[key] = path
                wrist_speech_cache.move_to_end(key)
                while len(wrist_speech_cache) > 32:
                    wrist_speech_cache.popitem(last=False)
                return path
        finally:
            if wrist_speech_locks.get(key) is lock and not lock.locked():
                wrist_speech_locks.pop(key, None)

    async def _safe_prewarm(raw_text: str) -> None:
        try:
            await _synthesize_wrist_speech(raw_text)
        except Exception:
            logging.getLogger(__name__).debug("Wrist speech prewarm skipped", exc_info=True)

    def _prewarm_latest_assistant(session_id: str) -> None:
        try:
            recent = router.store.get_messages(session_id, limit=4, latest=True)
            latest = next((m for m in reversed(recent) if m.get("role") == "assistant" and m.get("markdown_text")), None)
            if latest:
                asyncio.create_task(_safe_prewarm(latest["markdown_text"]))
        except Exception:
            logging.getLogger(__name__).debug("Unable to schedule speech prewarm", exc_info=True)

    @app.post("/api/wrist/speech")
    async def wrist_speech(req: WristSpeech):
        text = _format_wrist_speech_text(req.text)
        if not text:
            raise HTTPException(400, "There is no text to read.")
        try:
            path = await _synthesize_wrist_speech(req.text)
        except (OSError, RuntimeError, TimeoutError, ValueError, subprocess.TimeoutExpired) as exc:
            logging.getLogger(__name__).warning("Wrist speech synthesis failed: %s", exc)
            raise HTTPException(503, "Kokoro playback is unavailable on the bridge.") from exc
        return FileResponse(path, media_type="audio/mpeg")

    wrist_jobs: dict[str, asyncio.Task] = {}
    wrist_job_requests: dict[str, str] = {}
    wrist_failures: dict[str, dict[str, str]] = {}

    @app.post("/api/wrist", status_code=202)
    async def wrist_reply(req: WristReply, request: Request):
        msg = router.store.db.get_message(req.message_id)
        if not msg or msg["role"] != "assistant" or msg["session_id"] != req.session_id:
            raise HTTPException(409, "Answer does not belong to this conversation")
        session = router.store.db.get_session(req.session_id)
        allow_desktop = bool(desktop and not getattr(request.state, "cookie_only_auth", False))
        is_desktop_backed = allow_desktop and _is_desktop_session(session) and session["control_method"] != "walk-app-server"
        if not session or (session["control_method"] != "walk-app-server" and not is_desktop_backed):
            raise HTTPException(403, "Walk conversations only")
        text = req.text.strip()
        rid = req.request_id.strip()
        if not text or len(text) > 4000 or not rid:
            raise HTTPException(400, "Check the reply text and request ID")
        # Idempotent duplicate-retry check: return 202 without double-sending.
        if router.store.db.get_outbox_item(rid):
            return {"status": "accepted", "request_id": rid, "duplicate": True}
        if wrist_job_requests.get(req.session_id) == rid:
            return {"status": "accepted", "request_id": rid, "duplicate": True}
        if desktop:
            with router.store.db.connection() as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_requests'"
                ).fetchone()
                if has_table:
                    row = conn.execute(
                        "SELECT state FROM desktop_requests WHERE id=?", (rid,)
                    ).fetchone()
                    if row and row[0] == "sent":
                        return {"status": "accepted", "request_id": rid, "duplicate": True}
        if req.session_id in wrist_jobs or session["execution_state"] in ("running", "waiting_for_approval", "closed"):
            raise HTTPException(409, "Conversation is busy or closed")
        if desktop and is_desktop_backed and session["provider"] == "codex":
            await asyncio.to_thread(
                desktop.preflight_codex_turn,
                session["external_session_id"],
                session["cwd"],
            )
        wrist_failures.pop(req.session_id, None)

        async def dispatch():
            try:
                if desktop and is_desktop_backed:
                    await asyncio.to_thread(desktop.turn, DesktopTurn(provider=session["provider"],
                        thread=session["external_session_id"], prompt=text, request_id=rid))
                    _prewarm_latest_assistant(req.session_id)
                    return
                await asyncio.to_thread(router.direct.submit_turn, req.session_id, text,
                                        request_id=rid, input_method="voice")
            except HTTPException as exc:
                if req.session_id not in wrist_failures and len(wrist_failures) >= 64:
                    wrist_failures.pop(next(iter(wrist_failures)))
                detail = str(exc.detail or "The assistant couldn’t complete this turn.")
                wrist_failures[req.session_id] = {"request_id": rid, "error": detail}
                logging.getLogger(__name__).warning("Watch submission failed (HTTP %s): %s", exc.status_code, detail)
            except Exception as exc:
                if req.session_id not in wrist_failures and len(wrist_failures) >= 64:
                    wrist_failures.pop(next(iter(wrist_failures)))
                detail = str(exc) or "The assistant couldn’t complete this turn."
                wrist_failures[req.session_id] = {"request_id": rid, "error": detail}
                logging.getLogger(__name__).warning("Watch submission failed (%s): %s", type(exc).__name__, detail)
            finally:
                wrist_jobs.pop(req.session_id, None)
                if wrist_job_requests.get(req.session_id) == rid:
                    wrist_job_requests.pop(req.session_id, None)
        wrist_job_requests[req.session_id] = rid
        wrist_jobs[req.session_id] = asyncio.create_task(dispatch())
        return {"status": "accepted", "request_id": rid}

    @app.get("/api/mobile/history/{session_id}")
    async def mobile_history(session_id: str, request: Request, before_seq: Optional[int] = None):
        session = router.store.db.get_session(session_id)
        if not session:
            raise HTTPException(404, "Conversation not found")
        if getattr(request.state, "cookie_only_auth", False) and session["meta"].get("desktop"):
            raise HTTPException(403, "Basic authentication required for desktop conversations")
        rows = router.store.get_messages(session_id, before_seq=before_seq, limit=40, latest=True)
        failure = wrist_failures.get(session_id)
        return {
            "messages": [{k: m[k] for k in ("id","seq","role","markdown_text","created_at")} for m in rows],
            "execution_state": session["execution_state"],
            "failed_request_id": failure["request_id"] if failure else None,
            "failed_error": failure["error"] if failure else None,
        }

    @app.get("/api/events")
    async def get_events(since: int = 0):
        return {
            "events": router.watcher.get_events_since(since),
            "latest_event_id": router.watcher.latest_event_id(),
        }

    @app.post("/api/sessions/new")
    async def new_session(req: NewSessionRequest):
        cwd = req.cwd
        if cwd and not Path(cwd).is_absolute():
            cwd = str(cfg.workspaces_root / cwd)
        rec = router.store.create_session(backend=req.backend, cwd=cwd, title=req.title)
        return {"active_session": rec.to_dict()}

    @app.post("/api/sessions/select")
    async def select_session(req: SelectSessionRequest):
        rec = router.store.set_active(req.session_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Session not found")
        return {"active_session": rec.to_dict()}

    @app.post("/api/sessions/attach")
    async def attach_session(req: AttachDiscoveredRequest):
        safe_meta = {k: v for k, v in (req.meta or {}).items() if k not in ("transcript_path", "jsonl_path")}
        rec = router.store.attach_discovered(
            backend=req.backend,
            external_id=req.external_session_id,
            title=req.title,
            cwd=req.cwd,
            meta=safe_meta,
        )
        return {"active_session": rec.to_dict()}

    @app.post("/api/text-turn")
    async def text_turn(req: TextTurnRequest):
        out = await router.handle_text_turn(
            req.text,
            speak=req.speak,
            session_id=req.session_id,
            request_id=req.request_id,
        )
        return out.to_dict()

    @app.post("/api/voice-turn")
    async def voice_turn(
        audio: UploadFile = File(...),
        session_id: Optional[str] = Form(None),
        request_id: Optional[str] = Form(None),
    ):
        max_audio_bytes = 15 * 1024 * 1024
        try:
            chunks = []
            total = 0
            while True:
                chunk = await audio.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_audio_bytes:
                    raise HTTPException(413, "Audio clip exceeds 15 MB limit.")
                chunks.append(chunk)
            data = b"".join(chunks)
            out = await router.handle_voice_turn(
                data,
                filename=audio.filename or "clip.webm",
                session_id=session_id,
                request_id=request_id,
            )
            return out.to_dict()
        except HTTPException:
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning("Voice turn error: %s", exc, exc_info=True)
            active = router.store.get_or_create_active()
            return {
                "transcript": "",
                "reply_text": "Voice turn failed. Check the Walk bridge log for details.",
                "spoken_text": "",
                "backend": active.backend,
                "session_id": active.id,
                "session_title": active.title,
                "cwd": active.cwd,
                "audio_url": "",
                "is_command": False,
                "error": "Voice turn failed.",
                "timing_ms": {},
            }

    @app.get("/api/audio/{filename}")
    async def get_audio(filename: str):
        safe = Path(filename).name
        target = cfg.audio_cache_dir / safe
        if not target.exists():
            raise HTTPException(status_code=404, detail="Audio clip not found")
        return FileResponse(str(target), media_type="audio/mpeg")

    @app.get("/api/playback")
    async def get_playback_state():
        return router.playback.get_client_queue_state()

    @app.get("/api/playback/{message_id}/segments/{segment_index}")
    async def prepare_playback_segment(
        message_id: str,
        segment_index: int,
        content_version: Optional[int] = None,
        mode: Optional[str] = None,
    ):
        try:
            seg = await asyncio.to_thread(
                router.playback.prepare_segment,
                message_id,
                segment_index,
                mode=mode,
                expected_content_version=content_version,
            )
        except StaleContentVersionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, IndexError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        v = int(seg["content_version"])
        m = str(seg["mode"])
        all_segs = router.store.db.list_playback_segments(
            message_id,
            content_version=v,
            mode=m,
        )
        return {
            "message_id": str(seg["message_id"]),
            "content_version": v,
            "mode": m,
            "segment_index": int(seg["segment_index"]),
            "total_segments": len(all_segs),
            "status": str(seg["status"]),
            "audio_url": (
                f"/api/playback/{message_id}/segments/{segment_index}/audio"
                f"?content_version={v}&mode={m}"
            ),
        }

    @app.get("/api/playback/{message_id}/segments/{segment_index}/audio")
    async def get_playback_segment_audio(
        message_id: str,
        segment_index: int,
        content_version: Optional[int] = None,
        mode: Optional[str] = None,
    ):
        try:
            path = await asyncio.to_thread(
                router.playback.get_segment_audio_path,
                message_id,
                segment_index,
                mode=mode,
                expected_content_version=content_version,
            )
        except StaleContentVersionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, IndexError, FileNotFoundError, RuntimeError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cache_root = cfg.audio_cache_dir.resolve()
        resolved = path.resolve()
        try:
            resolved.relative_to(cache_root)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Segment audio path outside cache directory") from exc
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail="Segment audio not found")
        return FileResponse(str(resolved), media_type="audio/mpeg")

    @app.post("/api/playback/{message_id}/ack")
    async def post_playback_ack(message_id: str, req: PlaybackAckRequest):
        event = req.event.strip()
        try:
            if event == "started":
                item = router.playback.ack_started(
                    message_id,
                    segment_index=req.segment_index,
                    expected_content_version=req.content_version,
                )
            elif event == "progress":
                item = router.playback.ack_progress(
                    message_id,
                    req.segment_index,
                    req.offset_sec,
                    expected_content_version=req.content_version,
                )
            elif event == "paused":
                item = router.playback.ack_paused(
                    message_id,
                    req.segment_index,
                    req.offset_sec,
                    expected_content_version=req.content_version,
                )
            elif event == "segment_completed":
                item = router.playback.ack_segment_completed(
                    message_id,
                    req.segment_index,
                    expected_content_version=req.content_version,
                )
            elif event == "answer_completed":
                item = router.playback.ack_answer_completed(
                    message_id,
                    expected_content_version=req.content_version,
                )
            elif event == "interrupted":
                item = router.playback.ack_interrupted(
                    message_id,
                    segment_index=req.segment_index,
                    offset_sec=req.offset_sec,
                    expected_content_version=req.content_version,
                )
            elif event == "failed":
                item = router.playback.ack_failed(
                    message_id,
                    error_text=req.error_text,
                    expected_content_version=req.content_version,
                )
            else:
                raise HTTPException(status_code=400, detail=f"Invalid ack event: {req.event!r}")
        except StaleContentVersionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, IndexError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {"ok": True, "item": item}

    @app.post("/api/playback/control")
    async def post_playback_control(req: PlaybackControlRequest):
        action = req.action.strip()
        try:
            if action == "pause":
                item = router.playback.pause(req.message_id)
            elif action == "resume":
                item = router.playback.resume(req.message_id)
            elif action == "skip":
                item = router.playback.skip(req.message_id)
            elif action == "repeat":
                item = router.playback.repeat(req.message_id)
            elif action == "interrupt":
                item = router.playback.interrupt_for_reply()
            elif action == "resume_interrupt":
                item = router.playback.resume_after_interrupt()
            elif action == "play":
                if not req.message_id:
                    raise HTTPException(status_code=400, detail="message_id is required for play")
                item = await asyncio.to_thread(
                    router.playback.play_message,
                    req.message_id,
                    manual=True,
                    mode=req.mode,
                    read_code=req.read_code,
                )
            elif action == "play_from_beginning":
                item = router.playback.play_from_beginning(req.message_id)
            else:
                raise HTTPException(status_code=400, detail=f"Invalid playback control action: {req.action!r}")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {"ok": True, "item": item, "state": router.playback.get_client_queue_state()}

    @app.post("/api/warmup")
    async def warmup():
        import asyncio

        await asyncio.gather(
            asyncio.to_thread(router.stt.warmup),
            asyncio.to_thread(router.tts.warmup),
        )
        return {"ok": True}

    @app.post("/api/direct/sessions")
    async def create_direct_session(req: DirectSessionCreateRequest):
        cwd = req.cwd.strip()
        if cfg.mobile_only and (req.control_method != "walk-app-server" or cwd not in workspace_names()
                                or not (cfg.workspaces_root / cwd).resolve().is_relative_to(cfg.workspaces_root.resolve())):
            raise HTTPException(400, "Choose a project from the Walk list.")
        if not cwd:
            cwd = str(cfg.default_cwd)
        elif not Path(cwd).is_absolute():
            cwd = str(cfg.workspaces_root / cwd)
        try:
            sess = await asyncio.to_thread(
                router.direct.create_session,
                cwd=cwd,
                title=req.title,
                model=req.model,
                control_method=req.control_method,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ControllerError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if cfg.mobile_only:
            router.store.set_active(sess["id"])
        return {"session": sess}

    @app.post("/api/direct/sessions/{session_id}/resume")
    async def resume_direct_session(session_id: str):
        try:
            session = await asyncio.to_thread(router.direct.resume_session, session_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ControllerError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"session": session}

    @app.post("/api/direct/sessions/{session_id}/turns")
    async def submit_direct_turn(session_id: str, req: DirectTurnRequest):
        try:
            res = await asyncio.to_thread(
                router.direct.submit_turn,
                session_id,
                req.prompt,
                request_id=req.request_id,
                input_method=req.input_method,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except UncertainDeliveryError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except ControllerError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        if res.get("duplicate"):
            raise HTTPException(
                status_code=409,
                detail=f"Duplicate request_id {res.get('request_id')!r}",
            )

        result_obj = res.get("result")
        return {
            "duplicate": False,
            "request_id": res.get("request_id"),
            "turn_id": res.get("turn_id"),
            "status": res.get("status"),
            "outbox": res.get("outbox"),
            "user_message": res.get("user_message"),
            "assistant_message": res.get("assistant_message"),
            "session": res.get("session"),
            "result": (
                dataclasses.asdict(result_obj)
                if dataclasses.is_dataclass(result_obj)
                else result_obj
            ),
        }

    @app.get("/api/direct/sessions/{session_id}")
    async def get_direct_session_status(session_id: str):
        try:
            info = await asyncio.to_thread(router.direct.get_status, session_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ControllerError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        sess = router.store.db.get_session(session_id)
        ctrl = router.direct._controller_for(str(sess["control_method"]), str(sess["external_session_id"]))
        return {
            "session": sess,
            "status": dataclasses.asdict(info),
            "capabilities": dataclasses.asdict(ctrl.capabilities),
        }

    @app.get("/api/direct/sessions/{session_id}/messages")
    async def get_direct_session_messages(
        session_id: str,
        limit: int = 50,
        before_seq: Optional[int] = None,
        after_seq: Optional[int] = None,
        latest: bool = False,
    ):
        try:
            router.direct._require_owned_session(session_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        messages = router.store.get_messages(
            session_id,
            limit=limit,
            before_seq=before_seq,
            after_seq=after_seq,
            latest=latest,
        )
        return {"session_id": session_id, "messages": messages}

    @app.post("/api/direct/sessions/{session_id}/interrupt")
    async def interrupt_direct_session(session_id: str):
        try:
            await asyncio.to_thread(router.direct.interrupt_turn, session_id)
        except UnsupportedCapabilityError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ControllerError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {
            "ok": True,
            "session_id": session_id,
            "session": router.store.db.get_session(session_id),
        }

    @app.post("/api/direct/sessions/{session_id}/steer")
    async def steer_direct_session(session_id: str, req: DirectSteerRequest):
        try:
            turn_id = await asyncio.to_thread(
                router.direct.steer_turn,
                session_id,
                req.prompt,
                expected_turn_id=req.expected_turn_id,
                request_id=req.request_id,
            )
        except UnsupportedCapabilityError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except UncertainDeliveryError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except ControllerError as exc:
            status = 409 if "No active turn_id" in str(exc) else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"ok": True, "session_id": session_id, "turn_id": turn_id}

    if cfg.web_dir.exists():
        app.mount("/", StaticFiles(directory=str(cfg.web_dir), html=True), name="web")

    return app
