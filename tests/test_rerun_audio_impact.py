"""What the fork adds to the count and freshness check of Segment narration.

Edits, manual pauses included, stay with their blocks, and short paragraphs
can be joined. The count and the check themselves are covered with the job in
``test_audiobook_generation_preparation.py``.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from sqlalchemy import select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db import models as m
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root

TEXT = (
    "The lantern burned beside the window. Rain tapped on the glass. "
    "She turned the page slowly. The room stayed quiet. "
    "A clock struck nine somewhere below. Nobody came up the stairs. "
    "The letter lay unopened on the desk. Its seal was red and cracked."
)


def _packed(text: str, options: dict[str, Any], progress_callback: Any = None) -> list[dict]:
    """A stand-in segmenter: sentences packed up to the run's target length."""
    limit = int(options["max_sentence_length"])
    records: list[dict[str, Any]] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        if current and len(current) + 1 + len(sentence) > limit:
            records.append({"original_sentence": current})
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        records.append({"original_sentence": current})
    return records


@pytest.fixture
def book(tmp_path: Path) -> Iterator[SimpleNamespace]:
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=str(tmp_path), testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
    services = app.extensions["pandrator"]
    session = services["sessions"].create("Rerun audio impact", source_language="en")
    session_dir = services["paths"].sessions / session.storage_key
    session_dir.mkdir(parents=True, exist_ok=True)
    upload = services["paths"].uploads / "narration.txt"
    upload.write_text(TEXT, encoding="utf-8")
    uploaded = services["artifacts"].register(
        upload,
        kind="text",
        role="upload",
        session_id=session.id,
        metadata={"original_filename": "narration.txt"},
    )
    library = services["source_library"]
    asset = library.ensure_for_artifact(uploaded.id, display_name="Narration", kind="text")
    library.attach(session.id, asset.id)
    text_revision = WorkspaceSettingsService(services["database"]).update(
        session.id, "text", 0, {"audiobook_chunking": "manual", "max_sentence_length": 80}
    )["revision"]
    # The book's text is cleaned by Clean source, as the app cleans it.
    resolved = services["workflows"].resolve_stage(session.id, "clean_source")
    cleaned = services["workflow_handlers"].clean_source(
        resolved.payload, lambda *_args: None, threading.Event()
    )
    source_path = services["artifacts"].resolve(cleaned["artifact_id"])[1]
    case = SimpleNamespace(
        app=app,
        client=client,
        headers={"X-CSRF-Token": csrf},
        services=services,
        database=services["database"],
        sid=session.id,
        session_dir=session_dir,
        source_path=source_path,
        text_revision=text_revision,
    )
    with mock.patch(
        "pandrator.logic.text_preprocessor.preprocess_text", side_effect=_packed
    ) as segmenter:
        case.segmenter = segmenter
        try:
            yield case
        finally:
            services["database"].dispose()


def _text_settings(case: SimpleNamespace, **values: Any) -> None:
    saved = WorkspaceSettingsService(case.database).update(
        case.sid,
        "text",
        case.text_revision,
        {"audiobook_chunking": "manual", **values},
    )
    case.text_revision = saved["revision"]


def _prepare(case: SimpleNamespace) -> dict[str, Any]:
    resolved = case.services["workflows"].resolve_stage(case.sid, "prepare_text")
    return case.services["workflow_handlers"].prepare_text(
        resolved.payload, lambda *_args: None, threading.Event()
    )


def _active(case: SimpleNamespace) -> str:
    with case.database.session() as session:
        return session.scalar(
            select(m.GenerationPlan.active_revision_id).where(
                m.GenerationPlan.session_id == case.sid
            )
        )


def _blocks(case: SimpleNamespace) -> list[str]:
    listing = m.generation_revision_blocks_table
    with case.database.session() as session:
        return list(
            session.scalars(
                select(listing.c.block_id)
                .where(listing.c.revision_id == _active(case), listing.c.removed.is_(False))
                .order_by(listing.c.ordinal)
            )
        )


