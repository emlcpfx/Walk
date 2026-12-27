"""Comprehensive offline tests for Task 1.5: SpeechFormatter, PlaybackService, and hardened KokoroTTS."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.database import WalkDatabase
from walk_bridge.playback import PlaybackService, StaleContentVersionError
from walk_bridge.speech_formatter import format_message_for_speech
from walk_bridge.tts import LocalKokoroTTS

from conftest import FakeTTS


def _seed_session_and_message(
    db: WalkDatabase,
    *,
    provider: str = "codex",
    project: str = "demo-project",
    ext_id: str = "ext-1",
    markdown_text: str = "Hello world.",
    source_message_id: str = "src-1",
    listened_at: str | None = None,
    read_at: str | None = None,
    is_authoritative: bool = True,
) -> tuple[dict, dict]:
    sess = db.get_session_by_external(provider, ext_id)
    if sess is None:
        sess = db.create_session(
            provider=provider,
            external_session_id=ext_id,
            project=project,
            cwd=f"/workspaces/{project}",
            title=project,
        )
    msg = db.append_message(
        session_id=sess["id"],
        role="assistant",
        markdown_text=markdown_text,
        source_message_id=source_message_id,
        read_at=read_at,
        listened_at=listened_at,
        is_authoritative=is_authoritative,
        playback_eligible=(listened_at is None),
    )
    assert msg is not None
    return sess, msg


# ---------------------------------------------------------------------------
# Speech Formatter Tests
# ---------------------------------------------------------------------------


def test_formatter_10000_char_and_4000_char_zero_lost_prose() -> None:
    sentences = [f"Sentence number {i} explains module detail {i} clearly." for i in range(1, 220)]
    long_md = "# Architecture Overview\n\n" + " ".join(sentences)
    assert len(long_md) > 10_000

    res = format_message_for_speech(long_md, provider="codex", project="walk", mode="full")
    assert len(res.segments) >= 20
    joined = " ".join(s.segment_text for s in res.segments)
    for i in (1, 50, 120, 219):
        assert f"Sentence number {i} explains module detail {i} clearly." in joined

    # >4,000-char answer also preserved completely
    medium_md = " ".join(sentences[:85])
    assert len(medium_md) > 4_000
    res_med = format_message_for_speech(medium_md, mode="full", include_announcement=False)
    joined_med = " ".join(s.segment_text for s in res_med.segments)
    assert "Sentence number 1 " in joined_med
    assert "Sentence number 85 " in joined_med


def test_formatter_modes_and_code_block_announcement_plus_read_code() -> None:
    md = (
        "## Summary\n\n"
        "First sentence explains the fix. Second sentence confirms tests pass.\n\n"
        "```python\n"
        "def hello():\n"
        "    return 'world'\n"
        "```\n\n"
        "Third sentence wraps up."
    )

    full_res = format_message_for_speech(md, provider="claude", project="walk", mode="full")
    assert "Claude in walk answered." in full_res.full_speech_text
    assert "Code block omitted in python. Say read code to hear it." in full_res.full_speech_text
    assert "def hello()" not in full_res.full_speech_text
    assert "Third sentence wraps up." in full_res.full_speech_text

    brief_res = format_message_for_speech(md, provider="claude", project="walk", mode="brief")
    assert "Claude in walk answered." in brief_res.full_speech_text
    assert "First sentence explains the fix." in brief_res.full_speech_text
    assert "Third sentence wraps up." not in brief_res.full_speech_text

    ann_res = format_message_for_speech(md, provider="claude", project="walk", mode="announcement")
    assert ann_res.full_speech_text == "Claude in walk answered."
    assert len(ann_res.segments) == 1

    silent_res = format_message_for_speech(md, provider="claude", project="walk", mode="silent")
    assert silent_res.segments == []
    assert silent_res.full_speech_text == ""

    code_res = format_message_for_speech(md, provider="claude", project="walk", read_code=True)
    assert code_res.read_code is True
    assert all(s.is_code for s in code_res.segments)
    assert "Code block 1 in python." in code_res.full_speech_text
    assert "def hello():" in code_res.full_speech_text


def test_formatter_unicode_links_lists_tables_paths_and_oversized_sentence() -> None:
    md = (
        "Check [Walk Docs](https://example.com/very/long/url?token=secret&x=1) and `walk_bridge/playback.py`.\n\n"
        "- Café résumé naïve — Unicode works\n"
        "- Second item uses `snake_case_identifier`\n\n"
        "| Provider | Status |\n"
        "| --- | --- |\n"
        "| Codex | Ready |\n"
    )
    res = format_message_for_speech(md, mode="full", include_announcement=False)
    text = res.full_speech_text
    assert "Walk Docs" in text
    assert "https://example.com" not in text
    assert "walk_bridge/playback.py" in text
    assert "snake_case_identifier" in text
    assert "Café résumé naïve — Unicode works." in text
    assert "Codex, Ready." in text

    # Oversized single sentence without periods: must split cleanly without cutting words
    words = [f"word{i}" for i in range(120)]
    huge_sentence = " ".join(words)
    res_huge = format_message_for_speech(huge_sentence, mode="full", include_announcement=False, max_chars=200)
    assert len(res_huge.segments) >= 3
    assert all(len(s.segment_text) <= 200 for s in res_huge.segments)
    assert " ".join(s.segment_text for s in res_huge.segments) == huge_sentence


# ---------------------------------------------------------------------------
# PlaybackService Queue, State Machine, Ack Contract & Persistence Tests
# ---------------------------------------------------------------------------


def test_playback_queue_lifecycle_independence_and_restart(isolated_config: BridgeConfig) -> None:
    db = WalkDatabase(isolated_config.db_path)
    tts = FakeTTS(isolated_config.audio_cache_dir)
    svc = PlaybackService(db, tts)

    # Set an unrelated selected_session_id to prove playback state is independent
    pinned = db.create_session(provider="codex", external_session_id="pinned", project="pinned")
    db.set_preference("selected_session_id", pinned["id"])

    _, m_codex = _seed_session_and_message(
        db, provider="codex", ext_id="c1", markdown_text="Codex answer one. Second sentence.", source_message_id="c1-t1"
    )
    _, m_claude = _seed_session_and_message(
        db, provider="claude", ext_id="cl1", markdown_text="Claude answer two.", source_message_id="cl1-t1"
    )
    _, m_agy = _seed_session_and_message(
        db, provider="antigravity-cli", ext_id="ag1", markdown_text="Antigravity answer three.", source_message_id="ag1-t1"
    )

    # Unique auto queueing (idempotent)
    q1 = svc.enqueue_auto(m_codex["id"])
    q1_dup = svc.enqueue_auto(m_codex["id"])
    assert q1 is not None and q1_dup is not None
    assert q1["id"] == q1_dup["id"]
    svc.enqueue_auto(m_claude["id"])
    svc.enqueue_auto(m_agy["id"])
    assert [i["message_id"] for i in svc.list_queue()] == [m_codex["id"], m_claude["id"], m_agy["id"]]

    # Simulate full Walk restart -> queue order preserved in SQLite
    db2 = WalkDatabase(isolated_config.db_path)
    svc2 = PlaybackService(db2, tts)
    assert [i["message_id"] for i in svc2.list_queue()] == [m_codex["id"], m_claude["id"], m_agy["id"]]
    assert db2.get_preference("selected_session_id") == pinned["id"]

    # Generating audio & starting/progress/pausing/segment_completed NEVER sets listened_at
    seg0 = svc2.prepare_segment(m_codex["id"], 0)
    assert seg0 is not None and seg0["status"] == "ready"
    svc2.ack_started(m_codex["id"], segment_index=0)
    svc2.ack_progress(m_codex["id"], segment_index=0, offset_sec=4.2)
    svc2.ack_segment_completed(m_codex["id"], segment_index=0)
    assert db2.get_message(m_codex["id"])["listened_at"] is None

    # Pause & resume at saved segment + offset
    paused = svc2.pause(segment_index=1, offset_sec=2.5)
    assert paused is not None and paused["state"] == "paused"
    assert paused["segment_index"] == 1 and paused["offset_sec"] == 2.5
    resumed = svc2.resume()
    assert resumed is not None and resumed["state"] == "playing"
    assert resumed["segment_index"] == 1 and resumed["offset_sec"] == 2.5

    # Interrupt for reply & resume after interrupt
    interrupted = svc2.interrupt_for_reply()
    assert interrupted is not None and interrupted["state"] == "paused"
    assert interrupted["interrupted_from_state"] == "playing"
    resumed_int = svc2.resume_after_interrupt()
    assert resumed_int is not None and resumed_int["state"] == "playing"
    assert resumed_int["interrupted_from_state"] == ""

    # Only ack_answer_completed sets listened_at; repeated acks are idempotent
    done1 = svc2.ack_answer_completed(m_codex["id"])
    assert done1 is not None and done1["state"] == "completed"
    first_listened = db2.get_message(m_codex["id"])["listened_at"]
    assert first_listened is not None
    done2 = svc2.ack_answer_completed(m_codex["id"])
    assert done2 is not None and done2["state"] == "completed"
    assert db2.get_message(m_codex["id"])["listened_at"] == first_listened

    # Skip advances without setting listened_at
    nxt = svc2.skip(m_claude["id"])
    assert nxt is not None and nxt["message_id"] == m_agy["id"]
    assert db2.get_message(m_claude["id"])["listened_at"] is None

    # Repeat & manual replay of completed/skipped messages
    replayed = svc2.play_message(m_codex["id"], manual=True)
    assert replayed["state"] == "queued"
    assert replayed["play_count"] == 1
    repeated = svc2.repeat(m_codex["id"])
    assert repeated is not None and repeated["play_count"] == 2
    assert db2.get_preference("selected_session_id") == pinned["id"]


def test_historical_import_not_auto_queued_but_manually_playable_and_repeatable_identical_turns(
    isolated_config: BridgeConfig,
) -> None:
    db = WalkDatabase(isolated_config.db_path)
    tts = FakeTTS(isolated_config.audio_cache_dir)
    svc = PlaybackService(db, tts)

    _, hist = _seed_session_and_message(
        db,
        ext_id="s-hist",
        markdown_text="Historical answer.",
        source_message_id="turn-0",
        listened_at="2026-12-26T00:00:00Z",
        read_at="2026-12-26T00:00:00Z",
    )
    assert svc.enqueue_auto(hist["id"]) is None
    assert svc.list_queue() == []

    # Manual replay works on historical messages
    item = svc.play_message(hist["id"], manual=True)
    assert item["state"] == "queued"

    # Repeatable identical answers on separate turns are both queued
    _, t1 = _seed_session_and_message(db, ext_id="s-hist", markdown_text="Done.", source_message_id="turn-1")
    _, t2 = _seed_session_and_message(db, ext_id="s-hist", markdown_text="Done.", source_message_id="turn-2")
    assert svc.enqueue_auto(t1["id"]) is not None
    assert svc.enqueue_auto(t2["id"]) is not None
    assert len(svc.list_queue()) == 3


def test_segmented_synthesis_missing_file_regeneration_and_stale_version_invalidation(
    isolated_config: BridgeConfig,
) -> None:
    db = WalkDatabase(isolated_config.db_path)
    tts = FakeTTS(isolated_config.audio_cache_dir)
    svc = PlaybackService(db, tts)

    long_text = " ".join(f"Segment sentence {i} has enough words to span chunks." for i in range(1, 25))
    sess, msg = _seed_session_and_message(db, ext_id="s-seg", markdown_text=long_text, source_message_id="codex:turn:t3", is_authoritative=False)
    svc.enqueue_auto(msg["id"])

    # Segment 0 synthesizes immediately without synthesizing the whole answer
    seg0 = svc.prepare_segment(msg["id"], 0)
    assert seg0 is not None and seg0["status"] == "ready"
    assert len(tts.calls) == 1
    assert Path(seg0["audio_path"]).exists()

    # Prefetch bounded subsequent segments
    prefetched = svc.prefetch_next_segments(msg["id"], 0, count=2)
    assert len(prefetched) == 2
    assert len(tts.calls) == 3

    # Missing audio regeneration if file deleted on disk
    Path(seg0["audio_path"]).unlink()
    seg0_regen = svc.prepare_segment(msg["id"], 0)
    assert seg0_regen is not None and seg0_regen["status"] == "ready"
    assert Path(seg0_regen["audio_path"]).exists()
    assert len(tts.calls) == 4

    # Canonical reconciliation upgrades content_version -> invalidates stale v1 audio!
    upgraded = db.append_message(
        session_id=sess["id"],
        role="assistant",
        markdown_text="Updated canonical answer.",
        source_message_id="codex:turn:t3",
        is_authoritative=True,
        playback_eligible=True,
        auto_enqueue_playback=True,
    )
    assert upgraded is not None and upgraded["content_version"] == 2
    db.delete_stale_playback_segments(upgraded["id"], upgraded["content_version"])
    assert db.list_playback_segments(upgraded["id"], content_version=1) == []
    seg_v2 = svc.prepare_segment(upgraded["id"], 0)
    assert seg_v2 is not None and seg_v2["content_version"] == 2
    assert "Updated canonical answer." in seg_v2["segment_text"]


# ---------------------------------------------------------------------------
# Hardened KokoroTTS Tests (Timeout + Protected Cache Pruning)
# ---------------------------------------------------------------------------


def test_kokoro_tts_cache_pruning_protects_active_queued_audio(isolated_config: BridgeConfig) -> None:
    db = WalkDatabase(isolated_config.db_path)
    tts = LocalKokoroTTS(isolated_config)
    isolated_config.audio_cache_dir.mkdir(parents=True, exist_ok=True)

    # Create 4 mp3 files with staggered mtimes; oldest 2 are protected by playback_queue
    files: list[Path] = []
    base_t = time.time() - 100
    for i in range(4):
        p = isolated_config.audio_cache_dir / f"clip_{i}.mp3"
        p.write_bytes(b"MP3")
        os.utime(p, (base_t + i * 10, base_t + i * 10))
        files.append(p)

    _, msg = _seed_session_and_message(db, ext_id="s-prune", markdown_text="Keep me.", source_message_id="p1")
    db.enqueue_playback(msg["id"])
    db.upsert_playback_segment(
        message_id=msg["id"],
        content_version=1,
        mode="full",
        segment_index=0,
        segment_text="Keep me.",
        audio_path=str(files[0]),
        status="ready",
    )

    protected = db.list_protected_audio_paths()
    assert str(files[0]) in protected
    tts._prune_cache(keep=2, protected_paths=protected)

    # files[2] and files[3] kept (newest 2), files[0] kept (protected!), files[1] pruned!
    assert files[0].exists()
    assert not files[1].exists()
    assert files[2].exists()
    assert files[3].exists()


def test_kokoro_tts_worker_timeout_and_recovery(isolated_config: BridgeConfig, tmp_path: Path) -> None:
    # Fake worker script that hangs on first request ("HANG") and succeeds on fresh restart
    fake_worker = tmp_path / "fake_kokoro_worker.py"
    fake_worker.write_text(
        "\n".join([
            "import json, sys, time",
            "print(json.dumps({'ready': True}), flush=True)",
            "for line in sys.stdin:",
            "    req = json.loads(line)",
            "    if 'HANG' in req['text']:",
            "        time.sleep(5.0)",
            "    print(json.dumps({'ok': True}), flush=True)",
        ]),
        encoding="utf-8",
    )

    cfg = BridgeConfig(
        root_dir=isolated_config.root_dir,
        data_dir=isolated_config.data_dir,
        audio_cache_dir=isolated_config.audio_cache_dir,
        sessions_file=isolated_config.sessions_file,
        web_dir=isolated_config.web_dir,
        kokoro_python=Path(sys.executable),
        default_cwd=isolated_config.default_cwd,
        workspaces_root=isolated_config.workspaces_root,
        claude_projects_dir=isolated_config.claude_projects_dir,
        codex_sessions_dir=isolated_config.codex_sessions_dir,
        antigravity_brain_dir=isolated_config.antigravity_brain_dir,
        antigravity_cli_brain_dir=isolated_config.antigravity_cli_brain_dir,
    )
    cfg.ensure_dirs()

    tts = LocalKokoroTTS(cfg, worker_timeout_sec=0.25)
    tts._worker_script = fake_worker

    # 1. Hanging worker triggers TimeoutError without deadlock and resets _proc
    try:
        tts.synthesize_mp3("HANG forever")
        assert False, "Expected TimeoutError"
    except TimeoutError:
        pass
    assert tts._proc is None

    # 2. Subsequent call spawns a fresh worker and completes handshake cleanly
    proc = tts._ensure_worker()
    assert proc.poll() is None
    tts.shutdown()


def test_playback_stale_content_version_rejection_and_validation(isolated_config: BridgeConfig) -> None:
    db = WalkDatabase(isolated_config.db_path)
    tts = FakeTTS(isolated_config.audio_cache_dir)
    svc = PlaybackService(db, tts)

    sess, msg = _seed_session_and_message(
        db,
        ext_id="s-stale",
        markdown_text="First provisional answer.",
        source_message_id="codex:turn:t-stale",
        is_authoritative=False,
    )
    svc.enqueue_auto(msg["id"])

    # Validation checks
    with pytest.raises(KeyError):
        svc.prepare_segment("missing-msg-id", 0)
    with pytest.raises(ValueError):
        svc.prepare_segment(msg["id"], 0, mode="invalid_mode")
    with pytest.raises(IndexError):
        svc.prepare_segment(msg["id"], -1)
    with pytest.raises(IndexError):
        svc.prepare_segment(msg["id"], 99)

    # get_segment_audio_path works for matching version and never sets listened_at
    path_v1 = svc.get_segment_audio_path(msg["id"], 0, expected_content_version=1)
    assert path_v1.exists()
    assert db.get_message(msg["id"])["listened_at"] is None

    # Canonical reconciliation bumps content_version -> 2
    upgraded = db.append_message(
        session_id=sess["id"],
        role="assistant",
        markdown_text="Updated authoritative answer.",
        source_message_id="codex:turn:t-stale",
        is_authoritative=True,
        playback_eligible=True,
        auto_enqueue_playback=True,
    )
    assert upgraded is not None and upgraded["content_version"] == 2

    # Stale content_version=1 is rejected on segment fetch, audio path, and ALL acks
    with pytest.raises(StaleContentVersionError):
        svc.prepare_segment(msg["id"], 0, expected_content_version=1)
    with pytest.raises(StaleContentVersionError):
        svc.get_segment_audio_path(msg["id"], 0, expected_content_version=1)
    for fn in (
        lambda: svc.ack_started(msg["id"], 0, expected_content_version=1),
        lambda: svc.ack_progress(msg["id"], 0, 1.5, expected_content_version=1),
        lambda: svc.ack_paused(msg["id"], 0, 1.5, expected_content_version=1),
        lambda: svc.ack_segment_completed(msg["id"], 0, expected_content_version=1),
        lambda: svc.ack_answer_completed(msg["id"], expected_content_version=1),
        lambda: svc.ack_interrupted(msg["id"], 0, 1.0, expected_content_version=1),
        lambda: svc.ack_failed(msg["id"], "err", expected_content_version=1),
    ):
        with pytest.raises(StaleContentVersionError):
            fn()

    # Stale ack_answer_completed NEVER marked the updated answer as listened
    assert db.get_message(msg["id"])["listened_at"] is None

    # get_client_queue_state returns JSON-serializable state with version=2
    client_state = svc.get_client_queue_state()
    assert client_state["mode"] == "full"
    assert client_state["current"] is not None
    assert client_state["current"]["message_id"] == msg["id"]
    assert client_state["current"]["content_version"] == 2
    assert client_state["current"]["provider"] == "codex"
    assert client_state["current"]["project"] == "demo-project"
    assert len(client_state["queue"]) == 1

    # Matching version=2 ack_answer_completed marks listened_at
    done = svc.ack_answer_completed(msg["id"], expected_content_version=2)
    assert done is not None and done["state"] == "completed"
    assert db.get_message(msg["id"])["listened_at"] is not None


def test_web_app_js_segmented_playback_and_target_pinning() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available on PATH")

    app_js = Path(__file__).resolve().parents[1] / "web" / "app.js"
    syntax = subprocess.run([node, "--check", str(app_js)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    # Offline simulation of web/app.js in Node: verifies multi-segment progression,
    # 409 version refresh, autoplay-block queue preservation, and pinned session_id.
    harness = r"""
