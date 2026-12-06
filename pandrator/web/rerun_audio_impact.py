"""The blocks a Segment narration re-run would leave without their audio, read-only.

The count runs the re-run's own steps without storing anything: the stage is
resolved as a run resolves it, the text is cut by the job's segmentation
function, the plan rows are built by the store's row builder, and the active
revision's blocks are matched by the store's matcher, with the owner's edits
carried as it carries them. A block the matcher keeps keeps its take; every
other block that has one is counted. A block that is not kept may still
inherit its take afterwards, so the count is what a run loses at most.

Counts that overlap for the same session, active revision and settings share
one segmentation: the first request makes the count, and the others wait for it
and return its result. A finished count is not kept.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Callable
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .models import Artifact, AudioTake, GenerationPlan, generation_revision_blocks_table

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .workflow_handlers import WorkflowHandlers
    from .workflows import WorkflowService

logger = logging.getLogger(__name__)

# The stage whose re-run cuts the text into blocks again.
AUDIO_IMPACT_STAGE = "prepare_text"
_CHUNK = 500


def _listed_blocks(session: Session, revision_id: str) -> list[str]:
    """The revision's blocks that are part of its audio: listed and not removed."""
    listing = generation_revision_blocks_table
    return [
        str(block_id)
        for block_id in session.scalars(
            select(listing.c.block_id)
            .where(listing.c.revision_id == revision_id, listing.c.removed.is_(False))
            .order_by(listing.c.ordinal)
        )
    ]


def _blocks_with_audio(session: Session, block_ids: list[str]) -> set[str]:
    """The blocks whose active take is a completed recording that still exists."""
    voiced: set[str] = set()
    for start in range(0, len(block_ids), _CHUNK):
        chunk = block_ids[start : start + _CHUNK]
        voiced.update(
            str(block_id)
            for block_id in session.scalars(
                select(AudioTake.generation_segment_id)
                .join(Artifact, Artifact.id == AudioTake.artifact_id)
                .where(
                    AudioTake.generation_segment_id.in_(chunk),
                    AudioTake.kind == "tts",
                    AudioTake.is_active.is_(True),
                    AudioTake.status == "completed",
                    Artifact.state != "deleted",
                )
            )
        )
    return voiced


def _active_revision(session: Session, session_id: str) -> str | None:
    value = session.scalar(
        select(GenerationPlan.active_revision_id).where(GenerationPlan.session_id == session_id)
    )
    return str(value) if value else None


def _unavailable(reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "blocks": None,
        "blocks_with_audio": None,
        "blocks_losing_audio": None,
        "blocks_recut": None,
    }


def _reason(error: Exception) -> str:
    """Why the count failed, in words for the dialog; no file paths."""
    if isinstance(error, (OSError, UnicodeError)):
        return "The cleaned text file could not be read."
    if isinstance(error, KeyError):
        # Its argument may be a raw artifact id.
        return "The cleaned text was not found."
    if isinstance(error, ValueError) and str(error):
        # The app's own worded refusals.
        return str(error)
    # Other messages may carry a path.
    return "The text could not be segmented."


class _Flight:
    """One count that is running, and the requests waiting for its result."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: dict[str, Any] = _unavailable("The text could not be segmented.")
        self.waiters = 0


_flights: dict[tuple[str, str, str], _Flight] = {}
_flights_lock = threading.Lock()


def _flight_key(
    workflows: WorkflowService, handlers: WorkflowHandlers, session_id: str
) -> tuple[str, str, str] | None:
    """What makes two counts the same: session, active revision, settings and source.

    The source language and workflow kind count too, as segmentation reads them
    before it starts. The plan, its takes and edits, and the cast are read once
    the text is cut, so a request that joins sees them as they are then.
    ``None`` when the key cannot be built; that count runs on its own and
    reports its own failure.
    """
    try:
        with handlers.database.snapshot_session() as session:
            active_id = _active_revision(session, session_id)
            # Without a take the count segments nothing, so it needs no flight.
            if not active_id or not _blocks_with_audio(
                session, _listed_blocks(session, active_id)
            ):
                return None
        payload = workflows.resolve_stage(session_id, AUDIO_IMPACT_STAGE).payload
        record = handlers._session_record(session_id)
        identity = json.dumps(
            {
                "settings": payload.get("settings"),
                "snapshot": payload.get("resolved_settings_snapshot"),
                "source_artifact_id": payload.get("source_artifact_id"),
                "source_language": record.source_language,
                "workflow_kind": record.workflow_kind,
            },
            sort_keys=True,
            default=str,
        )
    except Exception:
        logger.info(
            "The Segment narration audio count runs without joining others.", exc_info=True
        )
        return None
    return session_id, active_id, hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _single_flight(
    key: tuple[str, str, str], count: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Make the count, or wait for the same count already running and copy its result."""
    with _flights_lock:
        flight = _flights.get(key)
        leader = flight is None
        if flight is None:
            flight = _flights[key] = _Flight()
        else:
            flight.waiters += 1
    if not leader:
        flight.done.wait()
        return deepcopy(flight.result)
    try:
        flight.result = count()
        return deepcopy(flight.result)
    finally:
        # A count that raised leaves the waiters its "could not be segmented" result.
        with _flights_lock:
            del _flights[key]
        flight.done.set()


