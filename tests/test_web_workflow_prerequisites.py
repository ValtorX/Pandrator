"""Persisted prerequisite decisions and CLI queueing without an execution graph."""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.pool import Pool

from pandrator.runtime import DataPaths
from pandrator.web import cli
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.credentials import database_reference
from pandrator.web.database import SCHEMA_HEAD, Database
from pandrator.web.legacy_migration import GENERATION_PROMOTION_VERSION
from pandrator.web.models import (
    Artifact,
    ArtifactEdge,
    Job,
    OutcomePlan,
    Provider,
    ProviderModel,
    SessionRecord,
    SessionSetting,
    SessionSource,
    SessionStageSelection,
    SourceAsset,
    StoredCredential,
)
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.projects.identity import create_session_project
from pandrator.web.settings_policy import adapt_runtime_settings
from pandrator.web.workflow_handlers import WorkflowHandlers
from pandrator.web.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root

FINGERPRINT = {
    "backend": "llm",
    "target_language": "pl",
    "model": "openai/fixture-model",
    "instructions": "",
}
EXECUTION_CONSTRUCTORS = (
    "pandrator.web.workflow_handlers.ArtifactService",
    "pandrator.web.media_edit.MediaEditService",
    "pandrator.web.tts_providers.TtsProviderRegistry",
    "pandrator.web.workflow_handlers.JobQueue",
    "pandrator.web.quick_transcription.QuickTranscriptionService",
    "pandrator.web.subtitle_evidence.SubtitleEvidenceService",
    "pandrator.web.job_handler_domains.build_workflow_handler_registry",
)


@dataclass
class Graph:
    database: Database
    paths: DataPaths
    connection: sqlite3.Connection
    pool: Pool

    @contextmanager
    def unmodified(self) -> Iterator[None]:
        rows = list(self.connection.iterdump())
        directories = sorted(
            str(p.relative_to(self.paths.root)) for p in self.paths.root.rglob("*") if p.is_dir()
        )
        try:
            yield
        finally:
            assert list(self.connection.iterdump()) == rows
            assert (
                sorted(
                    str(p.relative_to(self.paths.root))
                    for p in self.paths.root.rglob("*")
                    if p.is_dir()
                )
                == directories
            )
            assert self.connection.execute("SELECT 1").fetchone() == (1,)
            assert self.database.engine.pool is self.pool


def artifact(
    session,
    identifier: str,
    role: str,
    *,
    session_id: str = "voice",
    metadata: dict[str, Any] | None = None,
) -> Artifact:
    ownership = resolve_artifact_ownership(session, session_id=session_id)
    return Artifact(
        id=identifier,
        session_id=session_id,
        workspace_id=ownership.workspace_id,
        project_id=ownership.project_id,
        kind="srt",
        role=role,
        relative_path=f"uploads/{identifier}.srt",
        content_hash="same-content",
        metadata_json=metadata or {},
    )


