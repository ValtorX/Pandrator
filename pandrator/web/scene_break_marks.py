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
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic.scene_breaks import (
    SCENE_BREAK_AFTER,
    SCENE_HEADING,
    SCENE_MARK_KEYS,
    SceneBreakDetection,
    SceneRow,
    detect_scene_breaks,
)

from .scene_break_proposals import (
    Proposal,
    ProposalState,
    accepted_proposals,
    proposal_state,
)
from .scene_break_rows import NO_PLAN_MESSAGE as NO_PLAN_MESSAGE
from .scene_break_rows import MarkedRow, active_revision_id, read_rows
from .scene_break_rows import NoSpeechPlan as NoSpeechPlan

# The longest row text a preview shows.
PREVIEW_TEXT_CHARS = 160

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


class SceneBreaksChanged(Exception):
    """The preview a caller applies no longer matches the active revision."""

    code = "scene_breaks_changed"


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
) -> tuple[str, list[MarkedRow], SceneBreakDetection]:
    revision_id = active_revision_id(session, session_id)
    rows = read_rows(session, revision_id)
    detection = detect_scene_breaks(item.row for item in rows)
    return revision_id, rows, detection


def _row_view(row: SceneRow) -> dict[str, Any]:
    return {"segment_id": row.id, "ordinal": row.ordinal, "text": _excerpt(row.text)}


def _proposal_view(proposal: Proposal) -> dict[str, Any]:
    block = proposal.break_block
    return {
        **_row_view(proposal.opening),
        "reason": proposal.reason,
        "break_block": (
            None
            if block is None
            else {**_row_view(block.row), "already_marked": SCENE_BREAK_AFTER in block.marks}
        ),
        "skipped": proposal.skipped,
        "acceptable": proposal.acceptable,
    }


def _preview(
    session_id: str,
    revision_id: str,
    rows: Mapping[str, MarkedRow],
    detection: SceneBreakDetection,
    state: ProposalState,
) -> dict[str, Any]:
    row_view = _row_view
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
    proposals = [_proposal_view(proposal) for proposal in state.proposals]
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
            "proposals": len(proposals),
            "proposals_acceptable": sum(item["acceptable"] for item in proposals),
        },
        "headings": headings,
        "breaks": breaks,
        "separators": [row_view(row) for row in detection.separators],
        "skipped": skipped,
        "proposals": proposals,
        "proposal_set": state.proposal_set,
    }


def preview_scene_breaks(session: Session, session_id: str) -> dict[str, Any]:
    """The rule's headings, break blocks, separator rows and skipped openings, and the latest
    proposal request's proposals; writes nothing."""

    revision_id, rows, detection = _detect(session, session_id)
    state = proposal_state(session, session_id, revision_id, rows, detection)
    return _preview(
        session_id, revision_id, {item.row.id: item for item in rows}, detection, state
    )


def apply_scene_breaks(
    generation: Any,
    session: Session,
    session_id: str,
    expected_hash: str,
    *,
    proposal_job_id: str | None = None,
    accepted_proposal_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Write the previewed marks, and the proposals the caller accepted, in place.

    The rule's marks are fenced by the preview's hash; each accepted proposal must be an
    acceptable proposal of the named finished request on the active revision, or the whole
    apply is refused and nothing is written. Only marks a block does not carry yet are
    written, all in one batch through the segment edit's in-place path; a mark already set
    is reported as such.
    """

    revision_id, ordered, detection = _detect(session, session_id)
    rows = {item.row.id: item for item in ordered}
    current = detection_hash(revision_id, detection)
    if current != expected_hash:
        raise SceneBreaksChanged(CHANGED_MESSAGE)
    accepted = (
        accepted_proposals(
            session,
            session_id,
            revision_id,
            ordered,
            detection,
            proposal_job_id or "",
            accepted_proposal_ids,
        )
        if accepted_proposal_ids
        else []
    )
    # (block id, mark key, source), the rule's marks in row order, then the proposals'.
    marks: list[tuple[str, str, str]] = [
        (block_id, key, "rule") for block_id, key in detection.marks()
    ]
    for proposal in accepted:
        assert proposal.break_block is not None  # an acceptable proposal has a break block
        marks.append((proposal.break_block.row.id, SCENE_BREAK_AFTER, "proposal"))
    wanted: dict[str, dict[str, bool]] = {}
    already: set[tuple[str, str]] = set()
    for block_id, key, _source in marks:
        if key in rows[block_id].marks:
            already.add((block_id, key))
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
                "source": source,
            }
            for block_id, key, source in marks
        ],
    }