def prepare_text_audio_impact(
    workflows: WorkflowService, handlers: WorkflowHandlers, session_id: str
) -> dict[str, Any]:
    """Count the active revision's voiced blocks a Segment narration run would re-cut.

    Overlapping counts for the same session, active revision and settings are one
    count; see the module docstring.
    """
    key = _flight_key(workflows, handlers, session_id)

    def count() -> dict[str, Any]:
        return _count_audio_impact(workflows, handlers, session_id)

    return count() if key is None else _single_flight(key, count)


def _count_audio_impact(
    workflows: WorkflowService, handlers: WorkflowHandlers, session_id: str
) -> dict[str, Any]:
    """Count the active revision's voiced blocks a Segment narration run would re-cut.

    ``blocks`` and ``blocks_with_audio`` describe the active revision;
    ``blocks_recut`` is how many of its blocks the run would not keep, and
    ``blocks_losing_audio`` how many of those have a take. Without a plan or
    without a take the text is not segmented and ``blocks_recut`` is
    ``None``. When the count cannot be made, ``available`` is false and
    ``reason`` says why. Nothing is written to the project database.
    """
    from .generation_controls import get_generation_controls
    from .generation_plan_store import _kept_rows_and_lineage, prepare_generation_plan_rows
    from .workflow_source import prepare_narration_records

    database = handlers.database
    try:
        with database.snapshot_session() as session:
            active_id = _active_revision(session, session_id)
            listed = _listed_blocks(session, active_id) if active_id else []
            voiced = _blocks_with_audio(session, listed)
        if not voiced:
            return {
                "available": True,
                "blocks": len(listed),
                "blocks_with_audio": 0,
                "blocks_losing_audio": 0,
                "blocks_recut": None,
            }
        # The route has checked access already; the run's own resolution
        # gives the settings it would segment with.
        resolved = workflows.resolve_stage(session_id, AUDIO_IMPACT_STAGE)
        payload = resolved.payload
        source_id = str(payload.get("source_artifact_id") or "")
        source, source_path = handlers._resolve_input(source_id)
        if source_path.suffix.lower() not in {".txt", ".md"}:
            raise ValueError("Prepare narration requires a cleaned text artifact.")
        source_metadata = source.metadata_json if isinstance(source.metadata_json, dict) else {}
        supplied_markup = source_metadata.get("speech_markup") or {}
        settings = dict(payload.get("settings") or {})
        captured = settings.get("_audiobook_tts_settings")
        snapshot = payload.get("resolved_settings_snapshot")
        captured_tts = (
            captured
            if isinstance(captured, dict)
            else snapshot.get("tts")
            if isinstance(snapshot, dict) and isinstance(snapshot.get("tts"), dict)
            else {"service": "XTTS"}
        )
        record = handlers._session_record(session_id)

        def characters() -> Any:
            with database.snapshot_session() as unit:
                return get_generation_controls(unit, session_id)["characters"]

        text = source_path.read_text(encoding="utf-8-sig")
        narration = prepare_narration_records(
            text,
            source_path=source_path,
            settings=settings,
            captured_tts=captured_tts,
            source_language=str(record.source_language or "auto"),
            workflow_kind=str(record.workflow_kind or ""),
            supplied_markup=supplied_markup,
            text_pipeline_cache_path=handlers.paths.text_pipeline_cache,
            markup_characters=characters,
        )
        assert narration is not None
        with database.snapshot_session() as session:
            # Judged against the plan as it is once the text is cut.
            active_id = _active_revision(session, session_id)
            listed = _listed_blocks(session, active_id) if active_id else []
            voiced = _blocks_with_audio(session, listed)
            kept: set[str] = set()
            if active_id and listed:
                cast = get_generation_controls(session, session_id)["characters"]
                prepared = prepare_generation_plan_rows(
                    handlers._generation_plan_store_context(),
                    narration.prepared,
                    settings=narration.artifact_settings,
                    characters=cast,
                )
                # The matcher writes the owner's carried edits into the rows.
                rows = deepcopy(prepared.rows)
                if rows:
                    matched, _lineage = _kept_rows_and_lineage(session, active_id, rows, cast)
                    kept = set(matched.values())
    except Exception as error:
        # A count that cannot be made must not stop the run it describes.
        logger.info("The Segment narration audio count is unavailable.", exc_info=True)
        return _unavailable(_reason(error))
    recut = [block_id for block_id in listed if block_id not in kept]
    return {
        "available": True,
        "blocks": len(listed),
        "blocks_with_audio": len(voiced),
        "blocks_losing_audio": sum(1 for block_id in recut if block_id in voiced),
        "blocks_recut": len(recut),
    }


def stage_audio_impact(
    workflows: WorkflowService,
    handlers: WorkflowHandlers,
    session_id: str,
    stage_key: str,
) -> dict[str, Any] | None:
    """The audio impact of re-running ``stage_key``; ``None`` for a stage that cuts no blocks."""
    if stage_key != AUDIO_IMPACT_STAGE:
        return None
    return prepare_text_audio_impact(workflows, handlers, session_id)