@pytest.fixture
def graph(tmp_path: Path) -> Iterator[Graph]:
    paths = prepare_web_test_data_root(tmp_path)
    paths.migration_marker.write_text(
        json.dumps(
            {
                "status": "complete",
                "web_schema": SCHEMA_HEAD,
                "generation_promotion_version": GENERATION_PROMOTION_VERSION,
            }
        ),
        encoding="utf-8",
    )
    database = Database(paths.database)
    try:
        with database.session() as session:
            voice = SessionRecord(
                id="voice",
                storage_key="voice",
                name="Fixture",
                workflow_kind="voiceover",
                target_language="pl",
                included_stages_json=["translate", "generate_audio"],
            )
            foreign = SessionRecord(
                id="foreign",
                storage_key="foreign",
                name="Foreign",
                workflow_kind="voiceover",
            )
            create_session_project(session, voice)
            create_session_project(session, foreign)
            session.add_all(
                [
                    Provider(
                        workspace_id=initial_personal_workspace(session).id,
                        id="fixture-provider",
                        provider_key="openai",
                        label="Fixture",
                        secret_ref=database_reference("fixture-llm"),
                    ),
                    StoredCredential(
                        workspace_id=initial_personal_workspace(session).id,
                        key="fixture-llm",
                        label="Synthetic test credential",
                        secret_value="synthetic-fixture-credential",
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    ProviderModel(
                        id="fixture-model",
                        provider_id="fixture-provider",
                        model_id="fixture-model",
                        is_default=True,
                        is_active=True,
                    ),
                    artifact(session, "source", "upload", metadata={"original_filename": "source.srt"}),
                    artifact(
                        session,
                        "translated",
                        "translation",
                        metadata={
                            "source_artifact_id": "source",
                            "source_content_hash": "same-content",
                            "settings_fingerprint": FINGERPRINT,
                        },
                    ),
                    OutcomePlan(
                        session_id="voice",
                        value_json={
                            "inputs": {"translation": "source", "generation": "translation"},
                            "transformations": {"translation": True, "generate_audio": True},
                        },
                    ),
                ]
            )
            session.flush()
            session.add(
                SessionStageSelection(
                    session_id="voice", stage_key="translate", artifact_id="translated"
                )
            )
        for identifier in ("source", "translated"):
            (paths.uploads / f"{identifier}.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nFixture\n", encoding="utf-8"
            )
        with database.engine.connect() as checkout:
            checkout.exec_driver_sql("SELECT 1")
            native = checkout.connection.driver_connection
            assert isinstance(native, sqlite3.Connection)
        yield Graph(database, paths, native, database.engine.pool)
    finally:
        database.dispose()


@pytest.fixture(params=["workflow", "prerequisites"])
def owner(request: pytest.FixtureRequest, graph: Graph) -> Iterator[Any]:
    with ExitStack() as stack:
        if request.param == "workflow":
            value = WorkflowHandlers(graph.database, graph.paths)
            stack.callback(value.tts_providers.close)
        else:
            for name in EXECUTION_CONSTRUCTORS:
                stack.enter_context(
                    patch(name, side_effect=AssertionError("execution graph constructed"))
                )
            module = importlib.import_module("pandrator.web.workflow_prerequisites")
            value = module.WorkflowPrerequisiteService(graph.database, graph.paths)
        yield value


def mismatch(
    *,
    stored: dict[str, Any] | None = FINGERPRINT,
    current: dict[str, Any] | None = FINGERPRINT,
    reasons: list[str],
    fields: list[str] | None = None,
    stage: str = "translate",
) -> list[dict[str, Any]]:
    return [
        {
            "stage": stage,
            "changed_fields": fields or [],
            "reasons": reasons,
            "stored": stored,
            "current": current,
        }
    ]


def raw_translation_settings(graph: Graph) -> dict[str, Any]:
    resolved, _ = WorkspaceSettingsService(graph.database).resolve(
        "voice", ["translation", "subtitles"]
    )
    settings: dict[str, Any] = {}
    for section in ("translation", "subtitles"):
        settings.update(adapt_runtime_settings(section, resolved[section]))
    return settings


def dispatch_metadata(
    *,
    dispatch_kind: str = "translation",
    language: str | None = "pl",
    fingerprint: bool = True,
    source_artifact_id: str = "source",
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "source_artifact_id": source_artifact_id,
        "source_content_hash": "same-content",
        "dispatch_run_id": f"dispatch-{dispatch_kind}",
        "dispatch_kind": dispatch_kind,
    }
    if language is not None:
        metadata["language"] = language
    if fingerprint:
        metadata["settings_fingerprint"] = (
            {"executor": "dispatch", "dispatch_kind": dispatch_kind}
            if dispatch_kind == "correction"
            else {
                "executor": "dispatch",
                "dispatch_kind": dispatch_kind,
                "target_language": language,
            }
        )
    return metadata


def freshness_entry(owner: Any, stage: str) -> dict[str, Any]:
    entries = {
        entry["stage"]: entry
        for entry in owner.prerequisite_freshness("voice")
    }
    return entries[stage]


def set_metadata(graph: Graph, artifact_id: str, metadata: dict[str, Any]) -> None:
    with graph.database.session() as session:
        row = session.get(Artifact, artifact_id)
        assert row is not None
        row.metadata_json = metadata


def test_semantic_reuse_and_changed_language(owner: Any, graph: Graph) -> None:
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.target_language = "de"
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            current={**FINGERPRINT, "target_language": "de"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )


def test_legacy_raw_hash_fallback(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        row = session.get(Artifact, "translated")
        assert row is not None
        row.metadata_json = {"source_artifact_id": "source"}
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored=None, current=None, reasons=["settings_unverifiable"]
        )
    settings = raw_translation_settings(graph)
    digest = hashlib.sha256(
        json.dumps(
            settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()
    with graph.database.session() as session:
        row = session.get(Artifact, "translated")
        assert row is not None
        row.settings_hash = digest
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []


@pytest.mark.parametrize("with_edge", [False, True])
def test_translation_same_bytes_require_source_identity_or_edge(
    owner: Any, graph: Graph, with_edge: bool
) -> None:
    with graph.database.session() as session:
        session.add(artifact(session, "replacement", "upload"))
        session.flush()
        session.add(
            SessionSetting(
                session_id="voice",
                section="translation",
                value_json={"source_artifact_id": "replacement"},
            )
        )
        if with_edge:
            session.add(
                ArtifactEdge(parent_artifact_id="replacement", child_artifact_id="translated")
            )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == (
            [] if with_edge else mismatch(reasons=["source_lineage_changed"])
        )


def test_attached_foreign_translation_input_is_safe(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        session.add(artifact(session, "foreign-input", "upload", session_id="foreign"))
        session.flush()
    with graph.unmodified():
        assert owner._persisted_translation_input("voice", "foreign-input") is None
    with graph.database.session() as session:
        session.add(
            SourceAsset(
                workspace_id=session.get_one(Artifact, "foreign-input").workspace_id,
                id="attached", artifact_id="foreign-input", display_name="Fixture", kind="srt"
            )
        )
        session.flush()
        session.add(SessionSource(session_id="voice", source_asset_id="attached"))
    with graph.unmodified():
        attached = owner._persisted_translation_input("voice", "foreign-input")
        assert attached is not None and attached.id == "foreign-input"
        assert owner._persisted_translation_input("voice", "missing") is None


def test_audiobook_historical_selection_is_read_without_files(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.workflow_kind = "audiobook"
        record.included_stages_json = ["prepare_text", "generate_audio"]
        session.add(artifact(session, "prepared", "prepared_text"))
        session.flush()
        row = session.get(Artifact, "prepared")
        assert row is not None
        row.state = "stale"
        session.add(
            SessionStageSelection(
                session_id="voice", stage_key="prepare_text", artifact_id="prepared"
            )
        )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stage="prepare_text", stored=None, current=None, reasons=["settings_unverifiable"]
        )
        assert not (graph.paths.sessions / "voice").exists()


def audiobook_prepared_text(graph: Graph) -> None:
    """Make the session an audiobook whose Segment narration result is selected."""
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.workflow_kind = "audiobook"
        record.included_stages_json = ["prepare_text", "generate_audio"]
        session.add(artifact(session, "prepared", "prepared_text"))
        session.flush()
        session.add(
            SessionStageSelection(
                session_id="voice", stage_key="prepare_text", artifact_id="prepared"
            )
        )


def preparation_run_settings(graph: Graph, **text: Any) -> dict[str, Any]:
    """The settings a Segment narration run of today's settings registers its result with."""
    from pandrator.logic.audiobook_chunking import audiobook_chunk_budget

    resolved, _ = WorkspaceSettingsService(graph.database).resolve(
        "voice", ["text", "audio", "tts"]
    )
    settings: dict[str, Any] = {}
    for section in ("text", "audio"):
        settings.update(adapt_runtime_settings(section, resolved[section]))
    settings.update(text)
    for key in resolved["tts"]:
        settings.pop(key, None)
    settings["_audiobook_tts_settings"] = dict(resolved["tts"])
    settings["_audiobook_chunk_budget"] = audiobook_chunk_budget(
        settings, resolved["tts"], "auto"
    )
    return settings


def settings_digest(settings: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()


def store_plan_revision(graph: Graph, settings: dict[str, Any]) -> None:
    from pandrator.web.models import GenerationPlan, GenerationPlanRevision

    with graph.database.session() as session:
        plan = GenerationPlan(session_id="voice")
        session.add(plan)
        session.flush()
        session.add(
            GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                settings_json=settings,
                content_hash="fixture",
            )
        )


def test_prepared_text_with_recorded_settings_is_reused(owner: Any, graph: Graph) -> None:
    from pandrator.web.workflow_source import narration_preparation_settings

    audiobook_prepared_text(graph)
    run = preparation_run_settings(graph)
    recorded = narration_preparation_settings(
        run,
        run["_audiobook_tts_settings"],
        run["_audiobook_chunk_budget"],
        source_language="auto",
        workflow_kind="audiobook",
    )
    set_metadata(graph, "prepared", {"preparation_settings": recorded})
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "prepare_text")
        assert entry["settings_evidence"] == "preparation_settings"
    changed = {**recorded, "max_sentence_length": 150, "sentence_silence_ms": 400}
    set_metadata(graph, "prepared", {"preparation_settings": changed})
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stage="prepare_text",
            stored={"max_sentence_length": 150, "sentence_silence_ms": 400},
            current={
                "max_sentence_length": recorded["max_sentence_length"],
                "sentence_silence_ms": recorded["sentence_silence_ms"],
            },
            reasons=["settings_changed"],
            fields=["max_sentence_length", "sentence_silence_ms"],
        )


def recorded_preparation_settings(graph: Graph, **budget: Any) -> dict[str, Any]:
    from pandrator.web.workflow_source import narration_preparation_settings

    run = preparation_run_settings(graph)
    return narration_preparation_settings(
        run,
        run["_audiobook_tts_settings"],
        {**run["_audiobook_chunk_budget"], **budget},
        source_language="auto",
        workflow_kind="audiobook",
    )


def test_a_budget_of_another_provider_with_the_same_lengths_is_reused(
    owner: Any, graph: Graph
) -> None:
    audiobook_prepared_text(graph)
    # A service change that leaves the lengths alone does not change the cut.
    recorded = recorded_preparation_settings(
        graph, profile="other_tts", reason="another provider", policy_limit_chars=9000
    )
    set_metadata(graph, "prepared", {"preparation_settings": recorded})
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []


def test_the_short_paragraph_setting_is_left_out_when_off_and_compared_when_set(
    graph: Graph,
) -> None:
    from pandrator.web.workflow_source import narration_preparation_settings

    audiobook_prepared_text(graph)
    run = preparation_run_settings(graph)
    assert run["audiobook_short_paragraph_words"] == 0

    def preparation(settings: dict[str, Any]) -> dict[str, Any]:
        return narration_preparation_settings(
            settings,
            settings["_audiobook_tts_settings"],
            settings["_audiobook_chunk_budget"],
            source_language="auto",
            workflow_kind="audiobook",
        )

    off = preparation(run)
    absent = preparation({k: v for k, v in run.items() if k != "audiobook_short_paragraph_words"})
    two = preparation({**run, "audiobook_short_paragraph_words": 2})
    # The settings write accepts a numeric string; it is read as its number.
    two_as_text = preparation({**run, "audiobook_short_paragraph_words": " 2 "})
    assert "audiobook_short_paragraph_words" not in off
    assert off == absent
    assert two == {**off, "audiobook_short_paragraph_words": 2}
    assert two_as_text == two


def test_a_prepared_text_made_with_the_short_paragraph_setting_reruns(
    owner: Any, graph: Graph
) -> None:
    audiobook_prepared_text(graph)
    recorded = recorded_preparation_settings(graph)
    set_metadata(
        graph,
        "prepared",
        {"preparation_settings": {**recorded, "audiobook_short_paragraph_words": 2}},
    )
    with graph.unmodified():
        [entry] = owner.settings_mismatches("voice")
    assert entry["stage"] == "prepare_text"
    assert entry["reasons"] == ["settings_changed"]
    assert entry["changed_fields"] == ["audiobook_short_paragraph_words"]


def test_a_prepared_text_of_another_segment_policy_reruns(owner: Any, graph: Graph) -> None:
    from pandrator.web.workflow_handlers import GENERATION_SEGMENT_POLICY_VERSION

    audiobook_prepared_text(graph)
    recorded = recorded_preparation_settings(graph)
    assert recorded["segment_policy_version"] == GENERATION_SEGMENT_POLICY_VERSION
    older = GENERATION_SEGMENT_POLICY_VERSION - 1
    set_metadata(
        graph, "prepared", {"preparation_settings": {**recorded, "segment_policy_version": older}}
    )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stage="prepare_text",
            stored={"segment_policy_version": older},
            current={"segment_policy_version": GENERATION_SEGMENT_POLICY_VERSION},
            reasons=["settings_changed"],
            fields=["segment_policy_version"],
        )


@pytest.mark.parametrize("waiver", [False, True])
def test_legacy_prepared_text_is_compared_by_its_plan_revision(
    owner: Any, graph: Graph, waiver: bool
) -> None:
    audiobook_prepared_text(graph)
    run = preparation_run_settings(graph)
    with graph.database.session() as session:
        row = session.get(Artifact, "prepared")
        assert row is not None
        row.settings_hash = settings_digest(run)
    stored = {**run, "_source_artifact_id": "prepared"}
    if waiver:
        stored["_speaker_plan_waiver"] = {"acknowledged": True}
    store_plan_revision(graph, stored)
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "prepare_text")
        assert entry["settings_evidence"] == "preparation_settings"


