"""Flat native MCP signatures for marking a voiced book's scene breaks."""

from typing import Annotated, Any

from pydantic import Field

from ..schemas.scene_breaks import (
    MarkSceneBreaksInput,
    PreviewSceneBreaksInput,
    ProposeSceneBreaksInput,
)
from ..tools.scene_breaks import mark_scene_breaks, preview_scene_breaks, propose_scene_breaks


def register_scene_break_tools(server, runtime, validated_call, *, read_only, write_action) -> None:
    @server.tool(
        name="pandrator_preview_scene_breaks", title="Preview scene breaks", annotations=read_only
    )
    def preview_scene_breaks_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
    ) -> dict[str, Any]:
        """List the scene breaks found in the active speech plan; writes nothing.

        Separator rows (ornament lines such as * * *) and heading-style rows open a scene. In
        place the rule finds only headings with a spaced dash between a time or place and a name
        ("Saturday Afternoon — Anna"); an undashed heading such as "Three days later" is marked
        only when a book is prepared, and one marked earlier that the rule does not find is
        listed in unmatched_headings. Lists each heading, each block that gets the scene break,
        each separator row and each opening skipped (first block, after a chapter title, or a
        heading row continuing the heading above), with already_marked, cleared (stored false:
        cleared on purpose) and manual_pause_overrides flags (a manual pause wins over a mark, so
        the mark has no effect until that pause is cleared) and the detection_hash to apply. Also lists
        the latest pandrator_propose_scene_breaks request's proposals (each with its opening,
        the break block before it, the model's reason and a skipped reason where it cannot be
        accepted) and proposal_set (job_id, status, model, chapter range, message).
        """
        return validated_call(
            preview_scene_breaks,
            runtime,
            PreviewSceneBreaksInput,
            {
                key: value
                for key, value in locals().items()
                if key in PreviewSceneBreaksInput.model_fields
            },
        )

    @server.tool(
        name="pandrator_propose_scene_breaks",
        title="Propose scene breaks",
        annotations=write_action,
    )
    def propose_scene_breaks_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        idempotency_key: Annotated[
            str, Field(min_length=8, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$")
        ],
        first_chapter: Annotated[int | None, Field(ge=1, le=100000)] = None,
        last_chapter: Annotated[int | None, Field(ge=1, le=100000)] = None,
    ) -> dict[str, Any]:
        """Queue a job that asks the app's configured LLM to propose unmarked scene breaks.

        For a book whose scenes change with no marker. The job reads the active speech plan's
        rows (optionally chapters first_chapter..last_chapter, 1-based) with the provider and
        default model set under Providers. The rows' text (up to 1,200 characters a row) is sent
        to that third-party provider, which is used and may cost; the job writes no mark and no
        pause. Chapter k starts at the k-th chapter title row, rows before the first belong to
        chapter 1, and a book without chapter titles is one chapter. A new request replaces the
        listed proposals (only the latest request is listed), so mark the ones you want before
        asking for another range. Follow the returned work reference, then preview: the proposals sit beside the
        rule's openings, and pandrator_mark_scene_breaks marks only those named in
        accepted_proposals. Refused when no provider or default model is configured
        (llm_provider_required), the range is outside the book, or a request is already running.
        """
        return validated_call(
            propose_scene_breaks,
            runtime,
            ProposeSceneBreaksInput,
            {
                key: value
                for key, value in locals().items()
                if key in ProposeSceneBreaksInput.model_fields
            },
        )

    @server.tool(
        name="pandrator_mark_scene_breaks",
        title="Mark previewed scene breaks",
        annotations=write_action,
    )
    def mark_scene_breaks_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        detection_hash: Annotated[str, Field(min_length=1, max_length=128)],
        idempotency_key: Annotated[
            str, Field(min_length=8, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$")
        ],
        proposal_job_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        accepted_proposals: Annotated[list[str] | None, Field(max_length=5000)] = None,
        skip_openings: Annotated[list[str] | None, Field(max_length=20000)] = None,
    ) -> dict[str, Any]:
        """Mark the previewed scene breaks and headings in place, fenced by the preview's hash.

        Every block keeps its id, takes, take reuse and adopted speaker plan, and no plan
        revision is made; the next assembly applies scene_silence_ms after each break block
        and scene_heading_silence_ms after each heading. Marking clears the revision's speech
        plan review, which is given again by reviewing it. A stale hash is refused with
        scene_breaks_changed: preview again. Clear a wrong mark with the segment update tools'
        scene_break_after or scene_heading set to false; a cleared mark is listed again by the
        next preview (cleared: true) and written again by a plain apply, so name the openings to
        leave alone in skip_openings (segment_id of a heading, separator or skipped opening of the
        preview; their marks are not written and the result lists them as skipped; an id that is
        not such an opening is refused: preview again). Proposals are marked only when named:
        pass the preview's proposal_set.job_id as proposal_job_id and the segment_id of each
        acceptable proposal to accept in accepted_proposals; the others change nothing. An
        accepted id that is not a current, acceptable proposal of the latest request, or that names
        an older request, refuses the whole call (scene_break_proposals_changed: preview again and
        pass the latest proposal_set.job_id) and writes nothing.
        """
        values = {
            key: value
            for key, value in locals().items()
            if key in MarkSceneBreaksInput.model_fields
        }
        for optional in ("accepted_proposals", "skip_openings"):
            if values.get(optional) is None:
                values.pop(optional, None)
        return validated_call(mark_scene_breaks, runtime, MarkSceneBreaksInput, values)
