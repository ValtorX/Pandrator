"""An LLM pass proposes unmarked scene breaks for the user to accept one by one.

A background job (``scene_breaks.propose``) reads the active plan's rows, optionally
a chapter range, in batches and asks the app's configured LLM which rows open a new
scene. It stores only ids, ordinals and the model's reasons in its result, with the
plan revision they were made on; it writes no mark and no pause. The preview lists
the latest job's proposals beside the rule's openings, and an apply marks only the
proposals the caller accepts (``scene_break_after`` on the block before the opening).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.scene_breaks import (
    SCENE_BREAK_AFTER,
    SCENE_HEADING,
    SceneBreakDetection,
    SceneRow,
    break_blocks,
    detect_scene_breaks,
    is_separator_line,
)

from ..cast.scene_break_rows import MarkedRow, active_revision_id, marked_heading_ids, read_rows
from ..db import models as m

PROPOSE_JOB_KIND = "scene_breaks.propose"
PROPOSE_USAGE_STAGE = "scene_break_proposals"

# Job statuses that mean a request is still in flight.
ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "cancel_requested"})
CANCELLED_JOB_STATUSES = frozenset({"canceled"})

# About this many rows the model may name per request, with a few rows before them for context.
BATCH_ROWS = 60
# A request also closes before the row text it carries (each row clipped to ROW_TEXT_CHARS,
# context rows not counted) would pass this many characters, so a book of long paragraphs
# never sends a request of tens of thousands of characters; it always holds one nameable row.
BATCH_CHARS = 24000
CONTEXT_ROWS = 4
ROW_TEXT_CHARS = 1200
REASON_CHARS = 300
# An unusable reply (invalid JSON, unknown ids) is retried once with the error appended.
REPLY_ATTEMPTS = 2

ProposalSkip = Literal["break_already_marked", "after_chapter_title", "first_block"]
ProposalSetStatus = Literal["none", "running", "succeeded", "failed", "canceled", "stale"]

NO_PROVIDER_MESSAGE = (
    "No enabled LLM provider with a default model is configured. Configure an enabled LLM "
    "provider and default model under Providers, then ask for scene-break proposals again."
)
PLAN_CHANGED_MESSAGE = (
    "The speech plan changed after the proposals were requested. Ask for scene-break "
    "proposals again."
)
PROPOSALS_CHANGED_MESSAGE = (
    "An accepted proposal is not a current, acceptable proposal of that finished request: "
    "it was not proposed, the request has not succeeded, or the speech plan changed since. "
    "Preview the scene breaks again (and ask for proposals again if the speech plan "
    "changed), then apply the proposals you accept."
)
PROPOSALS_SUPERSEDED_MESSAGE = (
    "The proposal request {named} is not the latest one{latest}: a newer request replaced its "
    "list. Preview the scene breaks again and apply the proposals of the latest "
    "proposal_set.job_id."
)

SYSTEM_PROMPT = (
    "You help prepare a book for audiobook narration. You are given consecutive rows of the "
    "book, each with an ordinal, and a few rows of context before them. Find the rows that "
    "OPEN A NEW SCENE: the first row after a time skip, a change of place, or a change of "
    "point of view or viewpoint character, where the story visibly starts somewhere or "
    "somewhen else. Do not name rows that continue the same scene, rows inside a "
    "conversation, chapter titles, separator lines such as '* * *', or rows marked with a "
    'kind other than a plain paragraph. Name only ordinals from "rows" that are not '
    "marked with a kind; never name a context row. A row marked scene_heading already opens a "
    "scene, and the row after it belongs to that scene: never name either. Prefer missing a doubtful break to "
    "inventing one. Reply with a JSON object only, in this shape: "
    '{"openings": [{"ordinal": 12, "reason": "a short reason"}]}. Use an empty list '
    "when no row opens a new scene."
)


class SceneBreakProposalsChanged(Exception):
    """An accepted proposal is not a current, acceptable proposal of the named job."""

    code = "scene_break_proposals_changed"


class SceneBreakProposalsRunning(Exception):
    """A proposal request for the session is already queued or running."""

    code = "scene_break_proposals_running"

    def __init__(self, job_id: str) -> None:
        super().__init__(
            f"A scene-break proposal request is already running (job {job_id}). Wait for it to "
            "finish (or cancel it), then preview the scene breaks to see its proposals."
        )
        self.job_id = job_id


class LlmProviderRequired(Exception):
    """No enabled LLM provider with a default model is configured."""

    code = "llm_provider_required"


# ---------------------------------------------------------------------------
# Chapters and batches


def chapter_ranges(rows: Sequence[SceneRow]) -> list[tuple[int, int]]:
    """Each chapter's half-open index range in ``rows``.

    Chapter k starts at the k-th ``chapter_marker`` row; rows before the first marker
    belong to chapter 1. A book without a marker is one chapter.
    """

    starts = [index for index, row in enumerate(rows) if row.node_kind == "chapter_marker"]
    if len(starts) < 2:
        return [(0, len(rows))]
    bounds = [0, *starts[1:], len(rows)]
    return list(zip(bounds, bounds[1:], strict=False))


def chapters_message(count: int) -> str:
    return (
        f"This book has {count} chapter{'s' if count != 1 else ''}. Choose first_chapter and "
        f"last_chapter between 1 and {count}, with first_chapter not after last_chapter, or "
        "leave them out for the whole book."
    )


def resolve_range(
    rows: Sequence[SceneRow], first_chapter: int | None, last_chapter: int | None
) -> tuple[int, int, int]:
    """The requested chapter range as (first, last, chapter count); refuses one outside the book."""

    count = len(chapter_ranges(rows))
    first = 1 if first_chapter is None else int(first_chapter)
    last = count if last_chapter is None else int(last_chapter)
    if not 1 <= first <= last <= count:
        raise ValueError(chapters_message(count))
    return first, last, count


def reading_rows(rows: Iterable[SceneRow]) -> list[SceneRow]:
    """The rows the pass reads: a plan's rows without subtitle cues."""

    return [row for row in rows if row.node_kind != "subtitle_cue"]