def test_legacy_prepared_text_made_with_other_settings_reruns(owner: Any, graph: Graph) -> None:
    audiobook_prepared_text(graph)
    run = preparation_run_settings(graph, audiobook_chunking="manual", max_sentence_length=150)
    with graph.database.session() as session:
        row = session.get(Artifact, "prepared")
        assert row is not None
        row.settings_hash = settings_digest(run)
    store_plan_revision(graph, {**run, "_source_artifact_id": "prepared"})
    with graph.unmodified():
        [entry] = owner.settings_mismatches("voice")
    assert entry["stage"] == "prepare_text"
    assert entry["reasons"] == ["settings_changed"]
    assert {"audiobook_chunk_budget", "audiobook_chunking", "max_sentence_length"} <= set(
        entry["changed_fields"]
    )
    assert entry["stored"]["max_sentence_length"] == 150


def test_legacy_prepared_text_without_a_matching_revision_is_unverifiable(
    owner: Any, graph: Graph
) -> None:
    audiobook_prepared_text(graph)
    run = preparation_run_settings(graph)
    with graph.database.session() as session:
        row = session.get(Artifact, "prepared")
        assert row is not None
        row.settings_hash = settings_digest(run)
    # The only revision was stored from another prepared text.
    store_plan_revision(graph, {**run, "_source_artifact_id": "other"})
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stage="prepare_text", stored=None, current=None, reasons=["settings_unverifiable"]
        )


