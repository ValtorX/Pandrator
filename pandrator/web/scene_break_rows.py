"""A speech plan's rows as the scene break rule and the proposal pass read them."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pandrator.logic.scene_breaks import (
    SCENE_BREAK_AFTER,
    SCENE_HEADING,
    SceneRow,
)

from . import models as m

NO_PLAN_MESSAGE = (
    "This project has no speech plan to mark scene breaks in. Prepare the narration "
    "(Segment narration) first, then preview the scene breaks again."
)


class NoSpeechPlan(KeyError):
    """The session has no generation plan with an active revision."""


@dataclass(frozen=True, slots=True)
class MarkedRow:
    """A row as the rule reads it, with its edit counter and the marks it carries."""

    row: SceneRow
    revision: int
    marks: frozenset[str]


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


def read_rows(session: Session, revision_id: str) -> list[MarkedRow]:
    """The revision's non-removed rows in order, with their edit counters and marks."""

    segment = m.GenerationSegment
    plan = segment.speech_plan_json
    result = []
    for block_id, ordinal, node_kind, text, revision, break_after, heading in session.execute(
        select(
            segment.id,
            segment.ordinal,
            segment.node_kind,
            segment.text,
            segment.revision,
            func.json_type(plan, f"$.{SCENE_BREAK_AFTER}"),
            func.json_type(plan, f"$.{SCENE_HEADING}"),
        )
        .where(segment.plan_revision_id == revision_id, segment.removed.is_(False))
        .order_by(segment.ordinal)
    ):
        # A mark is a JSON true, as the pause rules read it.
        marks = frozenset(
            key for key, value in ((SCENE_BREAK_AFTER, break_after), (SCENE_HEADING, heading))
            if value == "true"
        )
        result.append(MarkedRow(SceneRow(block_id, ordinal, node_kind, text or ""), revision, marks))
    return result