def _voice(case: SimpleNamespace, block_ids: list[str]) -> None:
    """Give each block a completed take with a recording, as generation leaves it."""
    for block_id in block_ids:
        path = case.session_dir / f"take-{block_id}.wav"
        path.write_bytes(b"RIFF")
        artifact = case.services["artifacts"].register(
            path, kind="audio", role="audio_take", session_id=case.sid
        )
        with case.database.session() as session:
            session.add(
                m.AudioTake(
                    generation_segment_id=block_id,
                    artifact_id=artifact.id,
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )


def _voiced(case: SimpleNamespace) -> set[str]:
    blocks = _blocks(case)
    with case.database.session() as session:
        return set(
            session.scalars(
                select(m.AudioTake.generation_segment_id)
                .join(m.Artifact, m.Artifact.id == m.AudioTake.artifact_id)
                .where(
                    m.AudioTake.generation_segment_id.in_(blocks),
                    m.AudioTake.is_active.is_(True),
                    m.AudioTake.status == "completed",
                    m.Artifact.state != "deleted",
                )
            )
        )


def _count(case: SimpleNamespace) -> dict[str, Any]:
    response = case.client.get(f"/api/v1/sessions/{case.sid}/stages/prepare_text/impact?audio=1")
    assert response.status_code == 200, response.get_json()
    return response.get_json()["audio_impact"]


def _voiced_book(case: SimpleNamespace) -> list[str]:
    _prepare(case)
    blocks = _blocks(case)
    _voice(case, blocks)
    return blocks


@pytest.mark.parametrize("edit", ["spoken_form", "manual_pause", "hand_edit"])
def test_an_edited_block_is_kept_and_not_counted(book, edit):
    blocks = _voiced_book(book)
    generation = book.services["generation"]
    with book.database.session() as session:
        block = session.execute(
            select(m.generation_blocks_table.c.revision, m.generation_blocks_table.c.text).where(
                m.generation_blocks_table.c.id == blocks[0]
            )
        ).one()
    changes = {
        "spoken_form": {"optimized_text": block.text.replace("lantern", "lamp")},
        "manual_pause": {"silence_after_ms": 2000},
        "hand_edit": {"text": block.text.replace("lantern", "candle")},
    }[edit]
    edited = generation.update_segment(blocks[0], block.revision, changes)["id"]
    blocks = _blocks(book)
    assert edited in blocks
    if edited not in _voiced(book):
        _voice(book, [edited])
    voiced = _voiced(book)
    impact = _count(book)
    assert impact["blocks_losing_audio"] == 0
    assert impact["blocks_with_audio"] == len(voiced)
    _prepare(book)
    assert edited in _blocks(book)
    assert _voiced(book) == voiced


def _mismatches(case: SimpleNamespace) -> list[dict[str, Any]]:
    response = case.client.get(
        f"/api/v1/sessions/{case.sid}/stages/generate_audio/settings-mismatches"
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()["mismatches"]


def test_corrupt_persisted_chunking_settings_report_unverifiable_instead_of_500(book):
    _voiced_book(book)
    with book.database.immediate_session() as session:
        setting = session.get(m.SessionSetting, (book.sid, "text"))
        assert setting is not None
        setting.value_json = {
            **dict(setting.value_json or {}),
            "audiobook_chunking": "corrupt-mode",
        }
    mismatches = _mismatches(book)
    mismatch = next(item for item in mismatches if item["stage"] == "prepare_text")
    assert mismatch["reasons"] == ["settings_unverifiable"]


def test_short_paragraph_words_is_ignored_when_sentence_appending_is_off(book):
    _text_settings(
        book,
        max_sentence_length=80,
        enable_sentence_appending=False,
        audiobook_short_paragraph_words=0,
    )
    prepared = _prepare(book)
    with book.database.session() as session:
        art = session.get(m.Artifact, prepared["artifact_id"])
        assert art is not None
        prep_settings = (art.metadata_json or {}).get("preparation_settings") or {}
        assert "audiobook_short_paragraph_words" not in prep_settings
    _text_settings(
        book,
        max_sentence_length=80,
        enable_sentence_appending=False,
        audiobook_short_paragraph_words=2,
    )
    assert [item for item in _mismatches(book) if item["stage"] == "prepare_text"] == []
    prepared_with_two = _prepare(book)
    with book.database.session() as session:
        art2 = session.get(m.Artifact, prepared_with_two["artifact_id"])
        assert art2 is not None
        prep_settings_2 = (art2.metadata_json or {}).get("preparation_settings") or {}
        assert "audiobook_short_paragraph_words" not in prep_settings_2