def test_real_stored_llm_hydration_and_instance_override(owner: Any, graph: Graph) -> None:
    settings = {"translation_model": "default"}
    with graph.unmodified():
        hydrated = owner._with_database_llm_settings(settings, "translation")
        assert hydrated["translation_model"] == "openai/fixture-model"
        assert hydrated["llm_provider_configs"][0]["api_key"] == "synthetic-fixture-credential"
        assert settings == {"translation_model": "default"}
        assert owner._current_stage_fingerprint("translate", settings) == {
            **FINGERPRINT,
            "target_language": "",
        }
    with patch.object(
        owner, "_with_database_llm_settings", side_effect=ValueError("provider unavailable")
    ):
        with graph.unmodified():
            assert owner.settings_mismatches("voice") == []


def test_dispatch_translation_result_is_reused(owner: Any, graph: Graph) -> None:
    set_metadata(graph, "translated", dispatch_metadata())
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "dispatch_result"
    assert entry["reasons"] == []


def test_legacy_dispatch_translation_is_reused_from_metadata(owner: Any, graph: Graph) -> None:
    set_metadata(graph, "translated", dispatch_metadata(fingerprint=False))
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_evidence"] == "dispatch_result"


def test_dispatch_translation_target_language_change_reruns(
    owner: Any, graph: Graph
) -> None:
    set_metadata(graph, "translated", dispatch_metadata(language="de"))
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={"target_language": "de"},
            current={"target_language": "pl"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )
        entry = freshness_entry(owner, "translate")
    assert entry["settings_evidence"] is None


