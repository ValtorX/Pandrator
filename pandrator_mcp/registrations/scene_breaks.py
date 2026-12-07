"""Flat native MCP signatures for marking a voiced book's scene breaks."""

from typing import Annotated, Any

from pydantic import Field

from ..schemas.scene_breaks import MarkSceneBreaksInput, PreviewSceneBreaksInput
from ..tools.scene_breaks import mark_scene_breaks, preview_scene_breaks


def register_scene_break_tools(
    server, runtime, validated_call, *, read_only, write_action
) -> None:
    @server.tool(name="pandrator_preview_scene_breaks", title="Preview scene breaks",
                 annotations=read_only)
    def preview_scene_breaks_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
    ) -> dict[str, Any]:
        """List the scene breaks found in the active speech plan; writes nothing.

        Separator rows (ornament lines such as * * *) and heading-style rows (short lines such
        as "Saturday Afternoon — Anna") open a scene. Lists each heading, each block that gets
        the scene break, each separator row and each opening skipped (first block, after a
        chapter title), with already_marked flags and the detection_hash to apply.
        """
        return validated_call(preview_scene_breaks, runtime, PreviewSceneBreaksInput, {key: value for key, value in locals().items() if key in PreviewSceneBreaksInput.model_fields})

    @server.tool(name="pandrator_mark_scene_breaks", title="Mark previewed scene breaks",
                 annotations=write_action)
    def mark_scene_breaks_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        detection_hash: Annotated[str, Field(min_length=1, max_length=128)],
        idempotency_key: Annotated[str, Field(
            min_length=8, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"
        )],
    ) -> dict[str, Any]:
        """Mark the previewed scene breaks and headings in place, fenced by the preview's hash.

        Every block keeps its id, takes, take reuse and adopted speaker plan, and no plan
        revision is made; the next assembly applies scene_silence_ms after each break block
        and scene_heading_silence_ms after each heading. Marking clears the revision's speech
        plan review, which is given again by reviewing it. A stale hash is refused with
        scene_breaks_changed: preview again. Clear a wrong mark with the segment update tools'
        scene_break_after or scene_heading set to false.
        """
        return validated_call(mark_scene_breaks, runtime, MarkSceneBreaksInput, {key: value for key, value in locals().items() if key in MarkSceneBreaksInput.model_fields})