def scene_heading_ids(rows: Sequence[MarkedRow], detection: SceneBreakDetection) -> frozenset[str]:
    """The rows that already open a scene as a heading: marked, of kind heading or found by the rule."""

    return frozenset(
        {
            *(
                item.row.id
                for item in rows
                if SCENE_HEADING in item.marks or item.row.node_kind == "heading"
            ),
            *(row.id for row in detection.headings),
            *(item.opening.id for item in detection.skipped if item.opening_kind == "heading"),
        }
    )


def is_candidate(row: SceneRow, scene_headings: frozenset[str] = frozenset()) -> bool:
    """Whether the model may name a row as an opening.

    A text row that is not a title, a separator or a heading that already opens a scene.
    """

    return (
        row.node_kind not in {"chapter_marker", "subtitle_cue", "heading"}
        and bool(row.text.strip())
        and not is_separator_line(row.text)
        and row.id not in scene_headings
    )


def _clip(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= ROW_TEXT_CHARS else line[: ROW_TEXT_CHARS - 1] + "…"


def _row_view(row: SceneRow, scene_headings: frozenset[str] = frozenset()) -> dict[str, Any]:
    view: dict[str, Any] = {"ordinal": row.ordinal, "text": _clip(row.text)}
    if row.node_kind == "chapter_marker":
        view["kind"] = "chapter_title"
    elif row.node_kind == "heading" or row.id in scene_headings:
        view["kind"] = "scene_heading"
    elif is_separator_line(row.text):
        view["kind"] = "separator"
    return view


@dataclass(frozen=True, slots=True)
class ProposalBatch:
    """One model request: the rows to read, the context before them and the ordinals it may name."""

    index: int
    first_ordinal: int
    last_ordinal: int
    valid: frozenset[int]
    request: dict[str, Any]


def proposal_batches(
    rows: Sequence[SceneRow],
    first_chapter: int,
    last_chapter: int,
    *,
    batch_rows: int = BATCH_ROWS,
    context_rows: int = CONTEXT_ROWS,
    batch_chars: int = BATCH_CHARS,
    scene_headings: frozenset[str] = frozenset(),
) -> list[ProposalBatch]:
    """Split the chapter range into requests of about ``batch_rows`` nameable rows each.

    A request also stops short of ``batch_chars`` characters of row text, but holds at
    least one nameable row.

    ``rows`` are the plan's rows in order without subtitle cues (``reading_rows``).
    Each request carries up to ``context_rows`` rows before its first row, which the
    model reads but may not name; none comes from before the range's first row. The rows in
    ``scene_headings`` are marked as scene headings and are not nameable.
    """

    ranges = chapter_ranges(rows)
    start, end = ranges[first_chapter - 1][0], ranges[last_chapter - 1][1]
    batches: list[ProposalBatch] = []
    index = start
    while index < end:
        stop, candidates, chars = index, 0, 0
        while stop < end and candidates < batch_rows:
            length = len(_clip(rows[stop].text))
            if candidates and chars + length > batch_chars:
                break
            chars += length
            candidates += is_candidate(rows[stop], scene_headings)
            stop += 1
        chunk = rows[index:stop]
        valid = frozenset(row.ordinal for row in chunk if is_candidate(row, scene_headings))
        if valid:
            batches.append(
                ProposalBatch(
                    index=len(batches) + 1,
                    first_ordinal=chunk[0].ordinal,
                    last_ordinal=chunk[-1].ordinal,
                    valid=valid,
                    request={
                        "context_before": [
                            _row_view(row, scene_headings)
                            for row in rows[max(start, index - context_rows) : index]
                        ],
                        "rows": [_row_view(row, scene_headings) for row in chunk],
                    },
                )
            )
        index = stop
    return batches


# ---------------------------------------------------------------------------
# The model's reply


class UnusableReply(ValueError):
    """The model's reply is not a JSON object naming valid openings."""


def parse_openings(raw: object, valid: frozenset[int]) -> list[tuple[int, str]]:
    """The (ordinal, reason) pairs a reply names, refusing invalid JSON and unknown ordinals."""

    from .speech_planning import _extract_json

    parsed, _note = _extract_json(raw)
    if parsed is None:
        raise UnusableReply("the reply was not a JSON object")
    openings = parsed.get("openings")
    if not isinstance(openings, list):
        raise UnusableReply('the reply has no "openings" list')
    found: dict[int, str] = {}
    unknown: list[str] = []
    for item in openings:
        ordinal = item.get("ordinal") if isinstance(item, dict) else item
        if isinstance(ordinal, str) and re.fullmatch(r"-?\d{1,9}", ordinal.strip()):
            ordinal = int(ordinal.strip())
        if isinstance(ordinal, bool) or not isinstance(ordinal, int):
            unknown.append(str(ordinal)[:20])
        elif ordinal not in valid:
            unknown.append(str(ordinal))
        elif ordinal not in found:
            reason = item.get("reason") if isinstance(item, dict) else ""
            found[ordinal] = " ".join(str(reason or "").split())[:REASON_CHARS]
    if unknown:
        raise UnusableReply(
            "these ordinals are not rows you may name: " + ", ".join(sorted(set(unknown))[:20])
        )
    return sorted(found.items())


# ---------------------------------------------------------------------------
# The job


def run_scene_break_proposals(handlers, payload, progress, cancel_event) -> dict[str, Any]:
    """Ask the configured LLM for scene openings, batch by batch; no transaction spans a call.

    Returns the job's result: the proposals (segment id, ordinal, reason) with the plan
    revision, model and range they were made on. A cancelled run stores none.
    """
    from pandrator.logic.llm_handler import chat_completion_with_metadata

    from ..providers.provider_settings import build_llm_settings
    from ..providers.tts_optimization import OptimizationUsage

    session_id = str(payload["session_id"])
    revision_id = str(payload["plan_revision_id"])
    with handlers.database.snapshot_session() as session:
        if active_revision_id(session, session_id) != revision_id:
            raise ValueError(PLAN_CHANGED_MESSAGE)
        marked_rows = read_rows(session, revision_id)
    rows = reading_rows(item.row for item in marked_rows)
    first, last, count = resolve_range(
        rows, payload.get("first_chapter"), payload.get("last_chapter")
    )
    # The model is told which rows already open a scene as a heading, and may not name them.
    detection = detect_scene_breaks(
        (item.row for item in marked_rows), marked_headings=marked_heading_ids(marked_rows)
    )
    headings = scene_heading_ids(marked_rows, detection)
    batches = proposal_batches(rows, first, last, scene_headings=headings)
    llm_settings, model_name = build_llm_settings(
        handlers.database,
        handlers.paths,
        requested_model="",
        request_timeout_seconds=600,
        session_id=session_id,
    )
    by_ordinal = {row.ordinal: row for row in rows}
    usage = OptimizationUsage()
    proposals: list[dict[str, Any]] = []
    try:
        for batch in batches:
            if cancel_event.is_set():
                return {"cancelled": True}
            progress(
                (batch.index - 1) / len(batches),
                f"Read {batch.index - 1} of {len(batches)} batches of rows",
            )
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(batch.request, ensure_ascii=False)},
            ]
            error = ""
            found: list[tuple[int, str]] | None = None
            for _attempt in range(REPLY_ATTEMPTS):
                if cancel_event.is_set():
                    return {"cancelled": True}
                response = chat_completion_with_metadata(
                    messages=messages,
                    model_name=model_name,
                    llm_settings=llm_settings,
                    cancel_event=cancel_event,
                )
                usage.add(response)
                raw = response if isinstance(response, str) else getattr(response, "content", "")
                if not str(raw or "").strip():
                    # The provider gave nothing back (the model could not be resolved, or the
                    # provider failed after its own retries): asking again would not help.
                    if cancel_event.is_set():
                        return {"cancelled": True}
                    raise ValueError(
                        f"The provider returned no reply for batch {batch.index} of "
                        f"{len(batches)}. Check the provider, its credentials and the default "
                        "model under Providers, then ask again. No proposals were stored."
                    )
                try:
                    found = parse_openings(raw, batch.valid)
                    break
                except UnusableReply as problem:
                    error = str(problem)
                    messages = [
                        *messages[:2],
                        {"role": "assistant", "content": str(raw or "")[:4000]},
                        {
                            "role": "user",
                            "content": (
                                f"That reply was unusable: {error}. Reply again with only the "
                                'JSON object {"openings": [{"ordinal": n, "reason": "..."}]}, '
                                "naming only ordinals of the rows you were given."
                            ),
                        },
                    ]
            if found is None:
                raise ValueError(
                    f"The model's reply for batch {batch.index} of {len(batches)} (rows "
                    f"{batch.first_ordinal} to {batch.last_ordinal}) was unusable twice: "
                    f"{error}. No proposals were stored. Ask again, or pick another default "
                    "model under Providers."
                )
            proposals.extend(
                {"segment_id": by_ordinal[ordinal].id, "ordinal": ordinal, "reason": reason}
                for ordinal, reason in found
            )
    finally:
        # Cost is recorded for every call made, whether or not the run finished.
        handlers.usage.record(
            session_id,
            PROPOSE_USAGE_STAGE,
            {
                "model_name": model_name,
                "llm_provider_configs": llm_settings.provider_configs,
            },
            usage,
            job_id=payload.get("_job_id"),
        )
    progress(1.0, f"Found {len(proposals)} proposed scene openings; nothing was marked")
    return {
        "plan_revision_id": revision_id,
        "model": model_name,
        "first_chapter": first,
        "last_chapter": last,
        "chapter_count": count,
        "batches": len(batches),
        "proposals": sorted(proposals, key=lambda item: item["ordinal"]),
    }


