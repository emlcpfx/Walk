"""Read-only client and evidence model for the installed `lpm` CLI and local state."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from .models import ProviderName

DEFAULT_LPM_EXE = Path.home() / "AppData" / "Local" / "lpm" / "lpm-cli.exe"
DEFAULT_LAYOUT_PATH = Path.home() / ".lpm" / "terminals.json"
DEFAULT_CHECKPOINTS_PATH = Path.home() / ".lpm" / "agent-checkpoints.json"
DEFAULT_AGY_BINDINGS_DIR = Path(__file__).resolve().parents[1] / "data" / "agy-bindings"
DEFAULT_LIFECYCLE_BINDINGS_DIR = Path(__file__).resolve().parents[1] / "data" / "lifecycle-bindings"
DEFAULT_LEGACY_AGY_TABS_DIR = Path(__file__).resolve().parents[1] / "data" / "agy-tabs"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class LpmDeliveryUnknownError(RuntimeError):
    """Raised when `lpm send` times out and delivery state is uncertain."""


class LpmSendError(RuntimeError):
    """Raised when `lpm send` declines or fails to queue a prompt."""


def flatten_layout_tabs(node: Any) -> Iterator[dict[str, Any]]:
    """Recursively yield tab dicts from nested `lpm` layout structures."""
    if isinstance(node, list):
        for child in node:
            yield from flatten_layout_tabs(child)
    elif isinstance(node, dict):
        tabs = node.get("tabs", [])
        if isinstance(tabs, list):
            for tab in tabs:
                if isinstance(tab, dict):
                    yield tab
        for key, child in node.items():
            if key != "tabs":
                yield from flatten_layout_tabs(child)


def normalize_lpm_provider(raw_provider: str, *, action_name: str = "") -> str:
    """Normalize an `lpm` provider or action name to Walk's canonical provider."""
    raw = str(raw_provider or "").strip().lower()
    action = str(action_name or "").strip().lower()
    if raw == "claude" or raw == "claude_code":
        return "claude"
    if raw == "codex":
        return "codex"
    if raw in ("antigravity-cli", "agy-cli"):
        return "antigravity-cli"
    if raw in ("antigravity-desktop", "agy-desktop"):
        return "antigravity-desktop"
    if raw in ("antigravity", "agy") or action in ("antigravity", "agy"):
        return "antigravity-cli"
    return raw


def normalize_agent_status(value: str) -> str:
    """Map raw `lpm status` value strings to normalized operational states."""
    low = str(value or "").strip().lower()
    if low in ("running", "working", "busy", "paused"):
        return "working"
    if low in ("waiting", "needs-you", "asking", "needs_you"):
        return "waiting"
    if low in ("done", "ready", "idle", "finished"):
        return "idle"
    if low in ("error", "failed", "crashed"):
        return "error"
    return "unknown"


def extract_provider_from_status_key(key: str) -> str:
    """Infer canonical provider from an `lpm status` key prefix when unambiguous."""
    text = str(key or "").strip().lower()
    if text.startswith("claude_code_") or text.startswith("walk_claude_"):
        return "claude"
    if text.startswith("codex_") or text.startswith("walk_codex_"):
        return "codex"
    if text.startswith("agy_") or text.startswith("walk_antigravity-cli_") or text.startswith("walk_agy_"):
        return "antigravity-cli"
    return ""


def _extract_session_id_from_status_key(key: str, pane_id: str) -> str:
    """Extract a vendor session ID from status keys when encoded and distinct from pane_id."""
    text = str(key or "").strip()
    for prefix in ("claude_code_", "codex_", "agy_"):
        if text.startswith(prefix):
            if pane_id and text.startswith(f"{prefix}{pane_id}__"):
                return text[len(f"{prefix}{pane_id}__") :].strip()
            if prefix == "claude_code_":
                candidate = text[len(prefix) :].strip()
                if candidate and candidate != pane_id:
                    return candidate
            return ""
    for prefix in ("walk_claude_", "walk_codex_", "walk_antigravity-cli_", "walk_agy_"):
        if text.startswith(prefix) and pane_id and text.startswith(f"{prefix}{pane_id}__"):
            return text[len(f"{prefix}{pane_id}__") :].strip()
    return ""


