"""Scene breaks through MCP: the preview and mark tools, and the segment tools' mark fields.

The tools are called against the test application's routes, so they give the same
results as the routes; a mark set or cleared through the segment tools is written
in place, as the routes write it.
"""

from __future__ import annotations

import asyncio
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError

from pandrator.web.scene_break_marks import CHANGED_MESSAGE
from pandrator_mcp.clients.application import _unmodelled_conflict
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas.generation import (
    UpdateGenerationSegmentBatchItem,
    UpdateGenerationSegmentInput,
    UpdateGenerationSegmentsInput,
)
from pandrator_mcp.schemas.scene_breaks import MarkSceneBreaksInput, PreviewSceneBreaksInput
from pandrator_mcp.tools.generation import update_generation_segment, update_generation_segments
from pandrator_mcp.tools.scene_breaks import mark_scene_breaks, preview_scene_breaks
from tests.test_playlist_pause_projection import _pauses
from tests.test_scene_break_marks import (
    BREAKS,
    HEADINGS,
    PLAYLIST_BEFORE,
    PLAYLIST_MARKED,
    _assert_only_marks_changed,
    _ids,
    _marks,
    apply,
    preview,
)
from tests.test_scene_break_marks import book as book
from tests.test_segment_pause_edit import FlaskApplication, _block, _state

pytest_plugins = ("tests.test_performance_plans",)


class SceneApplication(FlaskApplication):
    """The segment calls of the pause tests, plus the two scene break calls."""

    def _post(self, path: str, body: dict[str, Any], key: str | None = None) -> dict[str, Any]:
        headers = dict(self.book["headers"])
        if key is not None:
            headers["Idempotency-Key"] = key
        response = self.book["client"].post(
            f"/api/v1/sessions/{self.book['session_id']}/scene-breaks/{path}",
            json=body,
            headers=headers,
        )
        error = (response.get_json() or {}).get("error") or {}
        if response.status_code == 409:
            raise _unmodelled_conflict(error, 409)
        if response.status_code != 200:
            raise PandratorMcpError("validation_error", str(error), details={"status": 422})
        return response.get_json()

    def preview_scene_breaks(self, session_id: str) -> dict[str, Any]:
        assert session_id == self.book["session_id"]
        return self._post("preview", {})

    def apply_scene_breaks(
        self, session_id: str, *, detection_hash: str, idempotency_key: str
    ) -> dict[str, Any]:
        assert session_id == self.book["session_id"]
        return self._post("apply", {"detection_hash": detection_hash}, idempotency_key)


def _runtime(application: Any) -> SimpleNamespace:
    return SimpleNamespace(require_application=lambda: application)


def test_tools_preview_and_mark_as_the_routes_do_and_the_segment_tools_clear(book):
    runtime = _runtime(SceneApplication(book))
    before = _state(book)
    previewed = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
    route = preview(book)
    assert previewed.result == {"schema_version": "1", **route}
    assert [action.tool for action in previewed.next_actions] == ["pandrator_mark_scene_breaks"]
    assert previewed.next_actions[0].arguments["detection_hash"] == route["detection_hash"]
    assert _state(book) == before

    marked = mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash=route["detection_hash"],
            idempotency_key=f"scene-mcp:{uuid.uuid4()}",
        ),
    )
    assert (marked.result["written_count"], marked.result["already_set_count"]) == (4, 0)
    assert [action.tool for action in marked.next_actions] == ["pandrator_list_generation_segments"]
    marked_ids = _ids(book, HEADINGS + BREAKS)
    _assert_only_marks_changed(before, _state(book), marked_ids)
    assert _pauses(book, generation_run_id=book["run_id"]) == PLAYLIST_MARKED
    # The route reports the same marks as already set; nothing more is written.
    again = apply(book, route["detection_hash"]).get_json()
    assert [(item["segment_id"], item["mark"]) for item in again["marks"]] == [
        (item["segment_id"], item["mark"]) for item in marked.result["marks"]
    ]
    assert again["already_set_count"] == 4
    after_preview = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
    assert after_preview.result["counts"]["to_mark"] == 0
    assert after_preview.next_actions == []

    # The single segment tool clears a break; the batch tool clears a heading.
    break_id, heading_id = book["segment_ids"][4], book["segment_ids"][5]
    cleared = update_generation_segment(
        runtime,
        UpdateGenerationSegmentInput(
            session_id=book["session_id"],
            segment_id=break_id,
            expected_revision=_block(book, break_id).revision,
            idempotency_key=str(uuid.uuid4()),
            scene_break_after=False,
        ),
    )
    assert cleared.result["id"] == break_id
    assert cleared.result["scene_break_after"] is False
    assert not cleared.warnings
    batch = update_generation_segments(
        runtime,
        UpdateGenerationSegmentsInput.model_validate(
            {
                "session_id": book["session_id"],
                "idempotency_key": f"scene-batch:{uuid.uuid4()}",
                "updates": [
                    {
                        "id": heading_id,
                        "revision": _block(book, heading_id).revision,
                        "changes": {"scene_heading": False},
                    }
                ],
            }
        ),
    )
    assert [(item["id"], item["scene_heading"]) for item in batch.result["items"]] == [
        (heading_id, False)
    ]
    after = _state(book)
    _assert_only_marks_changed(before, after, marked_ids)
    for block_id in (break_id, heading_id):
        assert after["blocks"][block_id] == before["blocks"][block_id]
    expected = list(PLAYLIST_MARKED)
    expected[4], expected[5] = PLAYLIST_BEFORE[4], PLAYLIST_BEFORE[5]
    assert _pauses(book, generation_run_id=book["run_id"]) == expected
    marks = _marks(book)
    assert marks[break_id] == {} and marks[heading_id] == {}

    # The single tool sets a mark in place again.
    update_generation_segment(
        runtime,
        UpdateGenerationSegmentInput(
            session_id=book["session_id"],
            segment_id=break_id,
            expected_revision=_block(book, break_id).revision,
            idempotency_key=str(uuid.uuid4()),
            scene_break_after=True,
        ),
    )
    assert _marks(book)[break_id] == {"scene_break_after": True}
    assert _state(book)["revisions"] == before["revisions"]