def require_llm_provider(database: Any, paths: Any, session_id: str) -> None:
    """Refuse (``LlmProviderRequired``) when the app has no usable LLM provider and model.

    The provider module's own message is kept: it says what to configure. Call it before a
    write transaction opens, because it resolves credentials (keyring or file).
    """
    from ..providers.provider_settings import build_llm_settings

    try:
        build_llm_settings(
            database, paths, requested_model="", request_timeout_seconds=600, session_id=session_id
        )
    except ValueError as error:
        raise LlmProviderRequired(str(error).strip() or NO_PROVIDER_MESSAGE) from error


def queue_scene_break_proposals(
    jobs: Any,
    session: Session,
    session_id: str,
    first_chapter: int | None,
    last_chapter: int | None,
) -> dict[str, Any]:
    """Check the request, then queue the proposal job; nothing else is written.

    Refuses a project without a speech plan (``NoSpeechPlan``), a chapter range outside the
    book (``ValueError``) and a request already queued or running
    (``SceneBreakProposalsRunning``). The caller checks the LLM provider first
    (``require_llm_provider``), outside any write transaction.
    """
    revision_id = active_revision_id(session, session_id)
    rows = reading_rows(item.row for item in read_rows(session, revision_id))
    first, last, _count = resolve_range(rows, first_chapter, last_chapter)
    running = running_proposal_job(session, session_id)
    if running is not None:
        raise SceneBreakProposalsRunning(running.id)
    job = jobs.enqueue_in_session(
        session,
        PROPOSE_JOB_KIND,
        {
            "session_id": session_id,
            "plan_revision_id": revision_id,
            "first_chapter": first,
            "last_chapter": last,
        },
        session_id=session_id,
        resource_keys=[f"session:{session_id}:scene-break-proposals"],
        max_attempts=1,
    )
    return {"job_id": job.id, "status": str(job.status or "queued")}


