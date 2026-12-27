"""Deterministic Markdown-to-speech formatter and segmenter for full-answer playback."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional

PlaybackMode = Literal["full", "brief", "announcement", "silent"]
VALID_PLAYBACK_MODES: tuple[str, ...] = ("full", "brief", "announcement", "silent")

_FENCE_OPEN_RE = re.compile(r"^\s*(```+|~~~+)\s*([a-zA-Z0-9_+-]*)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_BARE_URL_RE = re.compile(r"https?://([a-zA-Z0-9.-]+)(?:/[^\s)>]*)?")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
_BLOCKQUOTE_RE = re.compile(r"^\s{0,3}>\s?")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED_RE = re.compile(r"^\s*(\d+)\.\s+(.*)$")
_EMPHASIS_UNDERSCORE_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)|(?<!\w)_([^_\n]+)_(?!\w)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_PROVIDER_LABELS: dict[str, str] = {
    "codex": "Codex",
    "claude": "Claude",
    "antigravity-cli": "Antigravity CLI",
    "antigravity-desktop": "Antigravity",
    "antigravity": "Antigravity",
}


@dataclass(frozen=True)
class SpeechSegment:
    """A single bounded speech segment ready for TTS synthesis."""

    segment_index: int
    segment_text: str
    is_code: bool = False


@dataclass(frozen=True)
class FormattedSpeech:
    """Complete deterministic formatting result for an assistant message."""

    mode: PlaybackMode
    read_code: bool
    announcement_text: str
    full_speech_text: str
    segments: list[SpeechSegment]
    code_blocks: list[tuple[str, str]]


def normalize_playback_mode(mode: Optional[str]) -> PlaybackMode:
    """Normalize a playback mode string, defaulting to ``'full'``."""
    raw = (mode or "full").strip().lower()
    if raw in VALID_PLAYBACK_MODES:
        return raw  # type: ignore[return-value]
    return "full"


def format_announcement(provider: str = "", project: str = "") -> str:
    """Build a short spoken announcement naming provider and project."""
    label = _PROVIDER_LABELS.get((provider or "").strip().lower(), (provider or "").strip().title() or "Agent")
    proj = (project or "").strip()
    if proj:
        return f"{label} in {proj} answered."
    return f"{label} answered."


def extract_fenced_code_blocks(markdown_text: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract fenced code blocks and replace them with spoken omission indicators."""
    lines = markdown_text.splitlines()
    out_lines: list[str] = []
    code_blocks: list[tuple[str, str]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    fence_buf: list[str] = []

    for line in lines:
        if not in_fence:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                in_fence = True
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                fence_lang = (m.group(2) or "").strip()
                fence_buf = []
                continue
            out_lines.append(line)
        else:
            stripped = line.strip()
            if (
                stripped
                and all(ch == fence_char for ch in stripped)
                and len(stripped) >= fence_len
            ):
                code_blocks.append((fence_lang, "\n".join(fence_buf).strip()))
                if fence_lang:
                    out_lines.append(f"Code block omitted in {fence_lang}. Say read code to hear it.")
                else:
                    out_lines.append("Code block omitted. Say read code to hear it.")
                in_fence = False
                fence_buf = []
                fence_lang = ""
            else:
                fence_buf.append(line)

    if in_fence:
        code_blocks.append((fence_lang, "\n".join(fence_buf).strip()))
        if fence_lang:
            out_lines.append(f"Code block omitted in {fence_lang}. Say read code to hear it.")
        else:
            out_lines.append("Code block omitted. Say read code to hear it.")

    return "\n".join(out_lines), code_blocks


def _ensure_terminal_punctuation(text: str) -> str:
    s = text.strip()
    if not s:
        return ""
    if s[-1] in ".!?:;":
        return s
    return s + "."


def _clean_inline_markdown(text: str) -> str:
    s = _IMAGE_RE.sub(lambda m: m.group(1).strip() or "image", text)
    s = _LINK_RE.sub(r"\1", s)
    s = _BARE_URL_RE.sub(r"\1", s)
    s = s.replace("`", "")
    s = s.replace("**", "").replace("*", "").replace("~~", "")
    s = _EMPHASIS_UNDERSCORE_RE.sub(lambda m: m.group(1) or m.group(2) or "", s)
    s = re.sub(r"[ \t]+", " ", s).strip()
    return s


def markdown_to_speech_paragraphs(markdown_text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Convert Markdown into clean spoken paragraphs without truncating prose."""
    prose_md, code_blocks = extract_fenced_code_blocks(markdown_text or "")
    paragraphs: list[str] = []
    current_para: list[str] = []

    def _flush_para() -> None:
        if current_para:
            joined = " ".join(current_para).strip()
            if joined:
                paragraphs.append(joined)
            current_para.clear()

    for raw_line in prose_md.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            _flush_para()
            continue

        # Skip horizontal rules and Markdown table separator rows
        if re.match(r"^[-*_]{3,}$", stripped) or _TABLE_SEP_RE.match(stripped):
            continue

        # Table rows: | col1 | col2 | -> "col1, col2."
        if "|" in stripped and stripped.startswith("|"):
            cells = [
                _clean_inline_markdown(c)
                for c in stripped.strip("|").split("|")
                if c.strip()
            ]
            if cells:
                _flush_para()
                paragraphs.append(_ensure_terminal_punctuation(", ".join(cells)))
            continue

        line = _BLOCKQUOTE_RE.sub("", stripped)
        h_match = _HEADING_RE.match(line)
        if h_match:
            _flush_para()
            cleaned = _clean_inline_markdown(h_match.group(1))
            if cleaned:
                paragraphs.append(_ensure_terminal_punctuation(cleaned))
            continue

        b_match = _BULLET_RE.match(line)
        if b_match:
            _flush_para()
            cleaned = _clean_inline_markdown(b_match.group(1))
            if cleaned:
                paragraphs.append(_ensure_terminal_punctuation(cleaned))
            continue

        n_match = _NUMBERED_RE.match(line)
        if n_match:
            _flush_para()
            num = n_match.group(1)
            cleaned = _clean_inline_markdown(n_match.group(2))
            if cleaned:
                paragraphs.append(_ensure_terminal_punctuation(f"{num}. {cleaned}"))
            continue

        cleaned = _clean_inline_markdown(line)
        if cleaned:
            current_para.append(cleaned)

    _flush_para()
    return paragraphs, code_blocks


def _split_oversized_sentence(sentence: str, max_chars: int) -> list[str]:
    """Split an unusually long single sentence at clause or word boundaries without cutting words."""
    s = " ".join(sentence.split()).strip()
    if not s:
        return []
    if len(s) <= max_chars:
        return [s]

    chunks: list[str] = []
    remaining = s
    while len(remaining) > max_chars:
        window = remaining[: max_chars + 1]
        cut = -1
        for sep in ("; ", ", ", ": ", " — ", " - "):
            idx = window.rfind(sep)
            if idx >= max_chars // 3:
                cut = idx + len(sep)
                break
        if cut == -1:
            idx = window.rfind(" ")
            if idx > 0:
                cut = idx + 1
            else:
                # Single unbroken token longer than max_chars: emit whole token rather than cutting mid-word
                next_space = remaining.find(" ")
                if next_space == -1:
                    chunks.append(remaining)
                    return chunks
                cut = next_space + 1
        part = remaining[:cut].strip()
        if part:
            chunks.append(part)
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def segment_paragraphs(
    paragraphs: list[str],
    *,
    target_chars: int = 360,
    max_chars: int = 450,
    is_code: bool = False,
) -> list[SpeechSegment]:
    """Split paragraphs into bounded speech segments at paragraph and sentence boundaries."""
    segments: list[SpeechSegment] = []
    buf: list[str] = []
    buf_len = 0

    def _flush() -> None:
        nonlocal buf_len
        if buf:
            text = " ".join(buf).strip()
            if text:
                segments.append(
                    SpeechSegment(
                        segment_index=len(segments),
                        segment_text=text,
                        is_code=is_code,
                    )
                )
            buf.clear()
            buf_len = 0

    for para in paragraphs:
        sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para.strip()) if s.strip()]
        for sent in sentences:
            for unit in _split_oversized_sentence(sent, max_chars=max_chars):
                unit_len = len(unit)
                projected = buf_len + (1 if buf else 0) + unit_len
                if buf and projected > max_chars:
                    _flush()
                buf.append(unit)
                buf_len += (1 if len(buf) > 1 else 0) + unit_len
                if buf_len >= target_chars:
                    _flush()
        # Prefer paragraph boundaries when buffer already has meaningful length
        if buf_len >= target_chars // 2:
            _flush()

    _flush()
    return segments


def format_message_for_speech(
    markdown_text: str,
    *,
    provider: str = "",
    project: str = "",
    mode: str = "full",
    read_code: bool = False,
    include_announcement: bool = True,
    target_chars: int = 360,
    max_chars: int = 450,
) -> FormattedSpeech:
    """Format a complete Markdown message into deterministic speech segments for ``mode``."""
    norm_mode = normalize_playback_mode(mode)
    announcement = format_announcement(provider=provider, project=project) if (provider or project) else ""
    paragraphs, code_blocks = markdown_to_speech_paragraphs(markdown_text)

    if read_code:
        if not code_blocks:
            segs = [
                SpeechSegment(
                    segment_index=0,
                    segment_text="There are no code blocks in this answer.",
                    is_code=True,
                )
            ]
            return FormattedSpeech(
                mode=norm_mode,
                read_code=True,
                announcement_text=announcement,
                full_speech_text=segs[0].segment_text,
                segments=segs,
                code_blocks=code_blocks,
            )
        code_paragraphs: list[str] = []
        for idx, (lang, code) in enumerate(code_blocks, start=1):
            header = f"Code block {idx} in {lang}." if lang else f"Code block {idx}."
            code_paragraphs.append(header)
            if code:
                for line in code.splitlines():
                    cleaned_line = " ".join(line.split()).strip()
                    if cleaned_line:
                        code_paragraphs.append(cleaned_line)
        segs = segment_paragraphs(
            code_paragraphs,
            target_chars=target_chars,
            max_chars=max_chars,
            is_code=True,
        )
        return FormattedSpeech(
            mode=norm_mode,
            read_code=True,
            announcement_text=announcement,
            full_speech_text=" ".join(s.segment_text for s in segs),
            segments=segs,
            code_blocks=code_blocks,
        )

    if norm_mode == "silent":
        return FormattedSpeech(
            mode="silent",
            read_code=False,
            announcement_text=announcement,
            full_speech_text="",
            segments=[],
            code_blocks=code_blocks,
        )

    if norm_mode == "announcement":
        text = announcement or "New answer received."
        return FormattedSpeech(
            mode="announcement",
            read_code=False,
            announcement_text=announcement,
            full_speech_text=text,
            segments=[SpeechSegment(segment_index=0, segment_text=text, is_code=False)],
            code_blocks=code_blocks,
        )

    if norm_mode == "brief":
        brief_parts: list[str] = []
        if include_announcement and announcement:
            brief_parts.append(announcement)
        body = " ".join(paragraphs).strip()
        if body:
            sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(body) if s.strip()]
            chosen: list[str] = []
            total = 0
            for sent in sentences:
                if chosen and total + len(sent) > 360:
                    break
                chosen.append(sent)
                total += len(sent) + 1
                if len(chosen) >= 2:
                    break
            brief_body = " ".join(chosen) if chosen else body[:360].strip()
            brief_parts.append(brief_body)
        brief_text = " ".join(brief_parts).strip()
        segs = segment_paragraphs([brief_text], target_chars=target_chars, max_chars=max_chars) if brief_text else []
        return FormattedSpeech(
            mode="brief",
            read_code=False,
            announcement_text=announcement,
            full_speech_text=brief_text,
            segments=segs,
            code_blocks=code_blocks,
        )

    # Default: "full" mode — zero prose truncation
    full_paragraphs: list[str] = []
    if include_announcement and announcement:
        full_paragraphs.append(announcement)
    full_paragraphs.extend(paragraphs)
    segs = segment_paragraphs(full_paragraphs, target_chars=target_chars, max_chars=max_chars)
    full_text = " ".join(s.segment_text for s in segs)
    return FormattedSpeech(
        mode="full",
        read_code=False,
        announcement_text=announcement,
        full_speech_text=full_text,
        segments=segs,
        code_blocks=code_blocks,
    )