def test_a_stale_mark_names_the_preview_as_its_remedy(book):
    runtime = _runtime(SceneApplication(book))
    with pytest.raises(PandratorMcpError) as refused:
        mark_scene_breaks(
            runtime,
            MarkSceneBreaksInput(
                session_id=book["session_id"],
                detection_hash="sb1:stale",
                idempotency_key=f"scene-mcp:{uuid.uuid4()}",
            ),
        )
    assert refused.value.code == "state_conflict"
    assert str(refused.value) == CHANGED_MESSAGE
    assert refused.value.details["downstream_code"] == "scene_breaks_changed"
    assert [action.tool for action in refused.value.next_actions] == [
        "pandrator_preview_scene_breaks"
    ]


def test_tools_send_the_marks():
    sent: list[tuple[str, Any]] = []

    class Recording:
        def update_generation_segment(self, segment_id, **kwargs):
            sent.append(("single", kwargs["changes"]))
            return {"id": segment_id, "revision": 2}

        def update_generation_segments(self, session_id, **kwargs):
            sent.append(("batch", kwargs["updates"]))
            return {"items": []}

    runtime = _runtime(Recording())
    base = {
        "session_id": "session-1",
        "segment_id": "segment-1",
        "expected_revision": 1,
        "idempotency_key": "scene:1",
    }
    update_generation_segment(runtime, UpdateGenerationSegmentInput(**base, scene_break_after=True))
    update_generation_segment(runtime, UpdateGenerationSegmentInput(**base, scene_heading=False))
    update_generation_segments(
        runtime,
        UpdateGenerationSegmentsInput.model_validate(
            {
                "session_id": "session-1",
                "idempotency_key": "scene-batch:1",
                "updates": [
                    {"id": "a", "revision": 1, "changes": {"scene_break_after": False}},
                    {"id": "b", "revision": 1, "changes": {"scene_heading": True,
                                                           "silence_after_ms": 0}},
                ],
            }
        ),
    )
    assert sent == [
        ("single", {"scene_break_after": True}),
        ("single", {"scene_heading": False}),
        (
            "batch",
            [
                {"id": "a", "revision": 1, "changes": {"scene_break_after": False}},
                {"id": "b", "revision": 1,
                 "changes": {"scene_heading": True, "silence_after_ms": 0}},
            ],
        ),
    ]
    for field in ("scene_break_after", "scene_heading"):
        with pytest.raises(ValidationError, match="cannot be null"):
            UpdateGenerationSegmentBatchItem.model_validate(
                {"id": "a", "revision": 1, "changes": {field: None}}
            )


def test_mcp_lists_the_scene_break_tools_and_the_mark_fields():
    mcp = pytest.importorskip("mcp")
    from pandrator_mcp.context import build_runtime
    from pandrator_mcp.server import build_server
    from pandrator_mcp.settings import McpSettings

    async def listed():
        with tempfile.TemporaryDirectory() as directory:
            runtime = build_runtime(
                McpSettings(
                    target_name="unconfigured",
                    configuration_path=Path(directory) / "missing-targets.json",
                )
            )
            async with mcp.Client(build_server(runtime), mode="auto", raise_exceptions=True) as client:
                return await client.list_tools()

    tools = {tool.name: tool for tool in asyncio.run(listed()).tools}
    preview_tool = tools["pandrator_preview_scene_breaks"]
    mark_tool = tools["pandrator_mark_scene_breaks"]
    assert preview_tool.annotations.read_only_hint is True
    assert mark_tool.annotations.read_only_hint is False
    assert set(mark_tool.input_schema["required"]) == {
        "session_id", "detection_hash", "idempotency_key"
    }
    single = tools["pandrator_update_generation_segment"].input_schema
    batch = tools["pandrator_update_generation_segments"].input_schema
    for schema in (preview_tool.input_schema, mark_tool.input_schema, single, batch):
        Draft202012Validator.check_schema(schema)
    assert {"scene_break_after", "scene_heading"} <= set(single["properties"])
    base = {
        "session_id": "session-1",
        "segment_id": "segment-1",
        "expected_revision": 1,
        "idempotency_key": "scene:1",
    }
    Draft202012Validator(single).validate({**base, "scene_break_after": False})
    with pytest.raises(JsonSchemaValidationError):
        Draft202012Validator(single).validate({**base, "scene_heading": "yes"})

    def batch_call(changes):
        return {
            "session_id": "session-1",
            "idempotency_key": "scene-batch:1",
            "updates": [{"id": "segment-1", "revision": 1, "changes": changes}],
        }

    Draft202012Validator(batch).validate(batch_call({"scene_heading": True}))
    with pytest.raises(JsonSchemaValidationError):
        Draft202012Validator(batch).validate(batch_call({"scene_break_after": None}))
    assert "scene_break_after" in tools["pandrator_update_generation_segments"].description