# ---------------------------------------------------------------------------
# What the preview and the apply read


@dataclass(frozen=True, slots=True)
class Proposal:
    """A proposed opening, the block before it and whether it can be accepted."""

    opening: SceneRow
    reason: str
    break_block: MarkedRow | None
    skipped: ProposalSkip | None

    @property
    def acceptable(self) -> bool:
        return self.skipped is None


def acceptable_proposals(
    rows: Sequence[MarkedRow], detection: SceneBreakDetection, result: dict[str, Any] | None
) -> tuple[list[Proposal], int]:
    """The job result's proposals in row order, each judged against the current rows.

    The break block is the nearest earlier row that is not a separator row. A proposal for
    an opening the rule already lists, for a chapter title, for a row that carries the heading
    mark or is of kind heading, or for the row right after any of these (the scene that
    row opens) is dropped (counted, not listed). One whose break block is nothing, a chapter
    title or a block that already carries a scene break is listed with its reason and cannot
    be accepted.
    """

    by_id = {item.row.id: item for item in rows}
    scene_rows = [item.row for item in rows]
    before: dict[str, MarkedRow | None] = {}
    for row, earlier in break_blocks(scene_rows, lambda row: is_separator_line(row.text)):
        before[row.id] = None if earlier is None else by_id[earlier.id]
    rule_openings = {
        *(row.id for row in detection.headings),
        *(row.id for row in detection.separators),
        *(item.opening.id for item in detection.skipped),
        *(item.opening.id for item in detection.breaks),
    }
    # Rows that already open a scene: the rule's openings and every marked heading row.
    openings = rule_openings | scene_heading_ids(rows, detection)
    after_opening: set[str] = set()
    adjacent: SceneRow | None = None
    for row in scene_rows:
        if row.node_kind == "subtitle_cue":
            continue
        if adjacent is not None and adjacent.id in openings:
            after_opening.add(row.id)
        adjacent = row
    kept: list[Proposal] = []
    dropped = 0
    seen: set[str] = set()
    raw = (result or {}).get("proposals")
    for entry in raw if isinstance(raw, list) else []:
        segment_id = str(entry.get("segment_id") or "") if isinstance(entry, dict) else ""
        item = by_id.get(segment_id)
        if (
            item is None
            or segment_id in seen
            or segment_id in openings
            or segment_id in after_opening
            or item.row.node_kind in {"chapter_marker", "subtitle_cue"}
        ):
            dropped += 1
            continue
        seen.add(segment_id)
        block = before.get(segment_id)
        skipped: ProposalSkip | None = None
        if block is None:
            skipped = "first_block"
        elif block.row.node_kind == "chapter_marker":
            skipped = "after_chapter_title"
        elif SCENE_BREAK_AFTER in block.marks:
            skipped = "break_already_marked"
        kept.append(Proposal(item.row, str(entry.get("reason") or ""), block, skipped))
    return sorted(kept, key=lambda proposal: proposal.opening.ordinal), dropped