@dataclass(frozen=True)
class LayoutTabHint:
    """Persisted tab layout entry from `~/.lpm/terminals.json` (hint only, never liveness proof)."""

    project: str
    pane_id: str
    history_key: str
    provider: str
    external_session_id: str
    label: str = ""
    action_name: str = ""
    resume_cmd: str = ""
    agent_reports: bool = False
    terminal_instance_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class LayoutSnapshot:
    """Parsed snapshot of `~/.lpm/terminals.json`."""

    exists: bool
    valid: bool
    error: str = ""
    tabs: list[LayoutTabHint] = field(default_factory=list)


@dataclass(frozen=True)
class LiveStatusEntry:
    """Single live status entry from `lpm-cli.exe status --json`."""

    project: str
    pane_id: str
    key: str
    value: str
    paused_at: int = 0
    shells: list[Any] = field(default_factory=list)
    timestamp: int = 0
    timestamp_relative: str = ""
    normalized_agent_status: str = "unknown"
    extracted_session_id: str = ""
    provider: str = ""
    session_id: str = ""
    terminal_instance_id: str = ""


@dataclass
class LpmStatusSnapshot:
    """Live operational status snapshot from `lpm-cli.exe status --json`."""

    cli_available: bool
    app_reachable: bool
    window_ready: bool
    timed_out: bool = False
    error: str = ""
    unanswered: list[str] = field(default_factory=list)
    entries: list[LiveStatusEntry] = field(default_factory=list)
    by_pane_id: dict[str, list[LiveStatusEntry]] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckpointHint:
    """Historical pane/session correlation entry from `~/.lpm/agent-checkpoints.json`."""

    pane_id: str
    external_session_id: str
    history_key: str
    project: str
    provider: str = ""
    ended: bool = False
    at: Any = None


@dataclass(frozen=True)
class AgyHookBinding:
    """Per-conversation Antigravity hook binding written by `lpm_agy_hook.py`."""

    conversation_id: str
    provider: ProviderName
    pane_id: str
    project: str = ""
    cwd: str = ""
    transcript_path: str = ""
    hook_event_name: str = ""
    updated_at: str = ""
    binding_source: str = "agy_hook"


@dataclass(frozen=True)
class LifecycleBinding:
    """Per-pane Walk lifecycle hook registration written by `walk_lifecycle_hook.py`."""

    provider: str
    external_session_id: str
    pane_id: str
    project: str = ""
    terminal_instance_id: str = ""
    event_type: str = ""
    agent_state: str = "unknown"
    recorded_at: str = ""
    active: bool = True
    binding_source: str = "lifecycle_hook"


