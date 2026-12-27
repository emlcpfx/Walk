"""Offline unit tests for walk_bridge.voice_commands."""

from __future__ import annotations

import pytest

from walk_bridge.voice_commands import ParsedCommand, parse_voice_command


@pytest.mark.parametrize(
    "utterance",
    [
        "where am I?",
        "Status.",
        "what session",
        "which session!",
        "current session",
        "who am i talking to?",
    ],
)
def test_status_commands(utterance: str) -> None:
    assert parse_voice_command(utterance) == ParsedCommand(action="status")


def test_list_sessions_all_and_filtered() -> None:
    assert parse_voice_command("list sessions") == ParsedCommand(action="list_sessions", backend=None)
    assert parse_voice_command("show the sessions for Claude Code.") == ParsedCommand(
        action="list_sessions", backend="claude"
    )
    assert parse_voice_command("what are my sessions in ChatGPT?") == ParsedCommand(
        action="list_sessions", backend="codex"
    )
    assert parse_voice_command("list sessions for agy") == ParsedCommand(
        action="list_sessions", backend="antigravity"
    )


@pytest.mark.parametrize(
    ("utterance", "expected_idx"),
    [
        ("switch to session 3", 3),
        ("resume session number 2.", 2),
        ("open session one", 1),
        ("use session fourth", 4),
        ("load session ten!", 10),
    ],
)
def test_switch_session_index(utterance: str, expected_idx: int) -> None:
    assert parse_voice_command(utterance) == ParsedCommand(
        action="switch_session_index", index=expected_idx
    )


def test_new_session_variants() -> None:
    assert parse_voice_command("new session") == ParsedCommand(
        action="new_session", backend=None, query=""
    )
    assert parse_voice_command("start a new Claude session in walk bridge") == ParsedCommand(
        action="new_session", backend="claude", query="walk bridge"
    )
    assert parse_voice_command("create a new anti-gravity session for demo") == ParsedCommand(
        action="new_session", backend="antigravity", query="demo"
    )


def test_switch_backend_and_project() -> None:
    assert parse_voice_command("switch to codex") == ParsedCommand(
        action="switch_backend", backend="codex", query=""
    )
    assert parse_voice_command("talk to Claude Code in project alpha-app") == ParsedCommand(
        action="switch_backend", backend="claude", query="alpha-app"
    )
    assert parse_voice_command("switch to project demo-project") == ParsedCommand(
        action="switch_project", query="demo-project"
    )


@pytest.mark.parametrize(
    "utterance",
    [
        "",
        "   ",
        "explain how the router handles errors",
        "can you fix the failing unit test?",
        "please summarize the latest diff",
    ],
)
def test_non_commands_return_none(utterance: str) -> None:
    assert parse_voice_command(utterance) is None
