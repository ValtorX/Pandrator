"""Mark a voiced book's scene breaks in place: a preview, then an apply fenced by it.

The rule (``pandrator.logic.scene_breaks``) reads the active plan revision's
rows. Applying writes each block's marks (``scene_break_after``,
``scene_heading``) into its speech plan through the segment edit's in-place
path, so no block changes its id, takes, take reuse or adopted speaker plan,
and no plan revision is made. The pause rules read the marks live, so the
next assembly of any run, an existing one included, applies the scene pauses.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pandrator.logic.scene_breaks import (
    SCENE_BREAK_AFTER,
    SCENE_HEADING,
    SCENE_MARK_KEYS,
    SceneBreakDetection,
    SceneRow,
    detect_scene_breaks,
)

from . import models as m

# The longest row text a preview shows.
PREVIEW_TEXT_CHARS = 160

NO_PLAN_MESSAGE = (
    "This project has no speech plan to mark scene breaks in. Prepare the narration "
    "(Segment narration) first, then preview the scene breaks again."
)
CHANGED_MESSAGE = (
    "The speech plan or the scene breaks it shows changed since the preview. Preview the "
    "scene breaks again and apply the detection_hash it returns."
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


class SceneBreaksChanged(Exception):
    """The preview a caller applies no longer matches the active revision."""

    code = "scene_breaks_changed"


@dataclass(frozen=True, slots=True)
class _Row:
    """A row as the rule reads it, with its edit counter and the marks it carries."""

    row: SceneRow
    revision: int
    marks: frozenset[str]


def _active_revision_id(session: Session, session_id: str) -> str:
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


def _rows(session: Session, revision_id: str) -> list[_Row]:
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
        result.append(_Row(SceneRow(block_id, ordinal, node_kind, text or ""), revision, marks))
    return result


def detection_hash(revision_id: str, detection: SceneBreakDetection) -> str:
    """What an apply is fenced by: the active revision and the marks the rule finds."""

    payload = json.dumps(
        [1, revision_id, detection.marks()], ensure_ascii=False, separators=(",", ":")
    )
    return "sb1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _excerpt(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= PREVIEW_TEXT_CHARS else line[: PREVIEW_TEXT_CHARS - 1] + "…"


def _detect(
    session: Session, session_id: str
) -> tuple[str, dict[str, _Row], SceneBreakDetection]:
    revision_id = _active_revision_id(session, session_id)
    rows = _rows(session, revision_id)
    detection = detect_scene_breaks(item.row for item in rows)
    return revision_id, {item.row.id: item for item in rows}, detection


def _preview(
    session_id: str, revision_id: str, rows: dict[str, _Row], detection: SceneBreakDetection
) -> dict[str, Any]:
    def row_view(row: SceneRow) -> dict[str, Any]:
        return {"segment_id": row.id, "ordinal": row.ordinal, "text": _excerpt(row.text)}

    headings = [
        {**row_view(row), "already_marked": SCENE_HEADING in rows[row.id].marks}
        for row in detection.headings
    ]
    breaks = [
        {
            **row_view(item.row),
            "already_marked": SCENE_BREAK_AFTER in rows[item.row.id].marks,
            "opening_segment_id": item.opening.id,
            "opening_ordinal": item.opening.ordinal,
            "opening_kind": item.opening_kind,
        }
        for item in detection.breaks
    ]
    skipped = [
        {**row_view(item.opening), "opening_kind": item.opening_kind, "reason": item.reason}
        for item in detection.skipped
    ]
    marked = sum(item["already_marked"] for item in [*headings, *breaks])
    return {
        "session_id": session_id,
        "plan_revision_id": revision_id,
        "detection_hash": detection_hash(revision_id, detection),
        "counts": {
            "headings": len(headings),
            "breaks": len(breaks),
            "separators": len(detection.separators),
            "skipped": len(skipped),
            "marks": len(headings) + len(breaks),
            "already_marked": marked,
            "to_mark": len(headings) + len(breaks) - marked,
        },
        "headings": headings,
        "breaks": breaks,
        "separators": [row_view(row) for row in detection.separators],
        "skipped": skipped,
    }


def preview_scene_breaks(session: Session, session_id: str) -> dict[str, Any]:
    """The scene headings, break blocks, separator rows and skipped openings; writes nothing."""

    revision_id, rows, detection = _detect(session, session_id)
    return _preview(session_id, revision_id, rows, detection)


def apply_scene_breaks(
    generation: Any, session: Session, session_id: str, expected_hash: str
) -> dict[str, Any]:
    """Write the previewed marks in place, refusing when the preview is out of date.

    Only marks a block does not carry yet are written, all in one batch through
    the segment edit's in-place path; a mark already set is reported as such.
    """

    revision_id, rows, detection = _detect(session, session_id)
    current = detection_hash(revision_id, detection)
    if current != expected_hash:
        raise SceneBreaksChanged(CHANGED_MESSAGE)
    wanted: dict[str, dict[str, bool]] = {}
    already: list[tuple[str, str]] = []
    for block_id, key in detection.marks():
        if key in rows[block_id].marks:
            already.append((block_id, key))
        else:
            wanted.setdefault(block_id, {})[key] = True
    if wanted:
        generation.update_segments_in_session(
            session,
            session_id,
            [
                {"id": block_id, "revision": rows[block_id].revision, "changes": changes}
                for block_id, changes in wanted.items()
            ],
            viewed_revision_id=revision_id,
        )
    written = {(block_id, key) for block_id, changes in wanted.items() for key in changes}
    return {
        "session_id": session_id,
        "plan_revision_id": revision_id,
        "detection_hash": current,
        "written_count": len(written),
        "already_set_count": len(already),
        "marks": [
            {
                "segment_id": block_id,
                "ordinal": rows[block_id].row.ordinal,
                "mark": key,
                "status": "written" if (block_id, key) in written else "already_set",
            }
            for block_id, key in detection.marks()
        ],
    }
