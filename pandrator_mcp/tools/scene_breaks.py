"""Preview, propose and mark a voiced book's scene breaks in place."""

from __future__ import annotations

from typing import Any

from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..results import ToolOutcome
from ..schemas.scene_breaks import (
    MarkSceneBreaksInput,
    PreviewSceneBreaksInput,
    ProposeSceneBreaksInput,
)
from ..work_mapping import application_work_reference

_PREVIEW_KEYS = (
    "session_id",
    "plan_revision_id",
    "detection_hash",
    "counts",
    "headings",
    "breaks",
    "separators",
    "skipped",
    "unmatched_headings",
    "proposals",
    "proposal_set",
)
# The most segment ids one pandrator_list_generation_segments call takes.
_LISTED_SEGMENTS_MAX = 100
_APPLY_KEYS = (
    "session_id",
    "plan_revision_id",
    "detection_hash",
    "written_count",
    "already_set_count",
    "skipped_count",
    "marks",
)


def preview_scene_breaks(runtime: McpRuntime, arguments: PreviewSceneBreaksInput) -> ToolOutcome:
    payload = runtime.require_application().preview_scene_breaks(arguments.session_id)
    result: dict[str, Any] = {key: payload[key] for key in _PREVIEW_KEYS if key in payload}
    counts = result.get("counts") or {}
    proposal_set = result.get("proposal_set") or {}
    actions = []
    if proposal_set.get("status") == "running" and proposal_set.get("job_id"):
        actions.append(
            NextAction(
                tool="pandrator_get_work",
                arguments={"work_id": proposal_set["job_id"]},
                reason="A scene-break proposal request is still running; preview again once it ends.",
            )
        )
    if counts.get("manual_pause_overrides"):
        # The flagged blocks, each once, as many as one listing takes.
        every_flagged = list(
            dict.fromkeys(
                str(item["segment_id"])
                for item in [*(payload.get("headings") or []), *(payload.get("breaks") or [])]
                if item.get("manual_pause_overrides")
            )
        )
        flagged = every_flagged[:_LISTED_SEGMENTS_MAX]
        listed_note = (
            f" The listing names the first {len(flagged)} of them."
            if len(every_flagged) > len(flagged)
            else ""
        )
        list_arguments: dict[str, Any] = {
            "session_id": arguments.session_id,
            "fields": ["scene_break_after", "scene_heading", "silence_after_ms"],
        }
        if flagged:
            list_arguments["segment_ids"] = flagged
        actions.append(
            NextAction(
                tool="pandrator_list_generation_segments",
                arguments=list_arguments,
                reason=(
                    f"{counts['manual_pause_overrides']} heading or break block(s) carry a manual "
                    "pause (manual_pause_overrides in the preview), which wins over a scene mark: "
                    "the mark has no effect until that block's manual pause is cleared "
                    "(clear_silence_after on the segment update tools)." + listed_note
                ),
            )
        )
    if counts.get("to_mark") or counts.get("proposals_acceptable"):
        mark_arguments: dict[str, Any] = {
            "session_id": arguments.session_id,
            "detection_hash": result.get("detection_hash"),
        }
        if counts.get("proposals_acceptable") and proposal_set.get("job_id"):
            mark_arguments["proposal_job_id"] = proposal_set["job_id"]
        # Cleared on purpose: skipped, as the web dialog starts them unticked.
        cleared_openings = list(
            dict.fromkeys(
                [
                    *(
                        str(item["segment_id"])
                        for item in payload.get("headings") or []
                        if item.get("cleared")
                    ),
                    *(
                        str(item["opening_segment_id"])
                        for item in payload.get("breaks") or []
                        if item.get("cleared")
                    ),
                ]
            )
        )
        if cleared_openings:
            mark_arguments["skip_openings"] = cleared_openings
        actions.append(
            NextAction(
                tool="pandrator_mark_scene_breaks",
                arguments=mark_arguments,
                reason=(
                    "Mark the listed scene breaks and headings in place, with a fresh idempotency "
                    "key, once the list reads right; a wrong mark is cleared afterwards per block. "
                    "Items with cleared: true were cleared on purpose: their openings are in "
                    "skip_openings here; take an opening out of it to mark it again. "
                    "Proposals are never marked unless named: pass the segment_id of each "
                    "acceptable proposal you accept in accepted_proposals."
                ),
            )
        )
    return ToolOutcome(result={"schema_version": "1", **result}, next_actions=actions)