def test_dispatch_correction_result_is_reused(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "corrected",
                "correction",
                metadata=dispatch_metadata(dispatch_kind="correction"),
            )
        )
        outcome = session.get(OutcomePlan, "voice")
        assert outcome is not None
        outcome.value_json = {
            "inputs": {"translation": "correction", "generation": "translation"},
            "transformations": {
                "correction": True,
                "translation": True,
                "generate_audio": True,
            },
        }
        session.add(
            SessionStageSelection(
                session_id="voice", stage_key="correct", artifact_id="corrected"
            )
        )
        session.flush()
        translated = session.get(Artifact, "translated")
        assert translated is not None
        translated.metadata_json = {
            **(translated.metadata_json or {}),
            "source_artifact_id": "corrected",
        }
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "correct")
    assert entry["settings_evidence"] == "dispatch_result"


def select_reviewed_revision(
    graph: Graph, *, language: str = "pl", reviewed: bool = True
) -> None:
    """Select a saved review of the translation, as subtitle_review stores it.

    It records no fingerprint and no source: its edge leads to the revision
    it was saved from, and only that one links to the stage's input.
    """

    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "reviewed",
                "translation",
                metadata={"language": language, "reviewed": reviewed},
            )
        )
        session.flush()
        session.add(ArtifactEdge(parent_artifact_id="translated", child_artifact_id="reviewed"))
        selection = session.scalar(
            select(SessionStageSelection).where(
                SessionStageSelection.session_id == "voice",
                SessionStageSelection.stage_key == "translate",
            )
        )
        assert selection is not None
        selection.artifact_id = "reviewed"
    (graph.paths.uploads / "reviewed.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nFixture\n", encoding="utf-8"
    )