const fs = require("fs");
const assert = require("assert");

const elements = new Map();
function makeEl(id) {
  if (elements.has(id)) return elements.get(id);
  const listeners = {};
  const el = {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    disabled: false,
    checked: true,
    src: "",
    currentTime: 0,
    scrollTop: 0,
    scrollHeight: 0,
    style: {},
    dataset: {},
    options: [],
    classList: { toggle() {}, add() {}, remove() {} },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    appendChild() {},
    append() {},
    replaceChildren() {},
    remove() {},
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    dispatch(ev, arg) { (listeners[ev] || []).forEach((fn) => fn(arg)); },
    pause() {},
    play() { return Promise.resolve(); },
  };
  elements.set(id, el);
  return el;
}

const replyAudio = makeEl("replyAudio");
let blockAutoplay = false;
replyAudio.play = function () {
  if (blockAutoplay) return Promise.reject(new Error("NotAllowedError"));
  return Promise.resolve();
};

const fetchCalls = [];
let playbackPollCount = 0;
let segFetchCount = 0;
let staleTriggered = false;

global.window = { MediaRecorder: null };
global.navigator = {};
global.performance = { now: () => Date.now() };
global.FormData = class FormData { append() {} };
global.Blob = class Blob {};
global.setInterval = () => 1;
global.document = {
  getElementById: makeEl,
  querySelectorAll: () => [],
  createElement: () => makeEl("dyn_" + Math.random()),
};

