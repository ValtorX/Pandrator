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
        """Preview separators, spaced dash headings and proposed openings. Use detection_hash to mark them."""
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
        """Send book text to the configured model for suggestions. May cost money. Preview when done."""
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
        """Apply the preview, except skip_openings. Only accepted_proposals use the proposal job. Review and assemble again."""
        values = {
            key: value
            for key, value in locals().items()
            if key in MarkSceneBreaksInput.model_fields
        }
        for optional in ("accepted_proposals", "skip_openings"):
            if values.get(optional) is None:
                values.pop(optional, None)
        return validated_call(mark_scene_breaks, runtime, MarkSceneBreaksInput, values)
