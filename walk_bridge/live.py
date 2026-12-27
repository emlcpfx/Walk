"""Live `lpm` terminal resolution and prompt-queueing shim for Walk."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Optional

from .database import WalkDatabase
from .lpm_client import (
    DEFAULT_AGY_BINDINGS_DIR,
    DEFAULT_CHECKPOINTS_PATH,
    DEFAULT_LAYOUT_PATH,
    DEFAULT_LEGACY_AGY_TABS_DIR,
    DEFAULT_LIFECYCLE_BINDINGS_DIR,
    DEFAULT_LPM_EXE,
    LpmClient,
    LpmDeliveryUnknownError,
    LpmSendError,
    flatten_layout_tabs,
)
from .models import SessionRecord
from .session_registry import SessionBinding, SessionRegistry

HOME = Path.home()
LPM = DEFAULT_LPM_EXE
LAYOUT = DEFAULT_LAYOUT_PATH
CHECKPOINTS = DEFAULT_CHECKPOINTS_PATH
BINDINGS = DEFAULT_LEGACY_AGY_TABS_DIR
AGY_BINDINGS = DEFAULT_AGY_BINDINGS_DIR
LIFECYCLE_BINDINGS = DEFAULT_LIFECYCLE_BINDINGS_DIR

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_REGISTRY: Optional[SessionRegistry] = None
_DEFAULT_REGISTRY_USES_MODULE_PATHS: bool = True


def tabs(node: Any):
    """Flatten nested `lpm` layout tab lists (kept for backward compatibility)."""
    return flatten_layout_tabs(node)


def build_client() -> LpmClient:
    """Create an `LpmClient` honoring module-level path attributes."""
    return LpmClient(
        lpm_exe=LPM,
        terminals_path=LAYOUT,
        checkpoints_path=CHECKPOINTS,
        agy_bindings_dir=AGY_BINDINGS,
        lifecycle_bindings_dir=LIFECYCLE_BINDINGS,
        legacy_agy_tabs_dir=BINDINGS,
    )


def configure_registry(
    db: Optional[WalkDatabase] = None,
    lpm_client: Optional[LpmClient] = None,
) -> SessionRegistry:
    """Configure and return the shared module-level `SessionRegistry`."""
    global _DEFAULT_REGISTRY, _DEFAULT_REGISTRY_USES_MODULE_PATHS
    _DEFAULT_REGISTRY_USES_MODULE_PATHS = lpm_client is None
    _DEFAULT_REGISTRY = SessionRegistry(db=db, lpm_client=lpm_client or build_client())
    return _DEFAULT_REGISTRY


def _sync_client_paths(registry: SessionRegistry) -> None:
    """Keep `registry.lpm` aligned with module-level path globals (including monkeypatches)."""
    client = registry.lpm
    if (
        client.lpm_exe != LPM
        or client.terminals_path != LAYOUT
        or client.checkpoints_path != CHECKPOINTS
        or client.agy_bindings_dir != AGY_BINDINGS
        or client.lifecycle_bindings_dir != LIFECYCLE_BINDINGS
        or client.legacy_agy_tabs_dir != BINDINGS
    ):
        registry.lpm = build_client()


def get_registry() -> Optional[SessionRegistry]:
    """Return the configured module-level `SessionRegistry`, if any."""
    return _DEFAULT_REGISTRY


def _is_protected_session(session: SessionRecord | dict[str, Any], registry: Optional[SessionRegistry]) -> bool:
    """Return True if a session must NEVER silently fall back to headless execution."""
    if isinstance(session, SessionRecord):
        sid = session.id
        source = session.source
        lpm_bound = bool(session.meta.get("lpm_bound"))
    else:
        sid = str(session.get("id") or "")
        source = str(session.get("source") or "bridge")
        meta = session.get("meta") if isinstance(session.get("meta"), dict) else {}
        lpm_bound = bool(meta.get("lpm_bound"))

    if source == "discovered" or lpm_bound:
        return True
    if registry is not None and registry.db is not None and sid:
        existing = registry.db.get_live_binding(sid)
        if existing is not None and (existing.get("pane_id") or existing.get("binding_source")):
            return True
    return False


def resolve_binding(
    session: SessionRecord | dict[str, Any],
    *,
    registry: Optional[SessionRegistry] = None,
    refresh: bool = True,
) -> SessionBinding:
    """Resolve `session` to a full `SessionBinding` with confidence & diagnostic."""
    active_registry = registry or _DEFAULT_REGISTRY or SessionRegistry(db=None, lpm_client=build_client())
    if (registry is None and active_registry is not _DEFAULT_REGISTRY) or (
        active_registry is _DEFAULT_REGISTRY and _DEFAULT_REGISTRY_USES_MODULE_PATHS
    ):
        _sync_client_paths(active_registry)
    if refresh:
        active_registry.refresh()
    return active_registry.resolve(session, auto_refresh=False)


def resolve(session: SessionRecord | dict[str, Any]) -> Optional[str]:
    """Resolve `session` to a verified live `lpm` pane ID, or `None` for unbound headless sessions.

    Raises `RuntimeError` when a discovered or previously `lpm`-bound session cannot be
    verified as live, or when a match is ambiguous / stale / reused / hint-only.
    """
    active_registry = _DEFAULT_REGISTRY
    binding = resolve_binding(session, registry=active_registry, refresh=True)
    protected = _is_protected_session(session, active_registry)

    if binding.identity_confidence == "ambiguous":
        raise RuntimeError(binding.diagnostic or "Ambiguous lpm tab. Check lpm Link.")

    if binding.identity_confidence == "stale":
        raise RuntimeError(binding.diagnostic or "Stale or reused lpm tab. Check lpm Link.")

    if (
        binding.identity_confidence == "verified"
        and binding.state in {"live", "working", "waiting"}
        and binding.pane_id
    ):
        return binding.pane_id

    if protected:
        raise RuntimeError(
            binding.diagnostic or "No verified live lpm tab. Open this session in lpm or use Link."
        )

    return None


def send(pane: str, text: str) -> None:
    """Queue `text` into live `lpm` pane `pane` via `lpm-cli.exe send --json`."""
    try:
        result = subprocess.run(
            [str(LPM), "send", "--json", "--", pane, text],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=10,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise LpmDeliveryUnknownError("Delivery unknown. Check lpm Link before retrying.") from None
    except OSError as exc:
        raise LpmSendError(f"lpm declined the prompt: {exc}") from exc

    if result.returncode:
        raise LpmSendError("lpm declined the prompt. Check the tab in Link.")