global.fetch = async (url, opts = {}) => {
  fetchCalls.push({ url: String(url), method: opts.method || "GET", body: opts.body || null });
  if (url === "/api/state") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        active_session: { id: "pinned-sess-1", backend: "codex", title: "Pinned", cwd: "/proj" },
        latest_event_id: 1,
        workspaces: ["proj"],
        unified_sessions: [],
      }),
    };
  }
  if (url.startsWith("/api/mobile/history/")) return {ok:true,json:async()=>({messages:[]})};
  if (url === "/api/playback") {
    playbackPollCount += 1;
    if (playbackPollCount === 1) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          mode: "full",
          current: { message_id: "m1", content_version: 1, mode: "full", state: "queued", segment_index: 0, total_segments: 2 },
          queue: [],
        }),
      };
    }
    if (playbackPollCount === 2) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          mode: "full",
          current: { message_id: "m1", content_version: 2, mode: "full", state: "queued", segment_index: 0, total_segments: 2 },
          queue: [],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ mode: "full", current: null, queue: [] }) };
  }
  if (String(url).startsWith("/api/playback/m1/segments/")) {
    segFetchCount += 1;
    if (!staleTriggered && String(url).includes("content_version=1")) {
      staleTriggered = true;
      return { ok: false, status: 409, json: async () => ({ detail: "stale" }) };
    }
    const segIdx = String(url).includes("/segments/1") ? 1 : 0;
    return {
      ok: true,
      status: 200,
      json: async () => ({
        message_id: "m1",
        content_version: 2,
        mode: "full",
        segment_index: segIdx,
        total_segments: 2,
        status: "ready",
        audio_url: `/api/playback/m1/segments/${segIdx}/audio?content_version=2&mode=full`,
      }),
    };
  }
  if (String(url).startsWith("/api/playback/m1/ack")) {
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }
  if (url === "/api/text-turn") {
    return { ok: true, status: 200, json: async () => ({ reply_text: "ok", backend: "codex" }) };
  }
  return { ok: true, status: 200, json: async () => ({ events: [], latest_event_id: 1 }) };
};