def latest_proposal_job(session: Session, session_id: str) -> m.Job | None:
    """The session's most recent proposal job, whatever its status."""

    return session.scalars(
        select(m.Job)
        .where(m.Job.kind == PROPOSE_JOB_KIND, m.Job.session_id == session_id)
        .order_by(m.Job.created_at.desc(), m.Job.id.desc())
        .limit(1)
    ).first()


def running_proposal_job(session: Session, session_id: str) -> m.Job | None:
    """A proposal job of the session that is queued or running, if any."""

    return session.scalars(
        select(m.Job)
        .where(
            m.Job.kind == PROPOSE_JOB_KIND,
            m.Job.session_id == session_id,
            m.Job.status.in_(ACTIVE_JOB_STATUSES),
        )
        .order_by(m.Job.created_at.desc())
        .limit(1)
    ).first()


@dataclass(frozen=True, slots=True)
class ProposalState:
    """The latest proposal job as the preview shows it, with the proposals it made."""

    proposal_set: dict[str, Any]
    proposals: list[Proposal]
    dropped: int


def _set(
    status: ProposalSetStatus,
    message: str,
    job: m.Job | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = result or {}
    return {
        "job_id": job.id if job is not None else None,
        "status": status,
        "message": message,
        "model": result.get("model") or None,
        "plan_revision_id": result.get("plan_revision_id") or None,
        "first_chapter": result.get("first_chapter"),
        "last_chapter": result.get("last_chapter"),
        "chapter_count": result.get("chapter_count"),
    }


def _ended(message: str | None) -> str:
    """A job's message as a sentence: ending in a full stop, or saying there was none."""

    text = (message or "").strip()
    if not text:
        return "no message was given."
    return text if text[-1] in ".!?" else text + "."


def proposal_state(
    session: Session,
    session_id: str,
    revision_id: str,
    rows: Sequence[MarkedRow],
    detection: SceneBreakDetection,
) -> ProposalState:
    """The latest proposal job's state and, when it succeeded on this revision, its proposals."""

    job = latest_proposal_job(session, session_id)
    if job is None:
        return ProposalState(
            _set(
                "none",
                "No scene-break proposals have been asked for yet. Suggest breaks to have the "
                "configured LLM propose openings the rule does not find.",
            ),
            [],
            0,
        )
    status = str(job.status or "")
    if status in ACTIVE_JOB_STATUSES:
        detail = f": {job.progress_detail}" if job.progress_detail else ""
        doing = "is queued, waiting for a worker" if status == "queued" else "is being made"
        return ProposalState(
            _set(
                "running",
                f"The proposal request {doing} (job {job.id}){detail}. Preview again when the "
                "request has finished, or cancel it.",
                job,
            ),
            [],
            0,
        )
    if status in CANCELLED_JOB_STATUSES:
        return ProposalState(
            _set(
                "canceled",
                "The last proposal request was cancelled, so there are no proposals. Ask again.",
                job,
            ),
            [],
            0,
        )
    if status != "succeeded":
        return ProposalState(
            _set(
                "failed",
                f"The last proposal request failed: {_ended(job.error_message)} "
                "Ask again, or pick another default model under Providers.",
                job,
            ),
            [],
            0,
        )
    result = job.result_json if isinstance(job.result_json, dict) else {}
    if result.get("plan_revision_id") != revision_id:
        return ProposalState(
            _set(
                "stale",
                "The last proposal request was made on an earlier speech plan revision, so its "
                "proposals no longer apply. Ask again.",
                job,
                result,
            ),
            [],
            0,
        )
    proposals, dropped = acceptable_proposals(rows, detection, result)
    acceptable = sum(proposal.acceptable for proposal in proposals)
    message = (
        f"{len(proposals)} proposed opening{'s' if len(proposals) != 1 else ''}, "
        f"{acceptable} acceptable."
        if proposals
        else "The model found no unmarked scene openings in the requested chapters."
    )
    return ProposalState(_set("succeeded", message, job, result), proposals, dropped)


def accepted_proposals(
    session: Session,
    session_id: str,
    revision_id: str,
    rows: Sequence[MarkedRow],
    detection: SceneBreakDetection,
    proposal_job_id: str,
    accepted: Sequence[str],
) -> list[Proposal]:
    """The accepted proposals of a finished job, refusing any that is not acceptable now.

    The job must be this session's latest proposal request, have succeeded and have been
    made on the active revision; every accepted id must be one of its acceptable proposals'
    opening ids.
    """

    job = session.get(m.Job, proposal_job_id) if proposal_job_id else None
    if (
        job is None
        or job.kind != PROPOSE_JOB_KIND
        or job.session_id != session_id
        or job.status != "succeeded"
        or not isinstance(job.result_json, dict)
        or job.result_json.get("plan_revision_id") != revision_id
    ):
        raise SceneBreakProposalsChanged(PROPOSALS_CHANGED_MESSAGE)
    latest = latest_proposal_job(session, session_id)
    if latest is not None and latest.id != job.id:
        raise SceneBreakProposalsChanged(
            PROPOSALS_SUPERSEDED_MESSAGE.format(
                named=f"(job {job.id})", latest=f" (job {latest.id})"
            )
        )
    proposals, _dropped = acceptable_proposals(rows, detection, job.result_json)
    acceptable = {proposal.opening.id: proposal for proposal in proposals if proposal.acceptable}
    if any(opening_id not in acceptable for opening_id in accepted):
        raise SceneBreakProposalsChanged(PROPOSALS_CHANGED_MESSAGE)
    return [acceptable[opening_id] for opening_id in dict.fromkeys(accepted)]
