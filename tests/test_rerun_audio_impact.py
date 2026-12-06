"""Run again on Segment narration counts the voiced blocks a re-run would re-cut.

The count runs the re-run's own steps without storing anything. Each test
prepares a book through the real job, voices its blocks, counts, and runs the
job again to show the run loses no more blocks than were counted.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from sqlalchemy import select

from pandrator.web import models as m
from pandrator.web import rerun_audio_impact
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.rerun_audio_impact import prepare_text_audio_impact
from pandrator.web.workspace_settings import WorkspaceSettingsService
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
        audio_revision=0,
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


def _audio_settings(case: SimpleNamespace, **values: Any) -> None:
    saved = WorkspaceSettingsService(case.database).update(
        case.sid, "audio", case.audio_revision, values
    )
    case.audio_revision = saved["revision"]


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


def _dump(case: SimpleNamespace) -> list[str]:
    """The project database, without the request audit every HTTP read appends to."""
    with sqlite3.connect(case.services["paths"].database) as connection:
        return [line for line in connection.iterdump() if '"audit_' not in line]


def _count(case: SimpleNamespace) -> dict[str, Any]:
    response = case.client.get(f"/api/v1/sessions/{case.sid}/stages/prepare_text/impact?audio=1")
    assert response.status_code == 200, response.get_json()
    return response.get_json()["audio_impact"]


def _voiced_book(case: SimpleNamespace) -> list[str]:
    _prepare(case)
    blocks = _blocks(case)
    _voice(case, blocks)
    return blocks


def test_an_unchanged_rerun_counts_nothing_and_loses_nothing(book):
    blocks = _voiced_book(book)
    before = _dump(book)
    impact = _count(book)
    assert _dump(book) == before
    assert impact == {
        "available": True,
        "blocks": len(blocks),
        "blocks_with_audio": len(blocks),
        "blocks_losing_audio": 0,
        "blocks_recut": 0,
    }
    _prepare(book)
    assert _voiced(book) == set(blocks)


def test_a_changed_rerun_loses_no_more_blocks_than_counted(book):
    blocks = _voiced_book(book)
    _text_settings(book, max_sentence_length=40)
    before = _dump(book)
    impact = _count(book)
    assert _dump(book) == before
    assert impact["available"] is True
    assert impact["blocks_with_audio"] == len(blocks)
    assert 0 < impact["blocks_losing_audio"] <= impact["blocks_recut"] <= len(blocks)
    _prepare(book)
    lost = len(blocks) - len(_voiced(book) & set(blocks))
    assert lost <= impact["blocks_losing_audio"]


def test_only_the_voiced_recut_blocks_are_counted(book):
    blocks = _voiced_book(book)
    with book.database.session() as session:
        session.execute(
            m.AudioTake.__table__.update()
            .where(m.AudioTake.generation_segment_id == blocks[0])
            .values(status="failed")
        )
    _text_settings(book, max_sentence_length=40)
    impact = _count(book)
    assert impact["blocks_with_audio"] == len(blocks) - 1
    assert impact["blocks_losing_audio"] == impact["blocks_recut"] - 1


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


def test_without_a_plan_or_takes_nothing_is_segmented(book):
    impact = _count(book)
    assert impact == {
        "available": True,
        "blocks": 0,
        "blocks_with_audio": 0,
        "blocks_losing_audio": 0,
        "blocks_recut": None,
    }
    _prepare(book)
    blocks = _blocks(book)
    book.segmenter.reset_mock()
    assert _count(book) == {
        "available": True,
        "blocks": len(blocks),
        "blocks_with_audio": 0,
        "blocks_losing_audio": 0,
        "blocks_recut": None,
    }
    book.segmenter.assert_not_called()


def test_another_stage_and_the_plain_impact_have_no_count(book):
    _voiced_book(book)
    book.segmenter.reset_mock()
    base = f"/api/v1/sessions/{book.sid}/stages"
    for url in (f"{base}/prepare_text/impact", f"{base}/clean_source/impact?audio=1"):
        response = book.client.get(url)
        assert response.status_code == 200, response.get_json()
        assert "audio_impact" not in response.get_json()
    book.segmenter.assert_not_called()


def test_a_count_that_cannot_be_made_names_its_reason(book):
    _voiced_book(book)
    book.source_path.unlink()
    impact = _count(book)
    assert impact["available"] is False
    assert impact["reason"] == "The cleaned text file could not be read."
    assert str(book.session_dir) not in impact["reason"]
    book.source_path.write_text(TEXT, encoding="utf-8")
    # Another failure's own words may carry a path; the dialog gets fixed words.
    book.segmenter.side_effect = RuntimeError(f"Failed reading {book.source_path}.")
    impact = _count(book)
    assert impact == {
        "available": False,
        "reason": "The text could not be segmented.",
        "blocks": None,
        "blocks_with_audio": None,
        "blocks_losing_audio": None,
        "blocks_recut": None,
    }
    # The app's own worded refusals are shown as they are.
    book.segmenter.side_effect = ValueError("Annotated text changed. Reannotate it.")
    assert _count(book)["reason"] == "Annotated text changed. Reannotate it."
    book.segmenter.side_effect = _packed
    # A missing artifact's error carries its raw id.
    handlers = book.services["workflow_handlers"]
    with mock.patch.object(handlers, "_resolve_input", side_effect=KeyError("raw-artifact-id")):
        assert _count(book)["reason"] == "The cleaned text was not found."
    # A database failure on the first read is a count that cannot be made, not an error.
    with mock.patch(
        "pandrator.web.rerun_audio_impact._active_revision",
        side_effect=RuntimeError("database is locked"),
    ):
        impact = _count(book)
    assert (impact["available"], impact["reason"]) == (False, "The text could not be segmented.")


def test_the_service_count_matches_the_route(book):
    _voiced_book(book)
    _text_settings(book, max_sentence_length=40)
    direct = prepare_text_audio_impact(
        book.services["workflows"], book.services["workflow_handlers"], book.sid
    )
    assert direct == _count(book)


# The default Generate-audio plan reuses an unchanged book's Segment narration:
# the prepared text is compared by the preparation settings it was made with.


def _plan_decisions(case: SimpleNamespace) -> dict[str, dict[str, Any]]:
    response = case.client.post(
        f"/api/v1/sessions/{case.sid}/workflow-plans",
        json={"target_stage": "generate_audio", "overrides": {}, "continuation": True},
        headers={**case.headers, "Idempotency-Key": f"plan-{case.text_revision}"},
    )
    assert response.status_code in {200, 201}, response.get_json()
    return {step["stage"]: step for step in response.get_json()["ordered_steps"]}


def _mismatches(case: SimpleNamespace) -> list[dict[str, Any]]:
    response = case.client.get(
        f"/api/v1/sessions/{case.sid}/stages/generate_audio/settings-mismatches"
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()["mismatches"]


def test_the_default_plan_reuses_an_unchanged_book(book):
    _voiced_book(book)
    steps = _plan_decisions(book)
    assert steps["clean_source"]["decision"] == "reuse_if_unchanged"
    assert steps["prepare_text"]["decision"] == "reuse_if_unchanged"
    assert steps["prepare_text"]["reuse_basis"] == "preparation_settings"
    assert _mismatches(book) == []


def test_a_changed_preparation_setting_runs_segment_narration_and_names_it(book):
    _voiced_book(book)
    _audio_settings(book, paragraph_silence_ms=900)
    steps = _plan_decisions(book)
    assert steps["clean_source"]["decision"] == "reuse_if_unchanged"
    assert steps["prepare_text"]["decision"] == "run"
    [mismatch] = _mismatches(book)
    assert mismatch == {
        "stage": "prepare_text",
        "reasons": ["settings_changed"],
        "changed_fields": ["paragraph_silence_ms"],
        "stored": {"paragraph_silence_ms": 700},
        "current": {"paragraph_silence_ms": 900},
    }


def test_a_changed_text_setting_names_the_segmentation_fields(book):
    _voiced_book(book)
    _text_settings(book, max_sentence_length=40)
    mismatch = next(item for item in _mismatches(book) if item["stage"] == "prepare_text")
    assert mismatch["reasons"] == ["settings_changed"]
    assert mismatch["changed_fields"] == ["audiobook_chunk_budget", "max_sentence_length"]
    assert mismatch["stored"]["max_sentence_length"] == 80
    assert mismatch["current"]["max_sentence_length"] == 40


def test_non_utf8_cleaned_text_returns_friendly_unavailable_reason(book):
    _voiced_book(book)
    book.source_path.write_bytes(b"\xff\xfe\x00\x80")
    impact = _count(book)
    assert impact == {
        "available": False,
        "reason": "The cleaned text file could not be read.",
        "blocks": None,
        "blocks_with_audio": None,
        "blocks_losing_audio": None,
        "blocks_recut": None,
    }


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


class _Counts:
    """Direct counts on threads, with the segmenter held until the test lets it go."""

    def __init__(self, case: SimpleNamespace) -> None:
        self.case = case
        self.gate = threading.Event()
        self.started = threading.Event()
        self.limits: list[int] = []
        self.languages: list[str] = []
        self.failure: Exception | None = None
        self.results: list[dict[str, Any]] = []
        self.threads: list[threading.Thread] = []
        case.segmenter.side_effect = self.segment

    def segment(self, text: str, options: dict[str, Any], progress_callback: Any = None):
        first = not self.limits
        self.limits.append(int(options["max_sentence_length"]))
        self.languages.append(str(options.get("language")))
        if first:
            self.started.set()
            assert self.gate.wait(30), "the held segmentation was never released"
            if self.failure is not None:
                raise self.failure
        return _packed(text, options, progress_callback)

    def count(self) -> dict[str, Any]:
        services = self.case.services
        return rerun_audio_impact.prepare_text_audio_impact(
            services["workflows"], services["workflow_handlers"], self.case.sid
        )

    def start(self, *, route: bool = False) -> threading.Thread:
        """Count on a thread, through the HTTP route or the service."""
        count = (lambda: _count(self.case)) if route else self.count
        thread = threading.Thread(target=lambda: self.results.append(count()), daemon=True)
        thread.start()
        self.threads.append(thread)
        return thread

    def wait_for_waiters(self, waiters: int) -> None:
        deadline = threading.Event()
        for _ in range(600):
            with rerun_audio_impact._flights_lock:
                joined = sum(flight.waiters for flight in rerun_audio_impact._flights.values())
            if joined >= waiters:
                return
            deadline.wait(0.05)
        raise AssertionError("the second count never joined the first")

    def finish(self) -> None:
        self.gate.set()
        for thread in self.threads:
            thread.join(30)
            assert not thread.is_alive()


@pytest.mark.parametrize("failing", [False, True])
def test_overlapping_counts_share_one_segmentation(book, failing):
    _voiced_book(book)
    _text_settings(book, max_sentence_length=40)
    counts = _Counts(book)
    if failing:
        counts.failure = OSError(f"Failed reading {book.source_path}.")
    book.segmenter.reset_mock()
    try:
        counts.start()
        assert counts.started.wait(30)
        # A request through the route joins the count like a direct one.
        counts.start(route=True)
        counts.wait_for_waiters(1)
        counts.start()
        counts.wait_for_waiters(2)
    finally:
        counts.finish()
    assert counts.limits == [40]
    assert len(counts.results) == 3
    assert counts.results[0] == counts.results[1] == counts.results[2]
    if failing:
        assert counts.results[0]["available"] is False
        # Not the fallback a waiter would see if the leader's result were lost.
        assert counts.results[0]["reason"] == "The cleaned text file could not be read."
        assert str(book.session_dir) not in counts.results[0]["reason"]
    else:
        assert counts.results[0]["available"] is True
        assert 0 < counts.results[0]["blocks_losing_audio"]
    # Nothing is kept once the count ends: the next count segments again.
    assert rerun_audio_impact._flights == {}
    book.segmenter.side_effect = _packed
    calls = book.segmenter.call_count
    assert _count(book)["available"] is True
    assert book.segmenter.call_count == calls + 1


def test_a_count_after_a_settings_change_makes_its_own_segmentation(book):
    _voiced_book(book)
    _text_settings(book, max_sentence_length=40)
    counts = _Counts(book)
    book.segmenter.reset_mock()
    try:
        first = counts.start()
        assert counts.started.wait(30)
        _text_settings(book, max_sentence_length=60)
        # The first count is still held; this one has other settings, so it must
        # finish without waiting for the first.
        second = counts.start()
        second.join(30)
        assert not second.is_alive(), "the count with other settings joined the held one"
        assert first.is_alive()
    finally:
        counts.finish()
    assert counts.limits == [40, 60]
    assert [result["available"] for result in counts.results] == [True, True]


def test_a_count_after_a_source_language_change_makes_its_own_segmentation(book):
    _voiced_book(book)
    _text_settings(book, max_sentence_length=40)
    counts = _Counts(book)
    book.segmenter.reset_mock()
    try:
        first = counts.start()
        assert counts.started.wait(30)
        with book.database.session() as db:
            db.get(m.SessionRecord, book.sid).source_language = "de"
        # Segmentation reads the language before it starts, so this count must
        # not join the held one.
        second = counts.start()
        second.join(30)
        assert not second.is_alive(), "the count in another language joined the held one"
        assert first.is_alive()
    finally:
        counts.finish()
    assert counts.languages == ["en", "de"]