def propose_scene_breaks(runtime: McpRuntime, arguments: ProposeSceneBreaksInput) -> ToolOutcome:
    try:
        payload = runtime.require_application().propose_scene_breaks(
            arguments.session_id,
            first_chapter=arguments.first_chapter,
            last_chapter=arguments.last_chapter,
            idempotency_key=arguments.idempotency_key,
        )
    except PandratorMcpError as error:
        if error.details.get("downstream_code") == "scene_break_proposals_running":
            error.next_actions = [
                NextAction(
                    tool="pandrator_preview_scene_breaks",
                    arguments={"session_id": arguments.session_id},
                    reason=(
                        "A proposal request is already running; its job is in the preview's "
                        "proposal_set. Wait for it, then preview."
                    ),
                )
            ]
        elif error.code == "application_response_timeout":
            error.next_actions = [
                NextAction(
                    tool="pandrator_propose_scene_breaks",
                    arguments=arguments.model_dump(mode="json"),
                    reason="Replay this request with the same range and idempotency key.",
                )
            ]
        raise
    job_id = str(payload.get("job_id") or "")
    work = application_work_reference({"job_id": job_id, "state": payload.get("status")})
    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": arguments.session_id,
            "job_id": job_id,
            "status": payload.get("status"),
        },
        work=work,
        next_actions=[
            NextAction(
                tool="pandrator_get_work",
                arguments={"work_id": job_id},
                reason=(
                    "Follow the proposal job; it asks the app's configured LLM provider, which "
                    "may cost, and writes no mark and no pause."
                ),
            ),
            NextAction(
                tool="pandrator_preview_scene_breaks",
                arguments={"session_id": arguments.session_id},
                reason=(
                    "Once the job has succeeded, preview lists its proposals beside the rule's "
                    "openings; mark only the ones to accept."
                ),
            ),
        ],
    )


def mark_scene_breaks(runtime: McpRuntime, arguments: MarkSceneBreaksInput) -> ToolOutcome:
    try:
        payload = runtime.require_application().apply_scene_breaks(
            arguments.session_id,
            detection_hash=arguments.detection_hash,
            idempotency_key=arguments.idempotency_key,
            proposal_job_id=arguments.proposal_job_id,
            accepted_proposals=arguments.accepted_proposals,
            skip_openings=arguments.skip_openings,
        )
    except PandratorMcpError as error:
        if error.details.get("downstream_code") in {
            "scene_breaks_changed",
            "scene_break_proposals_changed",
        }:
            error.next_actions = [
                NextAction(
                    tool="pandrator_preview_scene_breaks",
                    arguments={"session_id": arguments.session_id},
                    reason=(
                        "Preview the scene breaks again and apply the detection_hash it returns "
                        "(ask for proposals again if the speech plan changed)."
                    ),
                )
            ]
        elif error.code == "application_response_timeout":
            error.next_actions = [
                NextAction(
                    tool="pandrator_mark_scene_breaks",
                    arguments=arguments.model_dump(mode="json"),
                    reason="Replay this request with the same detection hash and idempotency key.",
                )
            ]
        raise
    result = {key: payload[key] for key in _APPLY_KEYS if key in payload}
    return ToolOutcome(
        result={"schema_version": "1", **result},
        next_actions=[
            NextAction(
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
            )
        ],
    )
