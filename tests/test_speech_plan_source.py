"""Speech-plan source signatures and the compatibility they decide."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from pandrator.web import models as m
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.settings_policy import RevisionConflict
from pandrator.web.speech_plan_source import (
    plan_source_compatibility,
    revision_source_compatibility,
    signature_reader,
    source_plan_settings,
    source_signatures,
)
from pandrator.web.workflow_generation_start import (
    GenerationStartContext,
    run_reviewable_generation,
)

SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\nHello, world.\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\nA second complete thought.\n"
)


@pytest.fixture
def app_case(tmp_path):
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    record = services.sessions.create(
        "Source signatures", workflow_kind="subtitles", source_language="nl"
    )
    yield services, record.id
    services.database.dispose()


def _timed_artifact(services, session_id, name, *, cues, stage="translation"):
    """Register a subtitle artifact whose document holds exactly ``cues``."""
    with services.database.session() as db:
        record = db.get(m.SessionRecord, session_id)
        directory = services.paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = services.artifacts.next_available_path(directory / name)
    path.write_text(SRT, encoding="utf-8")
    artifact = services.artifacts.register(
        path, kind="srt", role=stage, session_id=session_id, metadata={"language": "nl"}
    )
    with services.database.immediate_session() as db:
        document = m.Document(session_id=session_id, stage=stage, language="nl")
        db.add(document)
        db.flush()
        revision = m.DocumentRevision(
            document_id=document.id, revision_number=1, content_hash=artifact.content_hash
        )
        db.add(revision)
        db.flush()
        document.active_revision_id = revision.id
        for ordinal, (start, end, text) in enumerate(cues):
            db.add(
                m.Segment(
                    revision_id=revision.id,
                    ordinal=ordinal,
                    node_kind="subtitle_cue",
                    start_ms=start,
                    end_ms=end,
                    text=text,
                )
            )
        db.get(m.Artifact, artifact.id).metadata_json = {
            "language": "nl",
            "revision_id": revision.id,
        }
    return artifact


def _signatures(services, artifact):
    with services.database.session() as db:
        return source_signatures(db, artifact)


def test_signatures_separate_text_from_timing(app_case):
    services, session_id = app_case
    original = _timed_artifact(
        services,
        session_id,
        "translation.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Second thought.")],
    )
    retimed = _timed_artifact(
        services,
        session_id,
        "retimed.srt",
        cues=[(1000, 2920, "Hello, world."), (4000, 5920, "Second thought.")],
    )
    first = _signatures(services, original)
    shifted = _signatures(services, retimed)
    assert first["version"] == 1
    assert shifted["text"] == first["text"]
    assert shifted["timing"] != first["timing"]


def test_one_word_edit_changes_only_the_text_signature(app_case):
    services, session_id = app_case
    original = _timed_artifact(
        services,
        session_id,
        "translation.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Second thought.")],
    )
    edited_artifact = _timed_artifact(
        services,
        session_id,
        "edited.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Third thought.")],
    )
    first = _signatures(services, original)
    edited = _signatures(services, edited_artifact)
    assert edited["text"] != first["text"]
    assert edited["timing"] == first["timing"]


def test_whitespace_only_differences_keep_the_text_signature(app_case):
    services, session_id = app_case
    original = _timed_artifact(
        services,
        session_id,
        "translation.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Second thought.")],
    )
    spaced_artifact = _timed_artifact(
        services,
        session_id,
        "spaced.srt",
        cues=[(1000, 3000, "  Hello,   world. "), (4000, 6000, "Second\tthought.")],
    )
    first = _signatures(services, original)
    spaced = _signatures(services, spaced_artifact)
    assert spaced == first


def test_narration_source_has_no_signatures_and_no_plan_fields(app_case):
    services, session_id = app_case
    with services.database.session() as db:
        record = db.get(m.SessionRecord, session_id)
        directory = services.paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "narration.json"
    path.write_text('[{"text": "A spoken paragraph."}]\n', encoding="utf-8")
    narration = services.artifacts.register(
        path, kind="json", role="prepared_text", session_id=session_id
    )
    with services.database.session() as db:
        assert source_signatures(db, narration) is None
        assert source_plan_settings(db, narration) == {}


def test_speech_optimized_source_matches_by_identity_only(app_case):
    """Two optimizations of the same subtitles must not share a text signature."""
    services, session_id = app_case
    display = _timed_artifact(
        services, session_id, "translation.srt", cues=[(1000, 3000, "Hello, world.")]
    )
    with services.database.session() as db:
        record = db.get(m.SessionRecord, session_id)
        directory = services.paths.sessions / record.storage_key
    optimized = []
    for name, text in (("first.srt", "Hello world."), ("second.srt", "Hi, world.")):
        path = directory / name
        path.write_text(f"1\n00:00:01,000 --> 00:00:03,000\n{text}\n", encoding="utf-8")
        optimized.append(
            services.artifacts.register(
                path,
                kind="srt",
                role="tts_optimized",
                session_id=session_id,
                metadata={"language": "nl", "source_artifact_id": display.id},
            )
        )
    first, second = optimized
    with services.database.session() as db:
        assert source_signatures(db, first) is None
        stored = source_plan_settings(db, first)
        assert stored == {"_source_content_hash": first.content_hash}
        revision = {"_source_artifact_id": first.id, **stored}
        assert (
            plan_source_compatibility(revision, second, source_signatures(db, second))
            == "incompatible"
        )


def test_plan_source_settings_record_hash_and_signatures(app_case):
    services, session_id = app_case
    artifact = _timed_artifact(
        services, session_id, "translation.srt", cues=[(1000, 3000, "Hello, world.")]
    )
    signatures = _signatures(services, artifact)
    with services.database.session() as db:
        stored = source_plan_settings(db, artifact)
    assert stored == {
        "_source_content_hash": artifact.content_hash,
        "_source_text_signature": signatures["text"],
        "_source_timing_signature": signatures["timing"],
    }


def test_shared_store_records_signatures_for_subtitle_sources(app_case):
    services, session_id = app_case
    artifact = _timed_artifact(
        services,
        session_id,
        "translation.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Second thought.")],
    )
    signatures = _signatures(services, artifact)
    revision_id, _segment_ids = services.workflow_handlers._store_generation_plan(
        session_id,
        [{"text": "Hello, world.", "language": "nl", "node_kind": "subtitle_cue"}],
        settings={"speech_block_max_chars": 350},
        source_artifact_id=artifact.id,
    )
    with services.database.session() as db:
        settings = db.get(m.GenerationPlanRevision, revision_id).settings_json
    assert settings["_source_artifact_id"] == artifact.id
    assert settings["_source_content_hash"] == artifact.content_hash
    assert settings["_source_text_signature"] == signatures["text"]
    assert settings["_source_timing_signature"] == signatures["timing"]


def test_shared_store_leaves_narration_sources_without_signatures(app_case):
    services, session_id = app_case
    with services.database.session() as db:
        record = db.get(m.SessionRecord, session_id)
        directory = services.paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "narration.json"
    path.write_text('[{"text": "A spoken paragraph."}]\n', encoding="utf-8")
    narration = services.artifacts.register(
        path, kind="json", role="prepared_text", session_id=session_id
    )
    revision_id, _segment_ids = services.workflow_handlers._store_generation_plan(
        session_id,
        [{"text": "A spoken paragraph.", "language": "nl"}],
        settings={},
        source_artifact_id=narration.id,
    )
    with services.database.session() as db:
        settings = db.get(m.GenerationPlanRevision, revision_id).settings_json
    assert settings["_source_artifact_id"] == narration.id
    assert "_source_text_signature" not in settings
    assert "_source_timing_signature" not in settings


def _current(artifact_id="artifact-2", content_hash="hash-2"):
    return SimpleNamespace(id=artifact_id, content_hash=content_hash)


def _settings(**values):
    return {
        "_source_artifact_id": "artifact-1",
        "_source_content_hash": "hash-1",
        "_source_text_signature": "text",
        "_source_timing_signature": "timing",
        **values,
    }


def test_same_artifact_and_hash_is_exact():
    assert (
        plan_source_compatibility(
            _settings(),
            _current("artifact-1", "hash-1"),
            {"text": "text", "timing": "timing"},
        )
        == "exact"
    )


def test_same_text_and_timing_in_another_artifact_is_exact():
    assert (
        plan_source_compatibility(
            _settings(), _current(), {"text": "text", "timing": "timing"}
        )
        == "exact"
    )


def test_same_text_with_different_timing_is_timing_only():
    assert (
        plan_source_compatibility(
            _settings(), _current(), {"text": "text", "timing": "retimed"}
        )
        == "timing_only"
    )


def test_old_revision_without_signatures_falls_back_to_identity():
    without_signatures = {
        "_source_artifact_id": "artifact-1",
        "_source_content_hash": "hash-1",
    }
    assert (
        plan_source_compatibility(
            without_signatures, _current("artifact-1", "hash-1"), None
        )
        == "exact"
    )
    assert (
        plan_source_compatibility(
            without_signatures, _current(), {"text": "text", "timing": "timing"}
        )
        == "incompatible"
    )
    assert (
        plan_source_compatibility(
            without_signatures, _current("artifact-1", "changed"), None
        )
        == "incompatible"
    )


def test_revision_without_a_source_artifact_stays_compatible():
    assert plan_source_compatibility({}, _current(), None) == "exact"
    assert (
        plan_source_compatibility(
            {"_source_content_hash": "hash-1"}, _current(), None
        )
        == "exact"
    )


class _PastTheGuard(Exception):
    """Raised where generation would materialize its plan."""


def _start_generation(services, session_id, source, revision_id):
    def materialize(*_args, **_kwargs):
        raise _PastTheGuard

    context = GenerationStartContext(
        database=services.database,
        _resolve_input=lambda _artifact_id: (source, Path("source.srt")),
        _generation_language=lambda *_args: "nl",
        _materialize_subtitle_generation_plan=materialize,
        _store_generation_plan=None,
        run_generation=lambda *_args: {},
        _secret_free_tts_settings=lambda settings: settings,
    )
    run_reviewable_generation(
        context,
        {
            "session_id": session_id,
            "source_artifact_id": source.id,
            "speech_plan_revision_id": revision_id,
            "settings": {},
        },
        lambda *_args, **_kwargs: None,
        Event(),
    )


def test_generation_start_keeps_a_plan_whose_subtitles_were_only_retimed(app_case):
    services, session_id = app_case
    original = _timed_artifact(
        services,
        session_id,
        "translation.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Second thought.")],
    )
    retimed = _timed_artifact(
        services,
        session_id,
        "retimed.srt",
        cues=[(1000, 2920, "Hello, world."), (4000, 5920, "Second thought.")],
    )
    reworded = _timed_artifact(
        services,
        session_id,
        "reworded.srt",
        cues=[(1000, 3000, "Hello, world."), (4000, 6000, "Third thought.")],
    )
    with services.database.immediate_session() as db:
        plan = m.GenerationPlan(session_id=session_id)
        db.add(plan)
        db.flush()
        revision = m.GenerationPlanRevision(
            plan_id=plan.id,
            revision_number=1,
            content_hash="reviewed-plan",
            settings_json={
                "_source_artifact_id": original.id,
                **source_plan_settings(db, db.get(m.Artifact, original.id)),
            },
        )
        db.add(revision)
        db.flush()
        plan.active_revision_id = revision.id
        revision_id = revision.id
    with pytest.raises(_PastTheGuard):
        _start_generation(services, session_id, retimed, revision_id)
    with pytest.raises(RevisionConflict, match="different generation input"):
        _start_generation(services, session_id, reworded, revision_id)


def _prepared_text_artifact(services, session_id: str, name: str, payload: str) -> m.Artifact:
    with services.database.session() as db:
        record = db.get(m.SessionRecord, session_id)
        directory = services.paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = services.artifacts.next_available_path(directory / name)
    path.write_text(payload, encoding="utf-8")
    return services.artifacts.register(
        path, kind="json", role="prepared_text", session_id=session_id
    )


def test_same_session_identical_prepared_text_is_exact_with_or_without_stored_hash(app_case):
    services, session_id = app_case
    payload = '[{"text": "Chapter one. A spoken paragraph."}]\n'
    first = _prepared_text_artifact(services, session_id, "prepared-1.json", payload)
    second = _prepared_text_artifact(services, session_id, "prepared-2.json", payload)
    assert first.id != second.id
    assert first.content_hash == second.content_hash

    with services.database.session() as db:
        live_second = db.get(m.Artifact, second.id)
        assert source_signatures(db, first) is None
        assert source_plan_settings(db, first) == {}
        # Pre-existing revision storing only _source_artifact_id (no _source_content_hash).
        preexisting = {"_source_artifact_id": first.id}
        assert revision_source_compatibility(db, preexisting, live_second) == "exact"
        assert (
            plan_source_compatibility(
                preexisting, live_second, signature_reader(db, live_second)
            )
            == "exact"
        )
        # Revision storing both _source_artifact_id and _source_content_hash.
        with_hash = {
            "_source_artifact_id": first.id,
            "_source_content_hash": first.content_hash,
        }
        assert revision_source_compatibility(db, with_hash, live_second) == "exact"


def test_different_prepared_text_remains_incompatible(app_case):
    services, session_id = app_case
    first = _prepared_text_artifact(
        services, session_id, "prepared-1.json", '[{"text": "First version."}]\n'
    )
    second = _prepared_text_artifact(
        services, session_id, "prepared-2.json", '[{"text": "Changed version."}]\n'
    )
    assert first.content_hash != second.content_hash

    with services.database.session() as db:
        live_second = db.get(m.Artifact, second.id)
        assert (
            revision_source_compatibility(
                db, {"_source_artifact_id": first.id}, live_second
            )
            == "incompatible"
        )
        assert (
            revision_source_compatibility(
                db,
                {
                    "_source_artifact_id": first.id,
                    "_source_content_hash": first.content_hash,
                },
                live_second,
            )
            == "incompatible"
        )


def test_cross_session_or_deleted_prepared_text_with_same_hash_is_incompatible(app_case):
    services, session_id = app_case
    payload = '[{"text": "Shared identical prepared text."}]\n'
    other_session = services.sessions.create(
        "Other session", workflow_kind="audiobook", source_language="en"
    )
    current = _prepared_text_artifact(services, session_id, "current.json", payload)
    foreign = _prepared_text_artifact(services, other_session.id, "foreign.json", payload)
    deleted = _prepared_text_artifact(services, session_id, "deleted.json", payload)
    with services.database.immediate_session() as db:
        db.get(m.Artifact, deleted.id).state = "deleted"
        record = db.get(m.SessionRecord, session_id)
        directory = services.paths.sessions / record.storage_key
    clean_path = directory / "clean.json"
    clean_path.write_text(payload, encoding="utf-8")
    wrong_role = services.artifacts.register(
        clean_path, kind="json", role="clean_text", session_id=session_id
    )

    with services.database.session() as db:
        live_current = db.get(m.Artifact, current.id)
        for stored in (foreign, deleted, wrong_role):
            assert (
                revision_source_compatibility(
                    db, {"_source_artifact_id": stored.id}, live_current
                )
                == "incompatible"
            )
            assert (
                revision_source_compatibility(
                    db,
                    {
                        "_source_artifact_id": stored.id,
                        "_source_content_hash": stored.content_hash,
                    },
                    live_current,
                )
                == "incompatible"
            )


def test_prepared_text_hash_matching_requires_signature_reader():
    current = SimpleNamespace(
        id="prepared-2",
        role="prepared_text",
        state="current",
        content_hash="same-hash",
    )
    revision = {
        "_source_artifact_id": "prepared-1",
        "_source_content_hash": "same-hash",
    }
    assert plan_source_compatibility(revision, current, None) == "incompatible"
    assert plan_source_compatibility(revision, current, lambda: None) == "incompatible"


def test_stale_current_object_diverging_from_live_db_is_incompatible(app_case):
    services, session_id = app_case
    payload = '[{"text": "Live prepared text."}]\n'
    first = _prepared_text_artifact(services, session_id, "p1.json", payload)
    second = _prepared_text_artifact(services, session_id, "p2.json", payload)
    revision = {"_source_artifact_id": first.id}
    with services.database.session() as db:
        live_second = db.get(m.Artifact, second.id)
        reader = signature_reader(db, live_second)
        stale_hash = SimpleNamespace(
            id=second.id,
            role="prepared_text",
            state="current",
            content_hash="stale-hash",
        )
        stale_id = SimpleNamespace(
            id="different-artifact-id",
            role="prepared_text",
            state="current",
            content_hash=second.content_hash,
        )
        assert plan_source_compatibility(revision, stale_hash, reader) == "incompatible"
        assert plan_source_compatibility(revision, stale_id, reader) == "incompatible"


def test_narration_identical_and_changed_prepared_text_agree_across_readers(tmp_path):
    import threading
    from unittest.mock import patch

    from pandrator.web.artifact_selection import choose_artifact
    from pandrator.web.project_readiness import enrich_project_payload
    from pandrator.web.speech_plan_workspace import (
        select_speech_plan,
        speech_plan_status,
    )
    from pandrator.web.workspace_settings import WorkspaceSettingsService

    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    try:
        record = services.sessions.create(
            "Narration prepared text", workflow_kind="audiobook", source_language="en"
        )
        sid = record.id
        upload_path = services.paths.uploads / "book.txt"
        upload_path.write_text(
            "[[Chapter 1]]\n\nThe lantern burned beside the window. Rain tapped on the glass.\n",
            encoding="utf-8",
        )
        uploaded = services.artifacts.register(
            upload_path,
            kind="txt",
            role="upload",
            session_id=sid,
            metadata={"original_filename": "book.txt"},
        )
        asset = services.source_library.ensure_for_artifact(
            uploaded.id, display_name="book.txt", kind="txt"
        )
        services.source_library.attach(sid, asset.id)
        WorkspaceSettingsService(services.database).update(
            sid, "text", 0, {"audiobook_chunking": "manual", "max_sentence_length": 120}
        )

        def _segment(text: str, _options: dict, progress_callback=None):
            return [
                {"original_sentence": line.strip()}
                for line in text.splitlines()
                if line.strip()
            ]

        from sqlalchemy import select

        with patch("pandrator.logic.text_preprocessor.preprocess_text", side_effect=_segment):
            clean1 = services.workflow_handlers.clean_source(
                services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            assert clean1["artifact_id"]
            prep1 = services.workflow_handlers.prepare_text(
                services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
            p1_id = prep1["artifact_id"]
            with services.database.session() as db:
                rev1_id = db.scalar(
                    select(m.GenerationPlan.active_revision_id).where(
                        m.GenerationPlan.session_id == sid
                    )
                )

            # Re-run Clean source and Segment narration with unchanged text -> new P2, identical hash.
            clean2 = services.workflow_handlers.clean_source(
                services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            assert clean2["artifact_id"] != clean1["artifact_id"]
            prep2 = services.workflow_handlers.prepare_text(
                services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
            p2_id = prep2["artifact_id"]
            with services.database.session() as db:
                rev2_id = db.scalar(
                    select(m.GenerationPlan.active_revision_id).where(
                        m.GenerationPlan.session_id == sid
                    )
                )

        assert p1_id != p2_id
        with services.database.session() as db:
            p1 = db.get(m.Artifact, p1_id)
            p2 = db.get(m.Artifact, p2_id)
            assert p1.content_hash == p2.content_hash
            p2_hash = p2.content_hash
            rev1_settings = db.get(m.GenerationPlanRevision, rev1_id).settings_json
            assert rev1_settings["_source_artifact_id"] == p1_id
            assert "_source_content_hash" not in rev1_settings
            project_id = db.get(m.SessionRecord, sid).project_id

        # Select rev1 while P2 remains the current selected prepared_text input.
        with services.database.immediate_session() as db:
            select_speech_plan(
                db, sid, revision_id=rev1_id, expected_plan_revision_id=rev2_id
            )

        # Seed reusable takes on rev1 so reuse counts and downstream readers can be verified.
        from pandrator.web.generation_audio_identity import IDENTITY_KEY

        start_prep = services.generation.prepare_start(
            sid, speech_plan_revision_id=rev1_id, retain_speech_inputs=False
        )
        identities = start_prep["frozen_snapshot"]["generation_audio_identities"]
        with services.database.session() as db:
            rec = db.get(m.SessionRecord, sid)
            session_dir = services.paths.sessions / rec.storage_key
            block_ids = list(
                db.scalars(
                    select(m.GenerationSegment.id)
                    .where(
                        m.GenerationSegment.plan_revision_id == rev1_id,
                        m.GenerationSegment.removed.is_(False),
                    )
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
        session_dir.mkdir(parents=True, exist_ok=True)
        for seg_id in block_ids:
            take_path = session_dir / f"take-{seg_id}.wav"
            take_path.write_bytes(b"RIFF" + b"\x00" * 40)
            take_art = services.artifacts.register(
                take_path,
                kind="audio",
                role="audio_take",
                session_id=sid,
                metadata={IDENTITY_KEY: identities[seg_id]},
            )
            with services.database.immediate_session() as db:
                db.get(m.GenerationSegment, (rev1_id, seg_id)).status = "completed"
                db.add(
                    m.AudioTake(
                        generation_segment_id=seg_id,
                        artifact_id=take_art.id,
                        kind="tts",
                        status="completed",
                        is_active=True,
                    )
                )

        # 1. speech_plan_status agrees on exact, no warning, can_generate True, and full reuse.
        status = speech_plan_status(services, sid)
        assert status["selected_revision_id"] == rev1_id
        assert status["current_input"]["artifact_id"] == p2_id
        assert status["source_compatibility"] == "exact"
        assert status["warning"] is None
        assert status["can_generate"] is True
        rev1_item = next(item for item in status["items"] if item["id"] == rev1_id)
        assert rev1_item["compatible"] is True
        assert rev1_item["source_compatibility"] == "exact"
        assert rev1_item["reusable_segment_count"] == len(block_ids)
        assert rev1_item["stale_segment_count"] == 0

        # 2. project_readiness agrees.
        project_stub = {
            "project": {
                "id": project_id,
                "source_session_id": sid,
                "checkpoint_artifact_id": p2_id,
                "source_content_hash": p2_hash,
                "source_language": "en",
                "source_media_edit_revision_id": None,
                "source_media_edit_content_hash": None,
                "branches": [
                    {
                        "id": sid,
                        "session_id": sid,
                        "workflow_kind": "audiobook",
                        "source_checkpoint_artifact_id": p2_id,
                        "target_language": "en",
                    }
                ],
            }
        }
        payload = enrich_project_payload(services, project_stub)
        speech_readiness = payload["project"]["branches"][0]["readiness"]["speech_plan"]
        assert speech_readiness["source_compatibility"] == "exact"
        assert speech_readiness["can_generate"] is True
        assert speech_readiness["status"] != "stale"
        assert speech_readiness["reasons"] == []

        # 3. workflow_generation_preflight agrees (does not refuse compatibility).
        with services.database.session() as db:
            services.workflows.validate_generation_language_payload(
                db,
                {
                    "session_id": sid,
                    "target_stage": "generate_audio",
                    "source_artifact_id": p2_id,
                    "speech_plan_revision_id": rev1_id,
                    "_tts_language_preflight_input_selected": True,
                    "settings": {},
                },
            )

        # 4. workflow_generation_start agrees (reaches materialize past the compatibility guard).
        with services.database.session() as db:
            p2_obj = db.get(m.Artifact, p2_id)
            db.expunge(p2_obj)
        with pytest.raises(_PastTheGuard):
            _start_generation(services, sid, p2_obj, rev1_id)

        # 5. workflow_generation_binding.refresh_generation_plan and generation.prepare_start agree on P2.
        resolved_snapshot, _ = WorkspaceSettingsService(services.database).resolve(sid)
        services.workflow_handlers.refresh_generation_plan(sid, dict(resolved_snapshot))
        unpinned_prep = services.generation.prepare_start(sid, retain_speech_inputs=False)
        assert unpinned_prep["frozen_snapshot"]["speech_plan_revision_id"] == rev1_id

        # 6. project_operations._generation_capture agrees on exact for P2.
        from pandrator.web.project_operations import (
            TranslationProjectOperationService,
        )
        from pandrator.web.speech_plan_workspace import review_speech_plan

        ops = TranslationProjectOperationService(services)

        # Now select a different prepared_text P3 (changed text) while rev1 is unreviewed:
        # unpinned prepare_start and refresh_generation_plan both refuse.
        p3 = _prepared_text_artifact(
            services,
            sid,
            "prepared-changed.json",
            '[{"text": "A completely different chapter and paragraph."}]\n',
        )
        with services.database.immediate_session() as db:
            choose_artifact(db, sid, "prepare_text", p3.id)

        with pytest.raises(RevisionConflict, match="differs from the speech plan"):
            services.workflow_handlers.refresh_generation_plan(
                sid, dict(resolved_snapshot)
            )
        with pytest.raises(RevisionConflict, match="differs from the speech plan"):
            services.generation.prepare_start(sid, retain_speech_inputs=False)

        # Switch back to P2, review rev1, verify _generation_capture agrees on exact for P2, then refuses P3.
        with services.database.immediate_session() as db:
            choose_artifact(db, sid, "prepare_text", p2_id)
            review_speech_plan(
                db,
                sid,
                revision_id=rev1_id,
                content_signature=status["content_signature"],
            )
        with patch.object(ops, "_authorize", return_value=None):
            _captured_prep, captured_meta = ops._generation_capture(
                project_id, None, {"session_id": sid}
            )
        assert captured_meta["source_compatibility"] == "exact"

        with services.database.immediate_session() as db:
            choose_artifact(db, sid, "prepare_text", p3.id)

        changed_status = speech_plan_status(services, sid)
        assert changed_status["current_input"]["artifact_id"] == p3.id
        assert changed_status["source_compatibility"] == "incompatible"
        assert (
            changed_status["warning"]
            == "This plan was prepared from a different text version. Select matching text or prepare a new plan."
        )
        assert changed_status["can_generate"] is False
        changed_rev1_item = next(
            item for item in changed_status["items"] if item["id"] == rev1_id
        )
        assert changed_rev1_item["compatible"] is False
        assert changed_rev1_item["source_compatibility"] == "incompatible"

        changed_payload = enrich_project_payload(services, project_stub)
        changed_readiness = changed_payload["project"]["branches"][0]["readiness"]["speech_plan"]
        assert changed_readiness["source_compatibility"] == "incompatible"
        assert changed_readiness["status"] == "stale"
        assert changed_readiness["can_generate"] is False

        with services.database.session() as db:
            with pytest.raises(ValueError, match="different generation input"):
                services.workflows.validate_generation_language_payload(
                    db,
                    {
                        "session_id": sid,
                        "target_stage": "generate_audio",
                        "source_artifact_id": p3.id,
                        "speech_plan_revision_id": rev1_id,
                        "_tts_language_preflight_input_selected": True,
                        "settings": {},
                    },
                )

        with services.database.session() as db:
            p3_obj = db.get(m.Artifact, p3.id)
            db.expunge(p3_obj)
        with pytest.raises(RevisionConflict, match="different generation input"):
            _start_generation(services, sid, p3_obj, rev1_id)

        with patch.object(ops, "_authorize", return_value=None):
            with pytest.raises(RevisionConflict, match="different text version"):
                ops._generation_capture(project_id, None, {"session_id": sid})
    finally:
        services.database.dispose()


def test_audio_reuse_and_audiobook_preparation_accept_identical_prepared_text(tmp_path):
    import threading
    from unittest.mock import patch

    from sqlalchemy import select

    from pandrator.web.artifact_selection import choose_artifact
    from pandrator.web.audiobook_generation_preparation import (
        prepare_audiobook_generation,
    )
    from pandrator.web.speech_plan_audio_reuse import inherit_rebuilt_plan_audio
    from pandrator.web.speech_plan_workspace import select_speech_plan
    from pandrator.web.workspace_settings import WorkspaceSettingsService

    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    try:
        record = services.sessions.create(
            "Reuse and prep", workflow_kind="audiobook", source_language="en"
        )
        sid = record.id
        upload_path = services.paths.uploads / "book.txt"
        upload_path.write_text(
            "[[Chapter 1]]\n\nThe lantern burned beside the window. Rain tapped on the glass.\n",
            encoding="utf-8",
        )
        uploaded = services.artifacts.register(
            upload_path,
            kind="txt",
            role="upload",
            session_id=sid,
            metadata={"original_filename": "book.txt"},
        )
        asset = services.source_library.ensure_for_artifact(
            uploaded.id, display_name="book.txt", kind="txt"
        )
        services.source_library.attach(sid, asset.id)
        settings_svc = WorkspaceSettingsService(services.database)
        text_rev = settings_svc.update(
            sid, "text", 0, {"audiobook_chunking": "manual", "max_sentence_length": 120}
        )["revision"]

        def _segment(text: str, _options: dict, progress_callback=None):
            return [
                {"original_sentence": line.strip()}
                for line in text.splitlines()
                if line.strip()
            ]

        with patch("pandrator.logic.text_preprocessor.preprocess_text", side_effect=_segment):
            services.workflow_handlers.clean_source(
                services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            prep1 = services.workflow_handlers.prepare_text(
                services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
            p1_id = prep1["artifact_id"]
            with services.database.session() as db:
                rev1_id = db.scalar(
                    select(m.GenerationPlan.active_revision_id).where(
                        m.GenerationPlan.session_id == sid
                    )
                )
            services.workflow_handlers.clean_source(
                services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            prep2 = services.workflow_handlers.prepare_text(
                services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
            p2_id = prep2["artifact_id"]
            with services.database.session() as db:
                rev2_id = db.scalar(
                    select(m.GenerationPlan.active_revision_id).where(
                        m.GenerationPlan.session_id == sid
                    )
                )

        assert p1_id != p2_id
        # 1. Exercise inherit_rebuilt_plan_audio across rev1 (P1) -> rebuilt rev_same (P2) vs rev_diff (P3).
        from pandrator.web.generation_audio_identity import (
            IDENTITY_KEY,
            AudioIdentityContext,
        )

        with services.database.immediate_session() as db:
            select_speech_plan(
                db, sid, revision_id=rev1_id, expected_plan_revision_id=rev2_id
            )
            snapshot, _ = settings_svc.resolve_in_session(db, sid)
            audio_ctx = AudioIdentityContext(db, snapshot)
            rec = db.get(m.SessionRecord, sid)
            session_dir = services.paths.sessions / rec.storage_key
            rev1_segments = list(
                db.scalars(
                    select(m.GenerationSegment)
                    .where(
                        m.GenerationSegment.plan_revision_id == rev1_id,
                        m.GenerationSegment.removed.is_(False),
                    )
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
            rev1_specs = []
            for idx, seg in enumerate(rev1_segments):
                refs = list(seg.source_segment_ids_json or [f"unit-{idx}"])
                if not seg.source_segment_ids_json:
                    seg.source_segment_ids_json = refs
                rev1_specs.append(
                    (
                        seg.id,
                        seg.optimized_text or seg.text,
                        seg.node_kind,
                        refs,
                        audio_ctx.for_segment(seg),
                    )
                )
        session_dir.mkdir(parents=True, exist_ok=True)
        for seg_id, spoken, _kind, _refs, identity in rev1_specs:
            take_path = session_dir / f"reuse-take-{seg_id}.wav"
            take_path.write_bytes(b"RIFF" + b"\x00" * 40)
            take_art = services.artifacts.register(
                take_path,
                kind="audio",
                role="audio_take",
                session_id=sid,
                metadata={"synthesized_text": spoken, IDENTITY_KEY: identity},
            )
            with services.database.immediate_session() as db:
                db.get(m.GenerationSegment, (rev1_id, seg_id)).status = "completed"
                db.add(
                    m.AudioTake(
                        generation_segment_id=seg_id,
                        artifact_id=take_art.id,
                        kind="tts",
                        status="completed",
                        is_active=True,
                    )
                )

        p3 = _prepared_text_artifact(
            services,
            sid,
            "prepared-different.json",
            '[{"text": "Different book text entirely."}]\n',
        )

        def _store_fresh_revision(source_art_id: str, number: int) -> str:
            with services.database.immediate_session() as db:
                plan = db.scalar(
                    select(m.GenerationPlan).where(m.GenerationPlan.session_id == sid)
                )
                rev = m.GenerationPlanRevision(
                    plan_id=plan.id,
                    parent_revision_id=rev1_id,
                    revision_number=number,
                    content_hash=f"fresh-{number}",
                    settings_json={"_source_artifact_id": source_art_id},
                )
                db.add(rev)
                db.flush()
                for ordinal, (_old_id, spoken, node_kind, refs, _id) in enumerate(
                    rev1_specs
                ):
                    db.add(
                        m.GenerationSegment(
                            plan_revision_id=rev.id,
                            ordinal=ordinal,
                            source_segment_ids_json=list(refs),
                            node_kind=node_kind,
                            text=spoken,
                            status="ready",
                        )
                    )
                db.flush()
                return rev.id

        rev_same_id = _store_fresh_revision(p2_id, 10)
        rev_diff_id = _store_fresh_revision(p3.id, 11)
        with services.database.immediate_session() as db:
            plan = db.scalar(
                select(m.GenerationPlan).where(m.GenerationPlan.session_id == sid)
            )
            resolved_snap, _ = settings_svc.resolve_in_session(db, sid)
            plan.active_revision_id = rev_same_id
            db.flush()
            inherited_same = inherit_rebuilt_plan_audio(
                db, rev1_id, rev_same_id, resolved_snap
            )
            plan.active_revision_id = rev_diff_id
            db.flush()
            inherited_diff = inherit_rebuilt_plan_audio(
                db, rev1_id, rev_diff_id, resolved_snap
            )
            plan.active_revision_id = rev1_id
            db.flush()
        assert inherited_same["reused_audio_count"] == len(rev1_specs), inherited_same
        assert inherited_diff["reused_audio_count"] == 0, inherited_diff
        assert (
            inherited_diff["reason_counts"].get("source_document_changed")
            == len(rev1_specs)
        ), inherited_diff

        # 2. Exercise prepare_audiobook_generation with rev1 (P1) selected, budget changed, while P2 is selected.
        with services.database.immediate_session() as db:
            choose_artifact(db, sid, "prepare_text", p2_id)
        settings_svc.update(
            sid, "text", text_rev, {"audiobook_chunking": "manual", "max_sentence_length": 80}
        )
        queued = prepare_audiobook_generation(
            services, sid, speech_plan_revision_id=rev1_id
        )
        assert queued["status"] == "queued", queued

        # Cancel queued job, then select differing P3 -> prepare_audiobook_generation preserves rev1.
        with services.database.immediate_session() as db:
            job = db.get(m.Job, queued["job_id"])
            if job is not None:
                job.status = "canceled"
            choose_artifact(db, sid, "prepare_text", p3.id)
        preserved = prepare_audiobook_generation(
            services, sid, speech_plan_revision_id=rev1_id
        )
        assert preserved["status"] == "preserved", preserved
        assert "differs from this plan's prepared text" in preserved["message"]
    finally:
        services.database.dispose()


def test_document_backed_narration_revisions_reuse_takes_for_same_prepared_text_hash(
    tmp_path,
):
    from sqlalchemy import select

    from pandrator.web.generation_audio_identity import IDENTITY_KEY, AudioIdentityContext
    from pandrator.web.speech_plan_audio_reuse import inherit_rebuilt_plan_audio
    from pandrator.web.workspace_settings import WorkspaceSettingsService

    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    try:
        record = services.sessions.create(
            "Doc narration reuse", workflow_kind="audiobook", source_language="en"
        )
        other_record = services.sessions.create(
            "Other session", workflow_kind="audiobook", source_language="en"
        )
        sid = record.id
        other_sid = other_record.id
        same_body = '[{"text": "The lantern burned beside the window."}]\n'
        p1 = _prepared_text_artifact(services, sid, "p1.json", same_body)
        p2 = _prepared_text_artifact(services, sid, "p2.json", same_body)
        p_diff = _prepared_text_artifact(
            services, sid, "p-diff.json", '[{"text": "Different book entirely."}]\n'
        )
        p_foreign = _prepared_text_artifact(services, other_sid, "p-foreign.json", same_body)
        p_foreign_2 = _prepared_text_artifact(
            services, other_sid, "p-foreign-2.json", same_body
        )
        assert p1.id != p2.id and p1.content_hash == p2.content_hash
        assert p_foreign.id != p_foreign_2.id and p_foreign.content_hash == p_foreign_2.content_hash

        def _make_doc_rev(db, session_id: str, content_hash: str) -> str:
            doc = m.Document(session_id=session_id, stage="prepared_text", language="en")
            db.add(doc)
            db.flush()
            doc_rev = m.DocumentRevision(
                document_id=doc.id, revision_number=1, content_hash=content_hash
            )
            db.add(doc_rev)
            db.flush()
            doc.active_revision_id = doc_rev.id
            db.add(
                m.Segment(
                    revision_id=doc_rev.id,
                    ordinal=0,
                    node_kind="narration",
                    text="The lantern burned beside the window.",
                )
            )
            db.flush()
            return doc_rev.id

        settings_svc = WorkspaceSettingsService(services.database)
        with services.database.immediate_session() as db:
            plan = m.GenerationPlan(session_id=sid)
            db.add(plan)
            db.flush()
            doc_rev_1 = _make_doc_rev(db, sid, p1.content_hash)
            rev1 = m.GenerationPlanRevision(
                plan_id=plan.id,
                source_revision_id=doc_rev_1,
                revision_number=1,
                content_hash="rev-1",
                settings_json={"_source_artifact_id": p1.id},
            )
            db.add(rev1)
            db.flush()
            seg1 = m.GenerationSegment(
                plan_revision_id=rev1.id,
                ordinal=0,
                source_segment_ids_json=[1],
                node_kind="narration",
                text="The lantern burned beside the window.",
                status="completed",
            )
            db.add(seg1)
            db.flush()
            plan.active_revision_id = rev1.id
            snapshot, _ = settings_svc.resolve_in_session(db, sid)
            identity = AudioIdentityContext(db, snapshot).for_segment(seg1)
            rec = db.get(m.SessionRecord, sid)
            session_dir = services.paths.sessions / rec.storage_key
            rev1_id = rev1.id
            seg1_id = seg1.id
            plan_id = plan.id

        session_dir.mkdir(parents=True, exist_ok=True)
        take_path = session_dir / "doc-narration-take.wav"
        take_path.write_bytes(b"RIFF" + b"\x00" * 40)
        take_art = services.artifacts.register(
            take_path,
            kind="audio",
            role="audio_take",
            session_id=sid,
            metadata={
                "synthesized_text": "The lantern burned beside the window.",
                IDENTITY_KEY: identity,
            },
        )
        with services.database.immediate_session() as db:
            db.add(
                m.AudioTake(
                    generation_segment_id=seg1_id,
                    artifact_id=take_art.id,
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )

        def _run_inherit(
            target_settings: dict,
            *,
            rev_num: int,
            parent_settings_override: dict | None = None,
            content_hash: str = p2.content_hash,
        ) -> dict:
            with services.database.immediate_session() as db:
                parent_rev = db.get(m.GenerationPlanRevision, rev1_id)
                original_parent_settings = dict(parent_rev.settings_json or {})
                if parent_settings_override is not None:
                    parent_rev.settings_json = parent_settings_override
                    db.flush()
                try:
                    doc_rev_target = _make_doc_rev(db, sid, content_hash)
                    target_rev = m.GenerationPlanRevision(
                        plan_id=plan_id,
                        parent_revision_id=rev1_id,
                        source_revision_id=doc_rev_target,
                        revision_number=rev_num,
                        content_hash=f"rev-{rev_num}",
                        settings_json=target_settings,
                    )
                    db.add(target_rev)
                    db.flush()
                    db.add(
                        m.GenerationSegment(
                            plan_revision_id=target_rev.id,
                            ordinal=0,
                            source_segment_ids_json=[1],
                            node_kind="narration",
                            text="The lantern burned beside the window.",
                            status="ready",
                        )
                    )
                    db.flush()
                    plan_row = db.scalar(
                        select(m.GenerationPlan).where(m.GenerationPlan.id == plan_id)
                    )
                    plan_row.active_revision_id = target_rev.id
                    db.flush()
                    snap, _ = settings_svc.resolve_in_session(db, sid)
                    receipt = inherit_rebuilt_plan_audio(db, rev1_id, target_rev.id, snap)
                    plan_row.active_revision_id = rev1_id
                    db.flush()
                    return receipt
                finally:
                    parent_rev.settings_json = original_parent_settings
                    db.flush()

        # 1. Distinct Document IDs + identical same-session prepared_text hash -> reuses take.
        reused = _run_inherit({"_source_artifact_id": p2.id}, rev_num=2)
        assert reused["reused_audio_count"] == 1, reused

        # 2. Differing prepared_text hash -> source_document_changed.
        differing = _run_inherit(
            {"_source_artifact_id": p_diff.id}, rev_num=3, content_hash=p_diff.content_hash
        )
        assert differing["reused_audio_count"] == 0, differing
        assert differing["reason_counts"].get("source_document_changed") == 1, differing

        # 3. Legacy empty ancestor source -> source_document_changed (never falsely bridged).
        legacy = _run_inherit(
            {"_source_artifact_id": p2.id}, rev_num=4, parent_settings_override={}
        )
        assert legacy["reused_audio_count"] == 0, legacy
        assert legacy["reason_counts"].get("source_document_changed") == 1, legacy

        # 4. Cross-session prepared_text artifacts -> source_document_changed,
        # including when BOTH ancestor and target reference foreign session artifacts
        # (both Document-backed and non-Document-backed).
        cross = _run_inherit({"_source_artifact_id": p_foreign.id}, rev_num=5)
        assert cross["reused_audio_count"] == 0, cross
        assert cross["reason_counts"].get("source_document_changed") == 1, cross

        cross_doc_both_foreign = _run_inherit(
            {"_source_artifact_id": p_foreign_2.id},
            rev_num=6,
            parent_settings_override={"_source_artifact_id": p_foreign.id},
        )
        assert cross_doc_both_foreign["reused_audio_count"] == 0, cross_doc_both_foreign
        assert (
            cross_doc_both_foreign["reason_counts"].get("source_document_changed") == 1
        ), cross_doc_both_foreign

        # 5. Non-Document-backed (source_revision_id=None) where both ancestor and target
        # reference foreign session prepared_text artifacts with identical content hash.
        with services.database.immediate_session() as db:
            nar_parent = m.GenerationPlanRevision(
                plan_id=plan_id,
                source_revision_id=None,
                revision_number=7,
                content_hash="rev-7",
                settings_json={"_source_artifact_id": p_foreign.id},
            )
            db.add(nar_parent)
            db.flush()
            nar_seg = m.GenerationSegment(
                plan_revision_id=nar_parent.id,
                ordinal=0,
                source_segment_ids_json=["unit-0"],
                node_kind="narration",
                text="The lantern burned beside the window.",
                status="completed",
            )
            db.add(nar_seg)
            db.flush()
            db.add(
                m.AudioTake(
                    generation_segment_id=nar_seg.id,
                    artifact_id=take_art.id,
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )
            nar_target = m.GenerationPlanRevision(
                plan_id=plan_id,
                parent_revision_id=nar_parent.id,
                source_revision_id=None,
                revision_number=8,
                content_hash="rev-8",
                settings_json={"_source_artifact_id": p_foreign_2.id},
            )
            db.add(nar_target)
            db.flush()
            db.add(
                m.GenerationSegment(
                    plan_revision_id=nar_target.id,
                    ordinal=0,
                    source_segment_ids_json=["unit-0"],
                    node_kind="narration",
                    text="The lantern burned beside the window.",
                    status="ready",
                )
            )
            db.flush()
            plan_row = db.scalar(
                select(m.GenerationPlan).where(m.GenerationPlan.id == plan_id)
            )
            plan_row.active_revision_id = nar_target.id
            db.flush()
            snap, _ = settings_svc.resolve_in_session(db, sid)
            cross_non_doc_both_foreign = inherit_rebuilt_plan_audio(
                db, nar_parent.id, nar_target.id, snap
            )
            plan_row.active_revision_id = rev1_id
            db.flush()
        assert (
            cross_non_doc_both_foreign["reused_audio_count"] == 0
        ), cross_non_doc_both_foreign
        assert (
            cross_non_doc_both_foreign["reason_counts"].get("source_document_changed")
            == 1
        ), cross_non_doc_both_foreign

        # 6. Additional negative guards: deleted target artifact, wrong role (clean_text),
        # mismatched target _source_content_hash, and same-ID foreign artifact in _source_document.
        p_deleted = _prepared_text_artifact(services, sid, "p-deleted.json", same_body)
        with services.database.immediate_session() as db:
            db.get(m.Artifact, p_deleted.id).state = "deleted"
        deleted_doc = _run_inherit({"_source_artifact_id": p_deleted.id}, rev_num=9)
        assert deleted_doc["reused_audio_count"] == 0, deleted_doc
        assert deleted_doc["reason_counts"].get("source_document_changed") == 1, deleted_doc

        with services.database.session() as db:
            rec = db.get(m.SessionRecord, sid)
            sdir = services.paths.sessions / rec.storage_key
        wrong_role_path = sdir / "clean-same-body.json"
        wrong_role_path.write_text(same_body, encoding="utf-8")
        p_wrong_role = services.artifacts.register(
            wrong_role_path, kind="json", role="clean_text", session_id=sid
        )
        wrong_role_doc = _run_inherit({"_source_artifact_id": p_wrong_role.id}, rev_num=10)
        assert wrong_role_doc["reused_audio_count"] == 0, wrong_role_doc
        assert (
            wrong_role_doc["reason_counts"].get("source_document_changed") == 1
        ), wrong_role_doc

        # Mismatched _source_content_hash on non-Document-backed target revision is rejected.
        def _run_non_doc(parent_settings: dict, target_settings: dict, base_num: int) -> dict:
            with services.database.immediate_session() as db:
                np = m.GenerationPlanRevision(
                    plan_id=plan_id,
                    source_revision_id=None,
                    revision_number=base_num,
                    content_hash=f"rev-{base_num}",
                    settings_json=parent_settings,
                )
                db.add(np)
                db.flush()
                ns = m.GenerationSegment(
                    plan_revision_id=np.id,
                    ordinal=0,
                    source_segment_ids_json=["unit-0"],
                    node_kind="narration",
                    text="The lantern burned beside the window.",
                    status="completed",
                )
                db.add(ns)
                db.flush()
                db.add(
                    m.AudioTake(
                        generation_segment_id=ns.id,
                        artifact_id=take_art.id,
                        kind="tts",
                        status="completed",
                        is_active=True,
                    )
                )
                nt = m.GenerationPlanRevision(
                    plan_id=plan_id,
                    parent_revision_id=np.id,
                    source_revision_id=None,
                    revision_number=base_num + 1,
                    content_hash=f"rev-{base_num + 1}",
                    settings_json=target_settings,
                )
                db.add(nt)
                db.flush()
                db.add(
                    m.GenerationSegment(
                        plan_revision_id=nt.id,
                        ordinal=0,
                        source_segment_ids_json=["unit-0"],
                        node_kind="narration",
                        text="The lantern burned beside the window.",
                        status="ready",
                    )
                )
                db.flush()
                plan_row = db.scalar(
                    select(m.GenerationPlan).where(m.GenerationPlan.id == plan_id)
                )
                plan_row.active_revision_id = nt.id
                db.flush()
                snap, _ = settings_svc.resolve_in_session(db, sid)
                receipt = inherit_rebuilt_plan_audio(db, np.id, nt.id, snap)
                plan_row.active_revision_id = rev1_id
                db.flush()
                return receipt

        bad_target_hash = _run_non_doc(
            {"_source_artifact_id": p1.id},
            {"_source_artifact_id": p2.id, "_source_content_hash": "stale-hash"},
            base_num=11,
        )
        assert bad_target_hash["reused_audio_count"] == 0, bad_target_hash
        assert (
            bad_target_hash["reason_counts"].get("source_document_changed") == 1
        ), bad_target_hash

        same_id_foreign = _run_non_doc(
            {"_source_artifact_id": p_foreign.id},
            {"_source_artifact_id": p_foreign.id},
            base_num=13,
        )
        assert same_id_foreign["reused_audio_count"] == 0, same_id_foreign
        assert (
            same_id_foreign["reason_counts"].get("source_document_changed") == 1
        ), same_id_foreign
    finally:
        services.database.dispose()


def test_validate_automatic_narration_refresh_rejects_mismatched_guard_and_soft_deleted_selected_prepared(
    tmp_path,
):
    import threading
    from copy import deepcopy
    from unittest.mock import patch

    from sqlalchemy import select

    from pandrator.web.artifact_selection import choose_artifact
    from pandrator.web.audiobook_generation_preparation import (
        GUARD_KEY,
        preparation_guard,
        prepare_audiobook_generation,
        validate_automatic_narration_refresh,
    )
    from pandrator.web.speech_plan_workspace import select_speech_plan
    from pandrator.web.workspace_settings import WorkspaceSettingsService

    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    try:
        record = services.sessions.create(
            "Refresh guard validation", workflow_kind="audiobook", source_language="en"
        )
        sid = record.id
        upload_path = services.paths.uploads / "guard-book.txt"
        upload_path.write_text(
            "[[Chapter 1]]\n\nThe lantern burned beside the window.\n",
            encoding="utf-8",
        )
        uploaded = services.artifacts.register(
            upload_path,
            kind="txt",
            role="upload",
            session_id=sid,
            metadata={"original_filename": "guard-book.txt"},
        )
        asset = services.source_library.ensure_for_artifact(
            uploaded.id, display_name="guard-book.txt", kind="txt"
        )
        services.source_library.attach(sid, asset.id)
        settings_svc = WorkspaceSettingsService(services.database)
        text_rev = settings_svc.update(
            sid, "text", 0, {"audiobook_chunking": "manual", "max_sentence_length": 120}
        )["revision"]

        def _segment(text: str, _options: dict, progress_callback=None):
            return [
                {"original_sentence": line.strip()}
                for line in text.splitlines()
                if line.strip()
            ]

        with patch("pandrator.logic.text_preprocessor.preprocess_text", side_effect=_segment):
            services.workflow_handlers.clean_source(
                services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            prep1 = services.workflow_handlers.prepare_text(
                services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
            p1_id = prep1["artifact_id"]
            with services.database.session() as db:
                rev1_id = db.scalar(
                    select(m.GenerationPlan.active_revision_id).where(
                        m.GenerationPlan.session_id == sid
                    )
                )
            services.workflow_handlers.clean_source(
                services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            prep2 = services.workflow_handlers.prepare_text(
                services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
            p2_id = prep2["artifact_id"]
            with services.database.session() as db:
                rev2_id = db.scalar(
                    select(m.GenerationPlan.active_revision_id).where(
                        m.GenerationPlan.session_id == sid
                    )
                )

        assert p1_id != p2_id
        with services.database.immediate_session() as db:
            select_speech_plan(
                db, sid, revision_id=rev1_id, expected_plan_revision_id=rev2_id
            )
            choose_artifact(db, sid, "prepare_text", p2_id)
        settings_svc.update(
            sid, "text", text_rev, {"audiobook_chunking": "manual", "max_sentence_length": 80}
        )
        queued = prepare_audiobook_generation(
            services, sid, speech_plan_revision_id=rev1_id
        )
        assert queued["status"] == "queued", queued
        with services.database.session() as db:
            job = db.get(m.Job, queued["job_id"])
            assert job is not None
            base_payload = deepcopy(job.payload_json)
            assert base_payload[GUARD_KEY]["prepared_artifact_id"] == p1_id
            assert base_payload[GUARD_KEY]["selected_prepared_artifact_id"] == p2_id
            # Baseline: valid guard passes cleanly.
            validate_automatic_narration_refresh(db, sid, base_payload, settings_svc)

        # 1. Mismatched preparation_guard is rejected.
        bad_guard_payload = deepcopy(base_payload)
        bad_guard_payload[GUARD_KEY]["preparation_guard"] = "stale-guard-digest"
        with services.database.session() as db:
            with pytest.raises(
                RevisionConflict,
                match="The selected speech plan, text, or settings changed during narration preparation.",
            ):
                validate_automatic_narration_refresh(
                    db, sid, bad_guard_payload, settings_svc
                )

        # 2. Isolate lines 160-177: soft-delete selected_prepared_artifact_id (p2)
        # while refreshing preparation_guard so line 147 passes and line 165 rejects.
        with services.database.immediate_session() as db:
            db.get(m.Artifact, p2_id).state = "deleted"
        with services.database.session() as db:
            refreshed_payload = deepcopy(base_payload)
            refreshed_payload[GUARD_KEY]["preparation_guard"] = preparation_guard(db, sid)
            with pytest.raises(
                RevisionConflict,
                match="The source text changed during narration preparation.",
            ):
                validate_automatic_narration_refresh(
                    db, sid, refreshed_payload, settings_svc
                )
    finally:
        services.database.dispose()
