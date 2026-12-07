"""Preview and mark a voiced book's scene breaks in place."""

from __future__ import annotations

from typing import Any

from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..results import ToolOutcome
from ..schemas.scene_breaks import MarkSceneBreaksInput, PreviewSceneBreaksInput

_PREVIEW_KEYS = (
    "session_id", "plan_revision_id", "detection_hash", "counts", "headings", "breaks",
    "separators", "skipped",
)
_APPLY_KEYS = (
    "session_id", "plan_revision_id", "detection_hash", "written_count", "already_set_count",
    "marks",
)


def preview_scene_breaks(runtime: McpRuntime, arguments: PreviewSceneBreaksInput) -> ToolOutcome:
    payload = runtime.require_application().preview_scene_breaks(arguments.session_id)
    result: dict[str, Any] = {key: payload[key] for key in _PREVIEW_KEYS if key in payload}
    counts = result.get("counts") or {}
    actions = []
    if counts.get("to_mark"):
        actions.append(NextAction(
            tool="pandrator_mark_scene_breaks",
            arguments={
                "session_id": arguments.session_id,
                "detection_hash": result.get("detection_hash"),
            },
            reason=(
                "Mark the listed scene breaks and headings in place, with a fresh idempotency "
                "key, once the list reads right; a wrong mark is cleared afterwards per block."
            ),
        ))
    return ToolOutcome(result={"schema_version": "1", **result}, next_actions=actions)


def mark_scene_breaks(runtime: McpRuntime, arguments: MarkSceneBreaksInput) -> ToolOutcome:
    try:
        payload = runtime.require_application().apply_scene_breaks(
            arguments.session_id,
            detection_hash=arguments.detection_hash,
            idempotency_key=arguments.idempotency_key,
        )
    except PandratorMcpError as error:
        if error.details.get("downstream_code") == "scene_breaks_changed":
            error.next_actions = [NextAction(
                tool="pandrator_preview_scene_breaks",
                arguments={"session_id": arguments.session_id},
                reason="Preview the scene breaks again and apply the detection_hash it returns.",
            )]
        elif error.code == "application_response_timeout":
            error.next_actions = [NextAction(
                tool="pandrator_mark_scene_breaks",
                arguments=arguments.model_dump(mode="json"),
                reason="Replay this request with the same detection hash and idempotency key.",
            )]
        raise
    result = {key: payload[key] for key in _APPLY_KEYS if key in payload}
    return ToolOutcome(
        result={"schema_version": "1", **result},
        next_actions=[NextAction(
            tool="pandrator_list_generation_segments",
            arguments={
                "session_id": arguments.session_id,
                "fields": ["scene_break_after", "scene_heading", "assembly_silence_after_ms"],
            },
            reason=(
                "Check the marks and the pauses they give; assemble or export again to hear "
                "them, since no take changed. Marking clears the revision's speech plan "
                "review, which is given again by reviewing it."
            ),
        )],
    )