def test_reviewed_translation_is_reused(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph)
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "reviewed_revision"


def test_reviewed_translation_in_another_language_reruns(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph, language="de")
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={"target_language": "de"},
            current={"target_language": "pl"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )


def test_reviewed_translation_of_a_replaced_source_reruns(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph)
    with graph.database.session() as session:
        session.add(artifact(session, "replacement", "upload"))
        session.flush()
        session.add(
            SessionSetting(
                session_id="voice",
                section="translation",
                value_json={"source_artifact_id": "replacement"},
            )
        )
    with graph.unmodified():
        entry = freshness_entry(owner, "translate")
    assert entry["reasons"] == ["source_lineage_changed"]


def test_unreviewed_artifact_without_evidence_still_reruns(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph, reviewed=False)
    with graph.unmodified():
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is False
    assert entry["reasons"] == ["settings_unverifiable"]


@pytest.mark.parametrize("fingerprint", ["current", "before_output_role", "none"])
def test_a_corrected_translation_stands_for_the_translation_stage(
    owner: Any, graph: Graph, fingerprint: str
) -> None:
    # A correction run on a translation publishes a corrected translation;
    # continuing must keep it rather than translate again over it.
    metadata = dispatch_metadata(dispatch_kind="correction", fingerprint=fingerprint != "none")
    if fingerprint == "current":
        metadata["settings_fingerprint"] = {
            "executor": "dispatch",
            "dispatch_kind": "correction",
            "output_role": "translation",
            "target_language": "pl",
        }
    set_metadata(graph, "translated", metadata)
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "dispatch_result"