const code = fs.readFileSync(process.argv[1], "utf8");
eval(code);

(async () => {
  const autoPull = makeEl("autoPullToggle");
  autoPull.checked = true;
  await new Promise((r) => setTimeout(r, 30));

  // Trigger poll via refresh + background poll by simulating interval tick:
  // First verify text-turn pins selectedSessionId
  const textInput = makeEl("textInput");
  textInput.value = "hello pinned";
  textInput.dispatch("focus");
  await makeEl("textForm").dispatch("submit", { preventDefault() {} });
  await new Promise((r) => setTimeout(r, 40));

  // Trigger segment 0 -> ended -> segment 1 -> ended -> answer_completed
  if (typeof replyAudio.onended === "function") {
    await replyAudio.onended();
    await new Promise((r) => setTimeout(r, 20));
  }
  if (typeof replyAudio.onended === "function") {
    await replyAudio.onended();
    await new Promise((r) => setTimeout(r, 20));
  }

  const selectCalls = fetchCalls.filter((c) => c.url === "/api/sessions/select");
  assert.strictEqual(selectCalls.length, 0, "Background playback must NEVER call /api/sessions/select");

  const textTurnCall = fetchCalls.find((c) => c.url === "/api/text-turn");
  assert.ok(textTurnCall, "Expected /api/text-turn call");
  assert.strictEqual(JSON.parse(textTurnCall.body).session_id, "pinned-sess-1");

  const ackCalls = fetchCalls
    .filter((c) => c.url === "/api/playback/m1/ack")
    .map((c) => JSON.parse(c.body));
  assert.ok(staleTriggered, "Expected 409 stale refresh");
  assert.deepStrictEqual(
    ackCalls.map((a) => [a.event, a.segment_index, a.content_version]),
    [
      ["started", 0, 2],
      ["segment_completed", 0, 2],
      ["started", 1, 2],
      ["segment_completed", 1, 2],
      ["answer_completed", 1, 2],
    ],
  );
  console.log("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = subprocess.run([node, "-e", harness, str(app_js)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "OK" in res.stdout
