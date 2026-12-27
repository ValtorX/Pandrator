"""A speech plan's rows as the scene break rule and the proposal pass read them."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pandrator.logic.scene_breaks import (
    SCENE_BREAK_AFTER,
    SCENE_HEADING,
    SCENE_MARK_KEYS,
    SceneRow,
)

from . import models as m

NO_PLAN_MESSAGE = (
    "This project has no speech plan to mark scene breaks in. Prepare the narration "
    "(Segment narration) first, then preview the scene breaks again."
)


# The edit keys a scene mark may come with: each is written in place, as the mark is.
MARK_COMPANION_KEYS = frozenset({"silence_after_ms", "marked", *SCENE_MARK_KEYS})


def refuse_marks_with_content(change_sets: Iterable[Mapping[str, Any]]) -> None:
    """Refuse scene marks sent in an edit, or a batch, that also changes something else.

    A change outside ``MARK_COMPANION_KEYS`` forks an edit copy of the revision,
    so a mark beside it, in the same item or another item of the batch, would
    land on a successor block instead of being written in place.
    """

    sets = [set(changes) for changes in change_sets]
    if not any(keys & set(SCENE_MARK_KEYS) for keys in sets):
        return
    for keys in sets:
        if keys & set(SCENE_MARK_KEYS) and not keys <= MARK_COMPANION_KEYS:
            others = ", ".join(sorted(keys - MARK_COMPANION_KEYS))
            raise ValueError(
                f"A scene mark cannot be combined with {others}: send scene_break_after or "
                "scene_heading as its own edit, so it is written in place, and the other "
                "change as a separate edit."
            )
    outside: set[str] = set()
    for keys in sets:
        outside |= keys - MARK_COMPANION_KEYS
    if outside:
        others = ", ".join(sorted(outside))
        raise ValueError(
            f"Scene marks cannot be sent in a batch that also changes {others}: send scene "
            "marks in a batch of their own, so they are written in place, and the other "
            "changes as a separate batch."
        )


class NoSpeechPlan(KeyError):
    """The session has no generation plan with an active revision."""


@dataclass(frozen=True, slots=True)
class MarkedRow:
    """A row as the rule reads it, with its edit counter, its marks and its manual pause."""

    row: SceneRow
    revision: int
    # The marks set (stored JSON true), which the pause rules read.
    marks: frozenset[str]
    # The marks stored as JSON false: cleared, or sent false, on purpose.
    cleared: frozenset[str] = frozenset()
    # The block carries a manual pause, which wins over any scene mark.
    manual_pause: bool = False


def active_revision_id(session: Session, session_id: str) -> str:
    if session.get(m.SessionRecord, session_id) is None:
        raise KeyError(session_id)
    revision_id = session.scalar(
        select(m.GenerationPlan.active_revision_id).where(
            m.GenerationPlan.session_id == session_id
        )
    )
    if not revision_id:
        raise NoSpeechPlan(NO_PLAN_MESSAGE)
    return revision_id


def marked_heading_ids(rows: Iterable[MarkedRow]) -> frozenset[str]:
    """The rows that already open a scene as a heading, for the rule to read as openings:
    paragraph rows carrying ``scene_heading`` and rows of kind ``heading``. A chapter title
    is not a scene heading, whatever it carries."""

    return frozenset(
        item.row.id
        for item in rows
        if (SCENE_HEADING in item.marks and item.row.node_kind == "paragraph")
        or item.row.node_kind == "heading"
    )


def read_rows(session: Session, revision_id: str) -> list[MarkedRow]:
    """The revision's non-removed rows in order, with their edit counters, marks and pauses."""

    segment = m.GenerationSegment
    plan = segment.speech_plan_json
    result = []
    for block_id, ordinal, node_kind, text, revision, break_after, heading, override in (
        session.execute(
            select(
                segment.id,
                segment.ordinal,
                segment.node_kind,
                segment.text,
                segment.revision,
                func.json_type(plan, f"$.{SCENE_BREAK_AFTER}"),
                func.json_type(plan, f"$.{SCENE_HEADING}"),
                func.json_type(plan, "$.silence_override_ms"),
            )
            .where(segment.plan_revision_id == revision_id, segment.removed.is_(False))
            .order_by(segment.ordinal)
        )
    ):
        stored = ((SCENE_BREAK_AFTER, break_after), (SCENE_HEADING, heading))
        # A mark is a JSON true, as the pause rules read it; a false is a cleared mark.
        marks = frozenset(key for key, value in stored if value == "true")
        cleared = frozenset(key for key, value in stored if value == "false")
        result.append(
            MarkedRow(
                SceneRow(block_id, ordinal, node_kind, text or ""),
                revision,
                marks,
                cleared,
                # A manual pause is a number, as ``block_pause`` reads it.
                override in {"integer", "real"},
            )
        )
    return result
