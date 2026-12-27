"""Offline syntax compilation and import smoke tests for walk_bridge modules."""

from __future__ import annotations

import importlib
import py_compile
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "walk_bridge"

ALL_PY_FILES = sorted(PACKAGE_ROOT.rglob("*.py"))

# kokoro_worker.py runs inside the separate kokoro_venv (imports `kokoro`), so it is syntax-checked only.
IMPORTABLE_MODULES = [
    "walk_bridge",
    "walk_bridge.config",
    "walk_bridge.controllers",
    "walk_bridge.controllers.base",
    "walk_bridge.controllers.codex_app_server",
    "walk_bridge.controllers.codex_cli",
    "walk_bridge.database",
    "walk_bridge.delivery",
    "walk_bridge.legacy_import",
    "walk_bridge.live",
    "walk_bridge.lpm_client",
    "walk_bridge.main",
    "walk_bridge.models",
    "walk_bridge.playback",
    "walk_bridge.router",
    "walk_bridge.server",
    "walk_bridge.session_controller",
    "walk_bridge.session_registry",
    "walk_bridge.session_store",
    "walk_bridge.speech_formatter",
    "walk_bridge.stt",
    "walk_bridge.transcripts",
    "walk_bridge.transcripts.antigravity",
    "walk_bridge.transcripts.base",
    "walk_bridge.transcripts.claude",
    "walk_bridge.transcripts.codex",
    "walk_bridge.transcripts.incremental",
    "walk_bridge.tts",
    "walk_bridge.voice_commands",
    "walk_bridge.watcher",
    "walk_bridge.adapters",
    "walk_bridge.adapters.base",
    "walk_bridge.adapters.claude_adapter",
    "walk_bridge.adapters.codex_adapter",
    "walk_bridge.adapters.antigravity_adapter",
]


@pytest.mark.parametrize("py_file", ALL_PY_FILES, ids=lambda p: str(p.relative_to(PACKAGE_ROOT.parent)))
def test_py_compile_all_modules(py_file: Path) -> None:
    py_compile.compile(str(py_file), doraise=True)


@pytest.mark.parametrize("module_name", IMPORTABLE_MODULES)
def test_import_module(module_name: str) -> None:
    mod = importlib.import_module(module_name)
    assert mod is not None