def test_a_corrected_translation_in_another_language_reruns(
    owner: Any, graph: Graph
) -> None:
    set_metadata(
        graph,
        "translated",
        dispatch_metadata(dispatch_kind="correction", language="de"),
    )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={"target_language": "de"},
            current={"target_language": "pl"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )


def test_dispatch_evidence_for_another_stage_is_ignored(owner: Any, graph: Graph) -> None:
    # A translation run's result cannot stand for the correction stage.
    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "corrected",
                "correction",
                metadata=dispatch_metadata(),
            )
        )
        outcome = session.get(OutcomePlan, "voice")
        assert outcome is not None
        outcome.value_json = {
            "inputs": {"translation": "correction", "generation": "translation"},
            "transformations": {
                "correction": True,
                "translation": True,
                "generate_audio": True,
            },
        }
        session.add(
            SessionStageSelection(
                session_id="voice", stage_key="correct", artifact_id="corrected"
            )
        )
    with graph.unmodified():
        entry = freshness_entry(owner, "correct")
    assert entry["settings_match"] is False
    assert entry["reasons"] == ["settings_unverifiable"]
    assert entry["settings_evidence"] is None


def test_dispatch_translation_result_still_requires_source_lineage(
    owner: Any, graph: Graph
) -> None:
    set_metadata(graph, "translated", dispatch_metadata())
    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "replacement",
                "upload",
                metadata={"original_filename": "source.srt"},
            )
        )
        session.flush()
        session.add(
            SessionSetting(
                session_id="voice",
                section="translation",
                value_json={"source_artifact_id": "replacement"},
            )
        )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={
                "executor": "dispatch",
                "dispatch_kind": "translation",
                "target_language": "pl",
            },
            current=None,
            reasons=["source_lineage_changed"],
        )
        entry = freshness_entry(owner, "translate")
    assert entry["settings_evidence"] == "dispatch_result"


def test_uncomputable_current_settings_reports_its_evidence(
    owner: Any, graph: Graph
) -> None:
    with patch.object(
        owner, "_with_database_llm_settings", side_effect=ValueError("provider unavailable")
    ):
        with graph.unmodified():
            assert owner.settings_mismatches("voice") == []
            entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "current_settings_unavailable"


def test_unknown_session_and_stage_keep_original_errors(owner: Any, graph: Graph) -> None:
    with graph.unmodified():
        with pytest.raises(ValueError, match="Unknown continuation stage: missing"):
            owner.settings_mismatches("voice", "missing")
        with pytest.raises(ValueError, match="Session not found: missing"):
            owner.settings_mismatches("missing")


@pytest.mark.parametrize("inputs", [None, [], "invalid"])
def test_legacy_non_mapping_inputs_keep_fallback(owner: Any, graph: Graph, inputs: Any) -> None:
    with graph.database.session() as session:
        outcome = session.get(OutcomePlan, "voice")
        assert outcome is not None
        outcome.value_json = {**outcome.value_json, "inputs": inputs}
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []


def test_parallel_fingerprints_keep_integer_values(owner: Any, graph: Graph) -> None:
    with graph.unmodified():
        translation = owner._current_stage_fingerprint(
            "translate", {"target_language": "pl", "llm_concurrent_calls": 2}
        )
        assert translation == {**FINGERPRINT, "llm_concurrent_calls": 2}
        correction = owner._current_stage_fingerprint("correct", {"llm_concurrent_calls": 2})
        assert correction is not None
        assert correction["llm_concurrent_calls"] == 2
        assert isinstance(correction["llm_concurrent_calls"], int)


