"""Offline tests for read-only legacy sessions.json import into SQLite."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from walk_bridge.config import BridgeConfig
from walk_bridge.database import WalkDatabase
from walk_bridge.legacy_import import (
    LEGACY_IMPORT_PREF_KEY,
    LegacyImportError,
    import_legacy_sessions_json,
)
from walk_bridge.session_store import SessionStore


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_legacy_payload() -> dict:
    return {
        "active_session_id": "legacy-codex-1",
        "sessions": [
            {
                "id": "legacy-codex-1",
                "backend": "codex",
                "title": "Codex · walk-voice-bridge",
                "cwd": r"C:\Projects\walk-voice-bridge",
                "external_session_id": "codex-ext-1",
                "source": "bridge",
                "updated_at": "2026-12-26T10:00:00+00:00",
                "history": [
                    {"role": "user", "text": "Check status", "timestamp": "2026-12-26T09:59:00+00:00"},
                    {"role": "assistant", "text": "All clear.", "timestamp": "2026-12-26T10:00:00+00:00"},
                ],
                "meta": {"custom": 1},
            },
            {
                "id": "legacy-agy-cli-1",
                "backend": "antigravity",
                "title": "Antigravity CLI · abc123",
                "cwd": r"C:\Projects\demo",
                "external_session_id": "agy-cli-ext-1",
                "source": "discovered",
                "updated_at": "2026-12-26T10:05:00+00:00",
                "history": [
                    {"role": "user", "text": "Run lint", "timestamp": "2026-12-26T10:05:00+00:00"},
                ],
                "meta": {"transcript_path": "/home/user/.gemini/antigravity-cli/brain/abc/transcript.jsonl"},
            },
            {
                "id": "legacy-agy-desk-1",
                "backend": "antigravity",
                "title": "Antigravity · def456",
                "cwd": r"C:\Projects\demo",
                "external_session_id": "agy-desk-ext-1",
                "source": "discovered",
                "updated_at": "2026-12-26T10:06:00+00:00",
                "history": [],
                "meta": {"transcript_path": "/home/user/.gemini/antigravity/brain/def/transcript.jsonl"},
            },
        ],
    }


def test_complete_legacy_import_preserves_file_and_state(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(json.dumps(_sample_legacy_payload(), indent=2), encoding="utf-8")
    before_hash = _sha256(sessions_file)

    res = import_legacy_sessions_json(db, sessions_file)

    assert _sha256(sessions_file) == before_hash
    assert res.skipped is False
    assert res.reason == "imported"
    assert res.imported_sessions == 3
    assert res.imported_messages == 3
    assert res.selected_session_id == "legacy-codex-1"
    assert db.get_preference("selected_session_id") == "legacy-codex-1"
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is not None

    s_cli = db.get_session("legacy-agy-cli-1")
    s_desk = db.get_session("legacy-agy-desk-1")
    assert s_cli is not None and s_cli["provider"] == "antigravity-cli"
    assert s_desk is not None and s_desk["provider"] == "antigravity-desktop"

    # Imported messages are marked read & listened and never create playback_queue entries.
    assert db.list_playback_queue() == []
    for sid in ("legacy-codex-1", "legacy-agy-cli-1"):
        for msg in db.list_messages(sid, limit=50):
            assert msg["read_at"] is not None
            assert msg["listened_at"] is not None


def test_repeated_legacy_import_no_duplicates(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(json.dumps(_sample_legacy_payload()), encoding="utf-8")

    first = import_legacy_sessions_json(db, sessions_file)
    assert first.imported_sessions == 3
    assert first.imported_messages == 3

    second = import_legacy_sessions_json(db, sessions_file)
    assert second.skipped is True
    assert second.reason == "already_imported"
    assert second.imported_sessions == 0
    assert second.imported_messages == 0

    forced = import_legacy_sessions_json(db, sessions_file, force=True)
    assert forced.skipped is False
    assert forced.imported_sessions == 0
    assert forced.imported_messages == 0
    assert len(db.list_sessions()) == 3
    assert db.count_messages("legacy-codex-1") == 2


def test_missing_legacy_file_is_valid_fresh_install(isolated_config: BridgeConfig) -> None:
    db = WalkDatabase(isolated_config.db_path)
    res = import_legacy_sessions_json(db, isolated_config.sessions_file)
    assert res.skipped is True
    assert res.reason == "missing_file"
    assert res.imported_sessions == 0
    assert res.imported_messages == 0

    store = SessionStore(isolated_config)
    assert store.list_bridge_sessions() == []


def test_malformed_json_raises_and_preserves_existing_db(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    existing = db.create_session(provider="claude", title="Existing SQLite")
    db.append_message(session_id=existing["id"], role="user", markdown_text="Keep me")

    bad_file = tmp_path / "sessions.json"
    bad_file.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(LegacyImportError):
        import_legacy_sessions_json(db, bad_file)

    assert db.get_session(existing["id"]) is not None
    assert db.count_messages(existing["id"]) == 1
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None


@pytest.mark.parametrize(
    "bad_payload",
    [
        ["not-a-dict"],
        {"sessions": "not-a-list"},
        {"sessions": [{"id": "", "backend": "codex"}]},
        {"sessions": [{"id": "dup", "backend": "codex"}, {"id": "dup", "backend": "claude"}]},
        {"sessions": [{"id": "s1", "backend": "unknown-agent"}]},
        {"sessions": [{"id": "s1", "backend": "codex", "source": "invalid-source"}]},
        {"sessions": [{"id": "s1", "backend": "codex", "history": [{"role": "tool", "text": "x"}]}]},
        {
            "sessions": [
                {"id": "s1", "backend": "codex", "external_session_id": "ext-same"},
                {"id": "s2", "backend": "codex", "external_session_id": "ext-same"},
            ]
        },
    ],
)
def test_invalid_or_conflicting_records_rollback_cleanly(tmp_path: Path, bad_payload: object) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    keep = db.create_session(provider="claude", title="Keep Intact")
    db.append_message(session_id=keep["id"], role="assistant", markdown_text="Do not lose")

    bad_file = tmp_path / "sessions.json"
    bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")

    with pytest.raises(LegacyImportError):
        import_legacy_sessions_json(db, bad_file)

    assert [s["id"] for s in db.list_sessions()] == [keep["id"]]
    assert db.count_messages(keep["id"]) == 1
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None


def test_conflicting_existing_sqlite_external_id_rolls_back(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    db.create_session(provider="codex", external_session_id="codex-ext-1", title="SQLite Owner")

    payload = _sample_legacy_payload()
    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(LegacyImportError, match="Conflicting existing session"):
        import_legacy_sessions_json(db, sessions_file)

    # None of the other sessions in the failed batch should have been committed.
    assert db.get_session("legacy-agy-cli-1") is None
    assert db.get_session("legacy-agy-desk-1") is None
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None


def test_newer_sqlite_records_not_overwritten_and_deleted_not_resurrected(isolated_config: BridgeConfig) -> None:
    isolated_config.ensure_dirs()
    isolated_config.sessions_file.write_text(json.dumps(_sample_legacy_payload()), encoding="utf-8")
    before_hash = _sha256(isolated_config.sessions_file)

    store1 = SessionStore(isolated_config)
    assert store1.active_session_id == "legacy-codex-1"

    # Mutate SQLite state after import: update title, add a new message, switch active, delete another session.
    store1.db.update_session("legacy-codex-1", title="Newer SQLite Title")
    s1 = store1.get("legacy-codex-1")
    assert s1 is not None
    store1.record_turn(s1, "Newer user prompt", "Newer assistant answer")
    store1.db.delete_session("legacy-agy-desk-1")
    store1.active_session_id = "legacy-agy-cli-1"

    # Restart SessionStore with legacy sessions.json still present on disk.
    store2 = SessionStore(isolated_config)
    assert _sha256(isolated_config.sessions_file) == before_hash
    assert store2.active_session_id == "legacy-agy-cli-1"
    reloaded = store2.get("legacy-codex-1")
    assert reloaded is not None
    assert reloaded.title == "Newer SQLite Title"
    assert store2.db.count_messages("legacy-codex-1") == 4
    assert store2.get("legacy-agy-desk-1") is None


# ---------------------------------------------------------------------------
# Task 1.1a Regression Tests: FIX 3 (legacy identity & message conflict validation)
# ---------------------------------------------------------------------------


def test_existing_session_id_with_different_provider_raises_and_rolls_back(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    db.create_session(id="shared-id", provider="codex", external_session_id="A", title="Codex A")
    db.append_message(session_id="shared-id", role="user", markdown_text="Codex msg")

    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "new-valid-before-conflict",
                        "backend": "codex",
                        "external_session_id": "codex-ok",
                        "history": [{"role": "user", "text": "Should roll back"}],
                    },
                    {
                        "id": "shared-id",
                        "backend": "claude",
                        "external_session_id": "C",
                        "history": [{"role": "user", "text": "Claude C msg"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    before_hash = _sha256(sessions_file)

    with pytest.raises(LegacyImportError, match="Conflicting provider"):
        import_legacy_sessions_json(db, sessions_file)

    assert _sha256(sessions_file) == before_hash
    assert db.get_session("new-valid-before-conflict") is None
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None
    assert db.count_messages("shared-id") == 1


def test_existing_session_id_with_different_external_id_raises_and_rolls_back(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    db.create_session(id="s-1", provider="codex", external_session_id="ext-A", title="Codex A")

    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "sessions": [
                    {"id": "earlier-s", "backend": "claude", "external_session_id": "ext-earlier", "history": []},
                    {
                        "id": "s-1",
                        "backend": "codex",
                        "external_session_id": "ext-B",
                        "history": [{"role": "assistant", "text": "Wrong conversation"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(LegacyImportError, match="Conflicting external_session_id"):
        import_legacy_sessions_json(db, sessions_file)

    assert db.get_session("earlier-s") is None
    assert db.count_messages("s-1") == 0
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None


@pytest.mark.parametrize(
    ("db_ext", "legacy_ext", "db_cwd", "legacy_cwd"),
    [
        ("ext-present", "", "/proj/a", "/proj/a"),
        ("", "ext-present", "/proj/a", "/proj/a"),
        ("", "", "/proj/a", "/proj/b"),
        ("", "", "/proj/a", ""),
    ],
)
def test_uncertain_or_missing_identity_rejected_conservatively(
    tmp_path: Path, db_ext: str, legacy_ext: str, db_cwd: str, legacy_cwd: str
) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    db.create_session(id="s-uncertain", provider="codex", external_session_id=db_ext, cwd=db_cwd)

    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "s-uncertain",
                        "backend": "codex",
                        "external_session_id": legacy_ext,
                        "cwd": legacy_cwd,
                        "history": [{"role": "user", "text": "Ambiguous"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(LegacyImportError):
        import_legacy_sessions_json(db, sessions_file)

    assert db.count_messages("s-uncertain") == 0
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None


def test_matching_unbound_identity_and_matching_external_id_import_idempotently(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    db.create_session(id="s-unbound", provider="codex", external_session_id="", cwd="/proj/same")
    db.create_session(id="s-bound", provider="claude", external_session_id="ext-match", cwd="/proj/other")

    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "s-unbound",
                        "backend": "codex",
                        "external_session_id": "",
                        "cwd": "/proj/same",
                        "history": [{"role": "user", "text": "Hello"}],
                    },
                    {
                        "id": "s-bound",
                        "backend": "claude",
                        "external_session_id": "ext-match",
                        "cwd": "/proj/other",
                        "history": [{"role": "assistant", "text": "World"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    res1 = import_legacy_sessions_json(db, sessions_file)
    assert res1.imported_sessions == 0
    assert res1.imported_messages == 2
    assert db.count_messages("s-unbound") == 1
    assert db.count_messages("s-bound") == 1

    res2 = import_legacy_sessions_json(db, sessions_file, force=True)
    assert res2.imported_sessions == 0
    assert res2.imported_messages == 0


def test_duplicate_legacy_source_id_with_incompatible_content_raises_and_rolls_back(tmp_path: Path) -> None:
    db = WalkDatabase(tmp_path / "walk.db")
    db.create_session(id="s-msg-conflict", provider="codex", external_session_id="ext-1", cwd="/proj/a")
    db.append_message(
        session_id="s-msg-conflict",
        role="user",
        markdown_text="Original text",
        source_message_id="legacy:s-msg-conflict:0",
    )

    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(
        json.dumps(
            {
                "sessions": [
                    {"id": "new-session-before", "backend": "claude", "external_session_id": "ext-before", "history": []},
                    {
                        "id": "s-msg-conflict",
                        "backend": "codex",
                        "external_session_id": "ext-1",
                        "cwd": "/proj/a",
                        "history": [
                            {"role": "user", "text": "Incompatible edited text"},
                            {"role": "assistant", "text": "New message"},
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    before_hash = _sha256(sessions_file)

    with pytest.raises(LegacyImportError, match="Conflicting content for legacy message"):
        import_legacy_sessions_json(db, sessions_file)

    assert _sha256(sessions_file) == before_hash
    assert db.get_session("new-session-before") is None
    assert db.count_messages("s-msg-conflict") == 1
    assert db.get_preference(LEGACY_IMPORT_PREF_KEY) is None
