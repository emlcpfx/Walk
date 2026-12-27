"""Offline unit tests for walk_bridge.adapters.base.clean_for_speech."""

from __future__ import annotations

import pytest

from walk_bridge.adapters.base import clean_for_speech


def test_strips_fenced_code_links_and_markdown_formatting() -> None:
    raw = (
        "# Heading\n"
        "- Check **bold** and *italic* with `inline_code`\n"
        "See [the docs](https://example.com/docs) for details.\n"
        "```python\nprint('hello')\n```\n"
        "> Quoted line\n"
    )
    cleaned = clean_for_speech(raw)
    assert "```" not in cleaned
    assert "(code snippet omitted for voice)" in cleaned
    assert "the docs" in cleaned
    assert "https://example.com/docs" not in cleaned
    assert "`" not in cleaned
    assert "*" not in cleaned
    assert "#" not in cleaned
    assert "Heading" in cleaned
    assert "Quoted line" in cleaned


def test_truncates_at_sentence_boundary_when_long() -> None:
    first = "A" * 140 + "."
    second = " " + ("B" * 200) + "."
    cleaned = clean_for_speech(first + second, max_chars=200)
    assert cleaned == first


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Baseline bug in clean_for_speech (adapters/base.py:26-27): when s[:max_chars] "
        "contains no '.', rsplit('.', 1)[0] returns the entire slice so len(cut) > 120 "
        "appends '.' instead of '...'."
    ),
)
def test_truncates_with_ellipsis_when_no_period_in_window() -> None:
    raw = "word " * 80
    cleaned = clean_for_speech(raw, max_chars=150)
    assert cleaned.endswith("...")
    assert len(cleaned) <= 153


def test_truncates_with_ellipsis_when_only_early_period_exists() -> None:
    raw = "Short. " + ("word " * 80)
    cleaned = clean_for_speech(raw, max_chars=150)
    assert cleaned.endswith("...")
    assert len(cleaned) <= 153
