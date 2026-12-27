"""Mobile access to desktop-owned conversations. Never trust a client-supplied path."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .controllers.base import ControllerError
from .transcripts import ClaudeTranscriptReader, AntigravityTranscriptReader
from .transcripts.antigravity import _lookup_summary_metadata

PROVIDERS = {"codex", "claude", "antigravity-desktop"}


class DesktopTurn(BaseModel):
    provider: str
    thread: str = ""
    project: str = ""
    prompt: str = Field(min_length=1, max_length=16000)
    request_id: uuid.UUID


def valid_id(value):
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError, TypeError):
        return False


def checked_project(root, name):
    if not name or name.startswith(".") or "/" in name or "\\" in name or ":" in name:
        raise HTTPException(400, "Choose a project from the desktop.")
    path = (root / name).resolve()
    if path.parent != root.resolve() or not path.is_dir():
        raise HTTPException(400, "Project unavailable.")
    return path


def run_cli(args, cwd):
    result = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf8", errors="replace", timeout=300)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = {}
    if result.returncode or not isinstance(data, dict) or data.get("error") or data.get("is_error"):
        raise HTTPException(502, "Check the desktop provider login and connection before retrying.")
    return data


def agentapi():
    server = os.environ.get("WALK_ANTIGRAVITY_SERVER")
    if server and Path(server).is_file() and os.environ.get("ANTIGRAVITY_LS_ADDRESS"):
        return [server, "agentapi"]
    name = "agentapi.exe" if os.name == "nt" else "agentapi"
    path = shutil.which(name) or str(Path.home() / ".gemini" / "antigravity" / "bin" / name)
    if not Path(path).is_file() or not os.environ.get("ANTIGRAVITY_LS_ADDRESS"):
        raise HTTPException(503, "Start Walk from an authenticated Antigravity terminal with agentapi.")
    return [path]


class Desktop:
    def __init__(self, router):
        self.router = router
        self.db = router.store.db
        self.cfg = router.config
        self.codex = router.direct.app_server
        self.lock = threading.RLock()
        self.busy = set()
        self._preforked: dict[str, tuple[Any, str, set[str]]] = {}

    def catalog(self, provider):
        if provider not in PROVIDERS:
            raise HTTPException(400, "Unknown provider.")
        rows = {}
        allowed = self.cfg.allowed_session_ids

        def add(key, title, cwd, updated, path=None):
            if valid_id(key) and (not allowed or key in allowed):
                rows[key] = dict(id=key, title=title[:160] or key[:8], project=Path(cwd).name,
                                 updated=int(updated), cwd=cwd, path=path)

        if provider == "codex":
            for thread in self.codex.list_desktop_threads():
                add(thread["id"], thread.get("name") or thread.get("preview") or "Codex",
                    thread.get("cwd") or "", thread.get("updatedAt") or 0)
        elif provider == "claude":
            root = self.cfg.claude_projects_dir
            for path in root.glob("*/*.jsonl"):
                if not valid_id(path.stem) or not path.resolve().is_relative_to(root.resolve()):
                    continue
                try:
                    cwd = title = ""
                    with path.open(encoding="utf8", errors="replace") as stream:
                        for _ in range(80):
                            line = stream.readline()
                            if not line:
                                break
                            obj = json.loads(line)
                            if obj.get("isSidechain"):
                                cwd = ""
                                break
                            cwd = cwd or obj.get("cwd")
                            if obj.get("type") == "user" and not obj.get("isMeta"):
                                text = obj.get("message", {}).get("content")
                                if isinstance(text, str) and text.strip():
                                    title = text.strip()
                                    if cwd:
                                        break
                    if cwd:
                        add(path.stem, title or Path(cwd).name, cwd, path.stat().st_mtime, path)
                except (OSError, ValueError, AttributeError):
                    continue
        else:
            root = self.cfg.antigravity_brain_dir
            for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
                if not path.resolve().is_relative_to(root.resolve()):
                    continue
                key = path.parents[2].name
                meta = _lookup_summary_metadata(path, key)
                if not meta.get("is_subagent"):
                    add(key, meta.get("title") or "Antigravity " + key[:8], meta.get("cwd") or "",
                        path.stat().st_mtime, path)
        return rows

    def listing(self, provider):
        return [{k: row[k] for k in ("id", "title", "project", "updated")}
                for row in sorted(self.catalog(provider).values(), key=lambda r:r["updated"], reverse=True)]

    def resolve(self, provider, key):
        row = self.catalog(provider).get(key)
        if not row:
            raise HTTPException(404, "This desktop thread is unavailable. Refresh conversations.")
        return row

    def messages(self, provider, row):
        key = row["id"]
        if provider == "codex":
            turns = self.codex.get_history(key)
            for turn in turns:
                for item in turn.get("items", []):
                    if item["type"] == "userMessage":
                        text = "\n".join(c.get("text", "") for c in item["content"] if c["type"] == "text")
                        role, source = "user", "codex:user:turn:"
                    elif item["type"] == "agentMessage" and item.get("phase") != "commentary":
                        role, source, text = "assistant", "codex:turn:", item.get("text", "")
                    else:
                        continue
                    if text.strip():
                        stamp = item.get("completedAtMs") or item.get("startedAtMs")
                        date = datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat() if stamp else None
                        yield role, source + turn["id"], text, date
        else:
            reader = ClaudeTranscriptReader() if provider == "claude" else AntigravityTranscriptReader()
            result = reader.read_file(row["path"], external_session_id=key)
            for m in result.messages:
                if m.external_session_id == key and not m.is_subagent and m.is_final and not m.truncated:
                    yield m.role, m.source_message_id, m.markdown_text, m.created_at

    def open(self, provider, key, *, skip_sources: Optional[set[str]] = None):
        row = self.resolve(provider, key)
        history = list(self.messages(provider, row))
        with self.lock:
            s = self.db.get_session_by_external(provider, key)
            if not s:
                s = self.db.create_session(provider=provider, source="discovered", external_session_id=key,
                    cwd=row["cwd"], title=row["title"], project=row["project"], meta={"desktop": True})
            if s["control_method"] != "walk-app-server" and not s["meta"].get("desktop"):
                raise HTTPException(409, "Session is managed by another integration.")
            with self.db.connection() as conn:
                seen = {r[0] for r in conn.execute("SELECT source_message_id FROM messages WHERE session_id=?", (s["id"],))}
            if skip_sources:
                seen |= skip_sources
            for role, source, text, date in history:
                if source not in seen:
                    self.db.append_message(session_id=s["id"], role=role, source_message_id=source,
                        markdown_text=text, created_at=date, ignore_duplicate=True, is_authoritative=True)
            return {"session": s["id"], "thread": key, "title": s["title"]}

    def _fork_locked_codex_thread(self, key: str, cwd: str) -> tuple[Any, str, set[str]]:
        try:
            fork_writer, fork_info = self.router.direct.fork_writer(
                "walk-app-server", key, cwd=cwd or None
            )
        except (ControllerError, AttributeError, NotImplementedError) as exc:
            raise HTTPException(
                409,
                "This Codex conversation is open in the Codex desktop app. Switch away from or close it on your Mac, then retry.",
            ) from exc
        fork_id = fork_info.external_session_id
        pre_turns = self.codex.get_history(fork_id)
        skip_sources = {
            f"codex:user:turn:{t.get('id')}"
            for t in pre_turns
            if isinstance(t, dict) and t.get("id")
        } | {
            f"codex:turn:{t.get('id')}"
            for t in pre_turns
            if isinstance(t, dict) and t.get("id")
        }
        return fork_writer, fork_id, skip_sources

    def preflight_codex_turn(self, key: str, cwd: str) -> None:
        turns = self.codex.get_history(key)
        if turns and turns[-1].get("status") == "inProgress":
            raise HTTPException(409, "Wait for the current desktop turn to finish.")
        with self.lock:
            if key in self._preforked:
                return
        writer = self.router.direct._controller_for("walk-app-server", key)
        try:
            writer.resume_session(key, cwd=cwd or None)
        except ControllerError as exc:
            msg = str(exc)
            if "already has an active writer" in msg.lower():
                forked = self._fork_locked_codex_thread(key, cwd)
                with self.lock:
                    self._preforked[key] = forked
                return
            raise HTTPException(502, f"Codex unavailable: {msg}") from exc

    def turn(self, req):
        provider, key, prompt = req.provider, req.thread, req.prompt.strip()
        if provider not in PROVIDERS or not prompt:
            raise HTTPException(400, "Select a provider and enter a message.")
        if key:
            row = self.resolve(provider, key)
            cwd = row["cwd"]
        else:
            if self.cfg.allowed_session_ids:
                raise HTTPException(403, "Only approved conversations are available.")
            cwd = str(checked_project(self.cfg.workspaces_root, req.project))
        if provider != "antigravity-desktop" and (not cwd or not Path(cwd).is_dir()):
            raise HTTPException(409, "The original project folder is unavailable.")
        destination = (provider, key or cwd)
        rid = str(req.request_id)
        with self.lock:
            if destination in self.busy:
                raise HTTPException(409, "A Walk turn is already running here.")
            with self.db.transaction() as conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS desktop_requests
                    (id TEXT PRIMARY KEY, provider TEXT, thread TEXT, state TEXT)""")
                existing = conn.execute("SELECT state FROM desktop_requests WHERE id=?", (rid,)).fetchone()
                if existing:
                    if existing[0] == "started":
                        conn.execute(
                            "UPDATE desktop_requests SET provider=?, thread=? WHERE id=?",
                            (provider, key, rid),
                        )
                    else:
                        raise HTTPException(409, "Already submitted. Refresh history before retrying.")
                else:
                    conn.execute(
                        "INSERT INTO desktop_requests VALUES (?,?,?,'started')",
                        (rid, provider, key),
                    )
            self.busy.add(destination)
        dispatched = False
        original_key = key
        skip_sources: set[str] = set()
        try:
            if provider == "codex":
                if key:
                    turns = self.codex.get_history(key)
                    if turns and turns[-1].get("status") == "inProgress":
                        raise HTTPException(409, "Wait for the current desktop turn to finish.")
                    with self.lock:
                        preforked = self._preforked.pop(key, None)
                    if preforked is not None:
                        writer, key, skip_sources = preforked
                    else:
                        writer = self.router.direct._controller_for("walk-app-server", key)
                else:
                    writer, info = self.router.direct.create_writer("walk-app-server", cwd)
                    key = info.external_session_id
                dispatched = True
                try:
                    result = writer.submit_turn(key, prompt, cwd=cwd, client_user_message_id=rid)
                except ControllerError as exc:
                    if "already has an active writer" in str(exc).lower() and original_key and key == original_key:
                        dispatched = False
                        writer, key, skip_sources = self._fork_locked_codex_thread(original_key, cwd)
                        dispatched = True
                        result = writer.submit_turn(key, prompt, cwd=cwd, client_user_message_id=rid)
                    else:
                        raise
                if result.external_session_id != key or result.status != "completed":
                    raise HTTPException(502, "Check the turn in Codex before retrying.")
                if original_key and key != original_key:
                    if self.cfg.allowed_session_ids and original_key in self.cfg.allowed_session_ids:
                        if isinstance(self.cfg.allowed_session_ids, set):
                            self.cfg.allowed_session_ids.add(key)
                    with self.lock:
                        existing_sess = self.db.get_session_by_external("codex", original_key)
                        if existing_sess is not None and self.db.get_session_by_external("codex", key) is None:
                            self.db.update_session(
                                existing_sess["id"],
                                external_session_id=key,
                                meta={**(existing_sess.get("meta") or {}), "desktop": True, "forked_from": original_key},
                            )
            elif provider == "claude":
                cli = self.router.adapters["claude"]._find_cli()
                flag = "--resume" if key else "--session-id"
                key = key or str(uuid.uuid4())
                dispatched = True
                data = run_cli([cli, "--output-format", "json", flag, key, "-p", "--", prompt], cwd)
                if data.get("session_id") != key:
                    raise HTTPException(502, "Claude did not confirm the requested thread.")
            else:
                cli = agentapi()
                if prompt.startswith("-"):
                    raise HTTPException(400, "Start your message with a word.")
                dispatched = True
                if key:
                    run_cli([*cli, "send-message", "--as-user", "--", key, prompt], cwd or None)
                else:
                    data = run_cli([*cli, "new-conversation", "--title=Walk: " + prompt[:48], "--", prompt], cwd)
                    key = data.get("conversation_id") or data.get("conversationId") or data.get("id")
                    if not valid_id(key):
                        raise HTTPException(502, "Check Antigravity for the new conversation before retrying.")
            with self.db.transaction() as conn:
                conn.execute("UPDATE desktop_requests SET thread=?, state='sent' WHERE id=?", (key,rid))
            for _ in range(12):
                if key in self.catalog(provider):
                    return self.open(provider, key, skip_sources=skip_sources)
                time.sleep(.5)
            raise HTTPException(502, "Sent. Refresh desktop conversations to load the result.")
        except Exception:
            if not dispatched:
                with self.db.transaction() as conn:
                    conn.execute("DELETE FROM desktop_requests WHERE id=? AND state='started'", (rid,))
            raise
        finally:
            with self.lock:
                self.busy.discard(destination)