def test_cli_queues_native_reuse_job_without_full_handlers(
    graph: Graph, capsys: pytest.CaptureFixture[str]
) -> None:
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.target_language = "de"
    args = cli.build_parser().parse_args(
        [
            "--data-dir",
            str(graph.paths.root),
            "--json",
            "workflow",
            "run",
            "voice",
            "generate_audio",
        ]
    )
    with patch.object(
        cli, "WorkflowHandlers", side_effect=AssertionError("full execution graph constructed")
    ):
        assert args.handler(args) == 0
    output = capsys.readouterr()
    emitted = json.loads(output.out)
    with graph.database.session() as session:
        job = session.get(Job, emitted["id"])
        assert job is not None and job.status == "queued"
        assert job.payload_json["reuse_stages"] == ["translate"]
    assert "Reusing the existing translate output even though target_language changed" in output.err


def test_corrupt_audiobook_chunking_settings_return_none_from_preparation_settings(
    owner: Any, graph: Graph
) -> None:
    with graph.database.session() as session:
        existing = artifact(
            session,
            "prepared-corrupt",
            "prepared_text",
            metadata={"preparation_settings": {"max_sentence_length": 200}},
        )
        session.add(existing)
    with graph.unmodified():
        result = owner._preparation_settings(
            "voice",
            {
                "audiobook_chunking": "not-a-valid-mode",
                "max_sentence_length": 0,
                "_audiobook_tts_settings": {"service": "XTTS"},
            },
            existing,
        )
    assert result is None


def test_preparation_settings_uses_supplied_audiobook_tts_settings_and_pops_flattened_keys(
    owner: Any, graph: Graph
) -> None:
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.workflow_kind = "audiobook"
        record.source_language = "en"
        session.add(
            SessionSetting(
                session_id="voice",
                section="tts",
                value_json={"service": "XTTS", "casting_enabled": False},
            )
        )
        existing = artifact(
            session,
            "prepared-tts-override",
            "prepared_text",
            metadata={"preparation_settings": {"max_sentence_length": 200}},
        )
        session.add(existing)
    with graph.unmodified():
        result = owner._preparation_settings(
            "voice",
            {
                "audiobook_chunking": "model",
                "remove_diacritics": True,
                "_audiobook_tts_settings": {
                    "service": "audio_cpp",
                    "model": "qwen3_tts_1_7b_base_q8_0",
                    "casting_enabled": True,
                    "remove_diacritics": True,
                },
            },
            existing,
        )
    assert result is not None
    _stored, current = result
    # Supplied _audiobook_tts_settings wins over DB tts (casting_enabled=True -> merge off,
    # audio_cpp model budget=350 instead of XTTS default).
    assert current["audiobook_dialogue_merge_allowed"] is False
    assert current["audiobook_chunk_budget"]["target_chars"] == 350
    # Keys from _audiobook_tts_settings are popped rather than flattened into preprocessor settings.
    assert current["remove_diacritics"] is False


def test_corrupt_recovered_chunk_budget_missing_target_chars_returns_none(
    owner: Any, graph: Graph
) -> None:
    import hashlib

    from pandrator.web.models import GenerationPlan, GenerationPlanRevision

    recovered_settings = {
        "audiobook_chunking": "manual",
        "_audiobook_chunk_budget": {"provider_profile": "xtts"},
        "_audiobook_tts_settings": {"service": "XTTS"},
    }
    digest = hashlib.sha256(
        json.dumps(
            recovered_settings,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    with graph.database.session() as session:
        existing = artifact(
            session,
            "prepared-corrupt-budget",
            "prepared_text",
            metadata={},
        )
        existing.settings_hash = digest
        session.add(existing)
        plan = GenerationPlan(session_id="voice")
        session.add(plan)
        session.flush()
        session.add(
            GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                content_hash="corrupt-budget-rev",
                settings_json={
                    **recovered_settings,
                    "_source_artifact_id": existing.id,
                },
            )
        )
    with graph.unmodified():
        result = owner._preparation_settings(
            "voice",
            {
                "audiobook_chunking": "manual",
                "max_sentence_length": 200,
                "_audiobook_tts_settings": {"service": "XTTS"},
            },
            existing,
        )
    assert result is None