class LpmClient:
    """Encapsulates read-only `lpm` CLI queries, local state hints, and safe prompt send."""

    def __init__(
        self,
        *,
        lpm_exe: Path = DEFAULT_LPM_EXE,
        terminals_path: Path = DEFAULT_LAYOUT_PATH,
        checkpoints_path: Path = DEFAULT_CHECKPOINTS_PATH,
        agy_bindings_dir: Path = DEFAULT_AGY_BINDINGS_DIR,
        lifecycle_bindings_dir: Path = DEFAULT_LIFECYCLE_BINDINGS_DIR,
        legacy_agy_tabs_dir: Optional[Path] = None,
        status_timeout_sec: float = 4.0,
        send_timeout_sec: float = 10.0,
    ) -> None:
        self.lpm_exe = Path(lpm_exe)
        self.terminals_path = Path(terminals_path)
        self.checkpoints_path = Path(checkpoints_path)
        self.agy_bindings_dir = Path(agy_bindings_dir)
        self.lifecycle_bindings_dir = Path(lifecycle_bindings_dir)
        self.legacy_agy_tabs_dir = Path(legacy_agy_tabs_dir) if legacy_agy_tabs_dir else None
        self.status_timeout_sec = float(status_timeout_sec)
        self.send_timeout_sec = float(send_timeout_sec)

    def read_layout(self) -> LayoutSnapshot:
        """Read `~/.lpm/terminals.json` as a non-authoritative layout hint."""
        if not self.terminals_path.exists():
            return LayoutSnapshot(exists=False, valid=False, error="terminals.json not found")
        try:
            raw_text = self.terminals_path.read_text(encoding="utf-8-sig")
            if not raw_text.strip():
                return LayoutSnapshot(exists=True, valid=False, error="terminals.json is empty")
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return LayoutSnapshot(exists=True, valid=False, error=f"Malformed terminals.json: {exc}")

        if not isinstance(data, dict):
            return LayoutSnapshot(exists=True, valid=False, error="terminals.json root is not an object")

        projects_node = data.get("projects")
        if projects_node is None:
            return LayoutSnapshot(exists=True, valid=True, tabs=[])
        if not isinstance(projects_node, (dict, list)):
            return LayoutSnapshot(exists=True, valid=False, error="terminals.json 'projects' has invalid type")

        tabs: list[LayoutTabHint] = []
        if isinstance(projects_node, dict):
            project_items = list(projects_node.items())
        else:
            project_items = [("", item) for item in projects_node]

        for proj_name, proj_data in project_items:
            if not isinstance(proj_data, dict):
                continue
            for tab in flatten_layout_tabs(proj_data):
                pane_id = str(tab.get("keptId") or tab.get("id") or "").strip()
                history_key = str(tab.get("historyKey") or "").strip()
                agent = tab.get("agentSession")
                agent_dict = agent if isinstance(agent, dict) else {}
                action_name = str(tab.get("actionName") or "").strip()
                raw_provider = str(agent_dict.get("provider") or "").strip()
                provider = normalize_lpm_provider(raw_provider, action_name=action_name)
                ext_sid = str(agent_dict.get("sessionId") or "").strip()

                # Optional legacy data/agy-tabs/<pane>.json compatibility
                if (
                    not ext_sid
                    and self.legacy_agy_tabs_dir is not None
                    and action_name.lower() == "antigravity"
                    and pane_id
                ):
                    legacy_file = self.legacy_agy_tabs_dir / f"{Path(pane_id).name}.json"
                    if legacy_file.exists():
                        try:
                            legacy_data = json.loads(legacy_file.read_text(encoding="utf-8"))
                            if isinstance(legacy_data, dict):
                                legacy_prov = str(legacy_data.get("provider") or "").strip().lower()
                                legacy_sid = str(legacy_data.get("sessionId") or "").strip()
                                if legacy_prov in ("antigravity", "antigravity-cli", "agy") and legacy_sid:
                                    provider = "antigravity-cli"
                                    ext_sid = legacy_sid
                        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                            pass

                tabs.append(
                    LayoutTabHint(
                        project=str(proj_name or ""),
                        pane_id=pane_id,
                        history_key=history_key,
                        provider=provider,
                        external_session_id=ext_sid,
                        label=str(tab.get("label") or ""),
                        action_name=action_name,
                        resume_cmd=str(tab.get("resumeCmd") or ""),
                        agent_reports=bool(tab.get("agentReports", False)),
                        terminal_instance_id=str(
                            tab.get("terminalInstanceId")
                            or tab.get("terminal_instance_id")
                            or tab.get("lpmSessionId")
                            or ""
                        ).strip(),
                        raw=tab,
                    )
                )

        return LayoutSnapshot(exists=True, valid=True, tabs=tabs)

    def read_status(self) -> LpmStatusSnapshot:
        """Query `lpm-cli.exe status --json` for live operational agent states."""
        if not self.lpm_exe.exists():
            return LpmStatusSnapshot(
                cli_available=False,
                app_reachable=False,
                window_ready=False,
                error="lpm-cli.exe not found",
            )
        try:
            proc = subprocess.run(
                [str(self.lpm_exe), "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=self.status_timeout_sec,
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return LpmStatusSnapshot(
                cli_available=True,
                app_reachable=False,
                window_ready=False,
                timed_out=True,
                error="lpm status timed out",
            )
        except OSError as exc:
            return LpmStatusSnapshot(
                cli_available=True,
                app_reachable=False,
                window_ready=False,
                error=f"Failed to invoke lpm-cli.exe: {exc}",
            )

        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            err_msg = (proc.stderr or "").strip() or f"lpm status exited {proc.returncode} with empty output"
            return LpmStatusSnapshot(
                cli_available=True,
                app_reachable=False,
                window_ready=False,
                error=err_msg[:200],
            )

        try:
            payload = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            return LpmStatusSnapshot(
                cli_available=True,
                app_reachable=False,
                window_ready=False,
                error=f"Malformed lpm status JSON: {exc}",
            )

        if not isinstance(payload, dict):
            return LpmStatusSnapshot(
                cli_available=True,
                app_reachable=False,
                window_ready=False,
                error="lpm status JSON root is not an object",
            )

        app_reachable = bool(payload.get("appReachable", False))
        window_ready = bool(payload.get("windowReady", False))
        unanswered_raw = payload.get("unanswered") or []
        unanswered = [str(x) for x in unanswered_raw] if isinstance(unanswered_raw, list) else []

        entries: list[LiveStatusEntry] = []
        by_pane: dict[str, list[LiveStatusEntry]] = {}
        projects = payload.get("projects") or []
        if isinstance(projects, list):
            for proj in projects:
                if not isinstance(proj, dict):
                    continue
                proj_name = str(proj.get("name") or "")
                statuses = proj.get("statuses") or []
                if not isinstance(statuses, list):
                    continue
                for st in statuses:
                    if not isinstance(st, dict):
                        continue
                    pane_id = str(st.get("paneID") or st.get("paneId") or "").strip()
                    key = str(st.get("key") or "").strip()
                    val = str(st.get("value") or "").strip()
                    agent_obj = st.get("agentSession")
                    agent_dict = agent_obj if isinstance(agent_obj, dict) else {}
                    explicit_sid = str(
                        st.get("sessionId")
                        or st.get("session_id")
                        or st.get("conversationId")
                        or st.get("conversation_id")
                        or agent_dict.get("sessionId")
                        or agent_dict.get("session_id")
                        or ""
                    ).strip()
                    raw_prov = str(st.get("provider") or agent_dict.get("provider") or "").strip()
                    provider = extract_provider_from_status_key(key) or (
                        normalize_lpm_provider(raw_prov) if raw_prov else ""
                    )
                    extracted_sid = _extract_session_id_from_status_key(key, pane_id)
                    term_instance_id = str(
                        st.get("terminalInstanceId")
                        or st.get("terminal_instance_id")
                        or st.get("lpmSessionId")
                        or agent_dict.get("terminalInstanceId")
                        or agent_dict.get("terminal_instance_id")
                        or ""
                    ).strip()
                    entry = LiveStatusEntry(
                        project=proj_name,
                        pane_id=pane_id,
                        key=key,
                        value=val,
                        paused_at=int(st.get("pausedAt") or 0),
                        shells=list(st.get("shells") or []) if isinstance(st.get("shells"), list) else [],
                        timestamp=int(st.get("timestamp") or 0),
                        timestamp_relative=str(st.get("timestampRelative") or ""),
                        normalized_agent_status=normalize_agent_status(val),
                        extracted_session_id=extracted_sid,
                        provider=provider,
                        session_id=explicit_sid or extracted_sid,
                        terminal_instance_id=term_instance_id,
                    )
                    entries.append(entry)
                    if pane_id:
                        by_pane.setdefault(pane_id, []).append(entry)

        err_text = ""
        if proc.returncode != 0 and not app_reachable:
            err_text = (proc.stderr or "").strip()[:200] or f"lpm status exited {proc.returncode}"

        return LpmStatusSnapshot(
            cli_available=True,
            app_reachable=app_reachable,
            window_ready=window_ready,
            error=err_text,
            unanswered=unanswered,
            entries=entries,
            by_pane_id=by_pane,
        )

    def read_checkpoints(self) -> list[CheckpointHint]:
        """Read `~/.lpm/agent-checkpoints.json` as historical correlation hints."""
        if not self.checkpoints_path.exists():
            return []
        try:
            raw_text = self.checkpoints_path.read_text(encoding="utf-8-sig")
            if not raw_text.strip():
                return []
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []

        items = data if isinstance(data, list) else (list(data.values()) if isinstance(data, dict) else [])
        hints: list[CheckpointHint] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_session = str(item.get("session") or "").strip()
            raw_provider = str(item.get("provider") or "").strip()
            if "/" in raw_session:
                session_prefix, ext_sid = raw_session.split("/", 1)
                provider = normalize_lpm_provider(raw_provider or session_prefix)
            else:
                ext_sid = raw_session
                provider = normalize_lpm_provider(raw_provider) if raw_provider else ""
            hints.append(
                CheckpointHint(
                    pane_id=str(item.get("pane") or "").strip(),
                    external_session_id=ext_sid.strip(),
                    history_key=str(item.get("key") or "").strip(),
                    project=str(item.get("project") or "").strip(),
                    provider=provider,
                    ended=bool(item.get("ended", False)),
                    at=item.get("at"),
                )
            )
        return hints

    def read_agy_bindings(self) -> dict[str, AgyHookBinding]:
        """Read per-conversation Antigravity CLI hook bindings from `agy_bindings_dir`."""
        bindings: dict[str, AgyHookBinding] = {}
        if not self.agy_bindings_dir.exists() or not self.agy_bindings_dir.is_dir():
            return bindings

        for path in sorted(self.agy_bindings_dir.glob("*.json")):
            try:
                raw_text = path.read_text(encoding="utf-8")
                if not raw_text.strip():
                    continue
                data = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue

            cid = str(data.get("conversation_id") or data.get("conversationId") or "").strip()
            pane_id = str(data.get("pane_id") or data.get("paneId") or "").strip()
            transcript_path = str(data.get("transcript_path") or data.get("transcriptPath") or "").strip()
            raw_provider = str(data.get("provider") or "").strip().lower()

            if not cid or not pane_id:
                continue
            # Never allow Desktop Antigravity sessions to bind to an lpm pane.
            if raw_provider == "antigravity-desktop":
                continue
            norm_tp = transcript_path.replace("\\", "/").lower()
            if norm_tp and "antigravity-cli" not in norm_tp:
                continue

            bindings[cid] = AgyHookBinding(
                conversation_id=cid,
                provider="antigravity-cli",
                pane_id=pane_id,
                project=str(data.get("project") or "").strip(),
                cwd=str(data.get("cwd") or "").strip(),
                transcript_path=transcript_path,
                hook_event_name=str(data.get("hook_event_name") or data.get("hookEventName") or "").strip(),
                updated_at=str(data.get("updated_at") or "").strip(),
                binding_source="agy_hook",
            )
        return bindings

    def read_lifecycle_bindings(self) -> list[LifecycleBinding]:
        """Read per-pane Walk lifecycle registrations from `lifecycle_bindings_dir`."""
        bindings: list[LifecycleBinding] = []
        if not self.lifecycle_bindings_dir.exists() or not self.lifecycle_bindings_dir.is_dir():
            return bindings

        for path in sorted(self.lifecycle_bindings_dir.glob("*.json")):
            try:
                raw_text = path.read_text(encoding="utf-8")
                if not raw_text.strip():
                    continue
                data = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue

            provider = normalize_lpm_provider(str(data.get("provider") or "").strip())
            ext_sid = str(
                data.get("external_session_id")
                or data.get("sessionId")
                or data.get("conversationId")
                or ""
            ).strip()
            pane_id = str(data.get("pane_id") or data.get("paneId") or "").strip()
            if not provider or not ext_sid or not pane_id:
                continue
            if provider == "antigravity-desktop":
                continue

            bindings.append(
                LifecycleBinding(
                    provider=provider,
                    external_session_id=ext_sid,
                    pane_id=pane_id,
                    project=str(data.get("project") or "").strip(),
                    terminal_instance_id=str(data.get("terminal_instance_id") or "").strip(),
                    event_type=str(data.get("event_type") or "").strip(),
                    agent_state=str(data.get("agent_state") or "unknown").strip(),
                    recorded_at=str(data.get("recorded_at") or "").strip(),
                    active=bool(data.get("active", True)),
                    binding_source="lifecycle_hook",
                )
            )
        return bindings

    def send_to_pane(self, pane_id: str, text: str, *, now: bool = False) -> dict[str, Any]:
        """Queue a prompt into an `lpm` pane using an argument array (never shell=True)."""
        if not pane_id or not str(pane_id).strip():
            raise LpmSendError("lpm declined the prompt: missing pane_id.")

        cmd = [str(self.lpm_exe), "send", "--json"]
        if now:
            cmd.append("--now")
        cmd.extend(["--", str(pane_id), text])

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=self.send_timeout_sec,
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            raise LpmDeliveryUnknownError("Delivery unknown. Check lpm Link before retrying.") from None
        except OSError as exc:
            raise LpmSendError(f"lpm declined the prompt: {exc}") from exc

        parsed: dict[str, Any] = {}
        raw_out = (result.stdout or "").strip()
        if raw_out:
            try:
                candidate = json.loads(raw_out)
                if isinstance(candidate, dict):
                    parsed = candidate
            except json.JSONDecodeError:
                parsed = {}

        if result.returncode != 0:
            reason = str(parsed.get("result") or parsed.get("error") or "").strip()
            if reason:
                raise LpmSendError(f"lpm declined the prompt ({reason}). Check the tab in Link.")
            raise LpmSendError("lpm declined the prompt. Check the tab in Link.")

        if parsed.get("ok") is False:
            reason = str(parsed.get("result") or parsed.get("error") or "declined").strip()
            raise LpmSendError(f"lpm declined the prompt ({reason}). Check the tab in Link.")

        return parsed
