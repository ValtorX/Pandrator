"""Scene breaks through MCP: the preview, propose and mark tools, and the segment tools' mark fields.

The tools are called against the test application's routes, so they give the same
results as the routes; a mark set or cleared through the segment tools is written
in place, as the routes write it.
"""

from __future__ import annotations

import asyncio
import json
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
from pandrator.web.scene_break_proposals import PROPOSALS_CHANGED_MESSAGE
from pandrator_mcp.clients.application import _unmodelled_conflict
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas.generation import (
    ListGenerationSegmentsInput,
    UpdateGenerationSegmentBatchItem,
    UpdateGenerationSegmentInput,
    UpdateGenerationSegmentsInput,
)
from pandrator_mcp.schemas.scene_breaks import (
    MarkSceneBreaksInput,
    PreviewSceneBreaksInput,
    ProposeSceneBreaksInput,
)
from pandrator_mcp.tools.generation import update_generation_segment, update_generation_segments
from pandrator_mcp.tools.scene_breaks import (
    mark_scene_breaks,
    preview_scene_breaks,
    propose_scene_breaks,
)
from tests.test_playlist_pause_projection import _pauses
from tests.test_scene_break_marks import (
    BREAKS,
    HEADINGS,
    PLAYLIST_BEFORE,
    PLAYLIST_MARKED,
    _assert_only_marks_changed,
    _ids,
    _marks,
    _patch_block,
    apply,
    preview,
)
from tests.test_scene_break_marks import book as book
from tests.test_scene_break_proposals import CHOSEN, stubbed
from tests.test_scene_break_proposals import _llm as _llm
from tests.test_scene_break_proposals import run_job as run_job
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
        if response.status_code == 422 and error.get("code") == "llm_provider_required":
            raise PandratorMcpError(
                "llm_provider_required", str(error.get("message")), details={"status": 422}
            )
        if response.status_code not in {200, 202}:
            raise PandratorMcpError("validation_error", str(error), details={"status": 422})
        return response.get_json()

    def preview_scene_breaks(self, session_id: str) -> dict[str, Any]:
        assert session_id == self.book["session_id"]
        return self._post("preview", {})

    def apply_scene_breaks(
        self,
        session_id: str,
        *,
        detection_hash: str,
        idempotency_key: str,
        proposal_job_id: str | None = None,
        accepted_proposals: Any = (),
        skip_openings: Any = (),
    ) -> dict[str, Any]:
        assert session_id == self.book["session_id"]
        body: dict[str, Any] = {"detection_hash": detection_hash}
        if accepted_proposals:
            body.update(proposal_job_id=proposal_job_id, accepted_proposals=list(accepted_proposals))
        if skip_openings:
            body["skip_openings"] = list(skip_openings)
        return self._post("apply", body, idempotency_key)

    def propose_scene_breaks(
        self,
        session_id: str,
        *,
        first_chapter: int | None = None,
        last_chapter: int | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        assert session_id == self.book["session_id"]
        body = {
            key: value
            for key, value in (("first_chapter", first_chapter), ("last_chapter", last_chapter))
            if value is not None
        }
        return self._post("proposals", body, idempotency_key)

    def list_generation_segments(
        self,
        session_id: str,
        *,
        cursor: int = 0,
        limit: int = 100,
        plan_revision_id: str | None = None,
        segment_ids: Any = None,
        fields: Any = None,
        **_extra: Any,
    ) -> dict[str, Any]:
        assert session_id == self.book["session_id"]
        return self.book["services"]["generation"].list_segments(
            session_id,
            cursor=cursor,
            limit=limit,
            plan_revision_id=plan_revision_id,
            segment_ids=segment_ids,
            fields=fields,
        )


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
    for block_id, key in ((break_id, "scene_break_after"), (heading_id, "scene_heading")):
        assert after["blocks"][block_id][:4] == before["blocks"][block_id][:4]
        assert after["blocks"][block_id][4] == {**before["blocks"][block_id][4], key: False}
    expected = list(PLAYLIST_MARKED)
    expected[4], expected[5] = PLAYLIST_BEFORE[4], PLAYLIST_BEFORE[5]
    assert _pauses(book, generation_run_id=book["run_id"]) == expected
    marks = _marks(book)
    # A cleared mark is kept as false, which the pause rules do not read.
    assert marks[break_id] == {"scene_break_after": False}
    assert marks[heading_id] == {"scene_heading": False}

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


def test_tools_propose_follow_the_job_and_mark_only_the_accepted_proposals(book):
    runtime = _runtime(SceneApplication(book))
    before = _state(book)
    with stubbed(_llm(CHOSEN)):
        queued = propose_scene_breaks(
            runtime,
            ProposeSceneBreaksInput(
                session_id=book["session_id"], idempotency_key=f"scene-propose:{uuid.uuid4()}"
            ),
        )
        job_id = queued.result["job_id"]
        assert queued.result["status"] == "queued"
        assert queued.work is not None and queued.work.id == job_id
        assert queued.work.state == "queued"
        assert [action.tool for action in queued.next_actions] == [
            "pandrator_get_work",
            "pandrator_preview_scene_breaks",
        ]
        assert queued.next_actions[0].arguments == {"work_id": job_id}
        assert _state(book) == before
        # While it runs, the preview points to the work; a second request is refused.
        running = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
        assert running.result["proposal_set"]["status"] == "running"
        assert running.next_actions[0].tool == "pandrator_get_work"
        assert running.next_actions[0].arguments == {"work_id": job_id}
        with pytest.raises(PandratorMcpError) as busy:
            propose_scene_breaks(
                runtime,
                ProposeSceneBreaksInput(
                    session_id=book["session_id"], idempotency_key=f"scene-propose:{uuid.uuid4()}"
                ),
            )
        assert busy.value.code == "state_conflict"
        assert busy.value.details["downstream_code"] == "scene_break_proposals_running"
        assert job_id in str(busy.value)
        assert [action.tool for action in busy.value.next_actions] == [
            "pandrator_preview_scene_breaks"
        ]
        run_job(book)

    previewed = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
    route = preview(book)
    assert previewed.result == {"schema_version": "1", **route}
    assert previewed.result["proposal_set"]["status"] == "succeeded"
    mark_action = previewed.next_actions[-1]
    assert mark_action.tool == "pandrator_mark_scene_breaks"
    assert mark_action.arguments["proposal_job_id"] == job_id
    assert "accepted_proposals" in mark_action.reason
    accepted = [
        item["segment_id"] for item in previewed.result["proposals"] if item["ordinal"] == 3
    ]
    marked = mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash=route["detection_hash"],
            idempotency_key=f"scene-mcp:{uuid.uuid4()}",
            proposal_job_id=job_id,
            accepted_proposals=accepted,
        ),
    )
    assert marked.result["written_count"] == 5
    assert [(item["source"], item["segment_id"]) for item in marked.result["marks"]][-1] == (
        "proposal",
        book["segment_ids"][2],
    )
    _assert_only_marks_changed(before, _state(book), _ids(book, HEADINGS + BREAKS + [2]))
    # With the rule's marks all set and a proposal still acceptable, the preview still offers
    # the mark call, naming the proposal job.
    later = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
    assert later.result["counts"]["to_mark"] == 0
    assert later.result["counts"]["proposals_acceptable"] == 1
    assert [action.tool for action in later.next_actions] == ["pandrator_mark_scene_breaks"]
    assert later.next_actions[0].arguments["proposal_job_id"] == job_id
    # An id that is not an acceptable proposal refuses the call and names the preview.
    with pytest.raises(PandratorMcpError) as refused:
        mark_scene_breaks(
            runtime,
            MarkSceneBreaksInput(
                session_id=book["session_id"],
                detection_hash=route["detection_hash"],
                idempotency_key=f"scene-mcp:{uuid.uuid4()}",
                proposal_job_id=job_id,
                accepted_proposals=[book["segment_ids"][4]],
            ),
        )
    assert refused.value.code == "state_conflict"
    assert str(refused.value) == PROPOSALS_CHANGED_MESSAGE
    assert refused.value.details["downstream_code"] == "scene_break_proposals_changed"
    assert [action.tool for action in refused.value.next_actions] == [
        "pandrator_preview_scene_breaks"
    ]
    # Accepted ids need the job that proposed them.
    with pytest.raises(ValidationError, match="proposal_job_id"):
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash="sb1:x",
            idempotency_key="scene-mcp:12345678",
            accepted_proposals=["a"],
        )


def test_proposing_without_a_provider_names_the_remedy(book):
    from unittest.mock import patch

    runtime = _runtime(SceneApplication(book))
    with patch(
        "pandrator.web.provider_settings.build_llm_settings",
        side_effect=ValueError("Configure an enabled LLM provider."),
    ), pytest.raises(PandratorMcpError) as refused:
        propose_scene_breaks(
            runtime,
            ProposeSceneBreaksInput(
                session_id=book["session_id"], idempotency_key=f"scene-propose:{uuid.uuid4()}"
            ),
        )
    assert refused.value.code == "llm_provider_required"
    # The provider module's own remedy reaches the caller.
    assert "Configure an enabled LLM provider." in str(refused.value)


def test_tools_send_the_range_and_the_accepted_proposals():
    sent: list[tuple[str, dict[str, Any]]] = []

    class Recording:
        def propose_scene_breaks(self, session_id, **kwargs):
            sent.append(("propose", kwargs))
            return {"job_id": "job-1", "status": "queued"}

        def apply_scene_breaks(self, session_id, **kwargs):
            sent.append(("apply", kwargs))
            return {"session_id": session_id, "marks": []}

    runtime = _runtime(Recording())
    propose_scene_breaks(
        runtime,
        ProposeSceneBreaksInput(
            session_id="s", first_chapter=1, last_chapter=6, idempotency_key="propose:1234"
        ),
    )
    mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id="s",
            detection_hash="sb1:x",
            idempotency_key="scene-mcp:12345678",
            proposal_job_id="job-1",
            accepted_proposals=["a", "b"],
        ),
    )
    mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id="s",
            detection_hash="sb1:x",
            idempotency_key="scene-mcp:12345679",
            skip_openings=["opening-1"],
        ),
    )
    assert sent == [
        ("propose", {"first_chapter": 1, "last_chapter": 6, "idempotency_key": "propose:1234"}),
        (
            "apply",
            {
                "detection_hash": "sb1:x",
                "idempotency_key": "scene-mcp:12345678",
                "proposal_job_id": "job-1",
                "accepted_proposals": ["a", "b"],
                "skip_openings": [],
            },
        ),
        (
            "apply",
            {
                "detection_hash": "sb1:x",
                "idempotency_key": "scene-mcp:12345679",
                "proposal_job_id": None,
                "accepted_proposals": [],
                "skip_openings": ["opening-1"],
            },
        ),
    ]
    for chapters in ({"first_chapter": 0}, {"last_chapter": -1}):
        with pytest.raises(ValidationError):
            ProposeSceneBreaksInput(session_id="s", idempotency_key="propose:1234", **chapters)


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
    propose_tool = tools["pandrator_propose_scene_breaks"]
    mark_tool = tools["pandrator_mark_scene_breaks"]
    assert preview_tool.annotations.read_only_hint is True
    assert mark_tool.annotations.read_only_hint is False
    # The preview says what the rule finds in place (7-A1, F7).
    assert "spaced dash" in " ".join(preview_tool.description.split())
    assert propose_tool.annotations.read_only_hint is False
    assert set(propose_tool.input_schema["required"]) == {"session_id", "idempotency_key"}
    assert {"first_chapter", "last_chapter"} <= set(propose_tool.input_schema["properties"])
    assert set(mark_tool.input_schema["required"]) == {
        "session_id", "detection_hash", "idempotency_key"
    }
    assert {"proposal_job_id", "accepted_proposals", "skip_openings"} <= set(
        mark_tool.input_schema["properties"]
    )
    Draft202012Validator(propose_tool.input_schema).validate(
        {"session_id": "s", "idempotency_key": "propose:1234", "first_chapter": None}
    )
    single = tools["pandrator_update_generation_segment"].input_schema
    batch = tools["pandrator_update_generation_segments"].input_schema
    for schema in (
        preview_tool.input_schema, propose_tool.input_schema, mark_tool.input_schema, single, batch
    ):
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


def test_the_real_client_sends_the_scene_break_bodies_and_passes_the_provider_refusal_through():
    from pandrator_mcp.clients.application import ApplicationClient
    from pandrator_mcp.credentials import CredentialResolver
    from tests.test_mcp_application_client import FakeResponse, FakeSession, local_registry

    remedy = "Bind a credential for the provider in this workspace under Providers."
    session = FakeSession(
        [
            FakeResponse(200, {"detection_hash": "sb1:hash"}),
            FakeResponse(202, {"job_id": "job-1", "status": "queued"}),
            FakeResponse(202, {"job_id": "job-2", "status": "queued"}),
            FakeResponse(200, {"written_count": 4}),
            FakeResponse(200, {"written_count": 5}),
            FakeResponse(200, {"written_count": 2, "skipped_count": 2}),
            FakeResponse(422, {"error": {"code": "llm_provider_required", "message": remedy}}),
        ]
    )
    client = ApplicationClient(
        local_registry("http://127.0.0.1:8097").bind("local"),
        CredentialResolver(()),
        session=session,
        local_bootstrap=lambda _target, _session: "csrf-value",
    )
    client.preview_scene_breaks("session-1")
    client.propose_scene_breaks("session-1", idempotency_key="scene-propose-0001")
    client.propose_scene_breaks(
        "session-1", first_chapter=1, last_chapter=6, idempotency_key="scene-propose-0002"
    )
    client.apply_scene_breaks(
        "session-1", detection_hash="sb1:hash", idempotency_key="scene-apply-0001"
    )
    client.apply_scene_breaks(
        "session-1",
        detection_hash="sb1:hash",
        proposal_job_id="job-1",
        accepted_proposals=["row-a", "row-b"],
        idempotency_key="scene-apply-0002",
    )
    client.apply_scene_breaks(
        "session-1",
        detection_hash="sb1:hash",
        skip_openings=["opening-1"],
        idempotency_key="scene-apply-0003",
    )
    sent = [
        (call["method"], call["url"].rsplit("/api/v1", 1)[1], json.loads(call["data"]))
        for call in session.calls
    ]
    preview_path = "/sessions/session-1/scene-breaks/preview"
    proposals = "/sessions/session-1/scene-breaks/proposals"
    apply_path = "/sessions/session-1/scene-breaks/apply"
    assert sent == [
        ("POST", preview_path, {}),
        ("POST", proposals, {}),
        ("POST", proposals, {"first_chapter": 1, "last_chapter": 6}),
        ("POST", apply_path, {"detection_hash": "sb1:hash"}),
        (
            "POST",
            apply_path,
            {
                "detection_hash": "sb1:hash",
                "proposal_job_id": "job-1",
                "accepted_proposals": ["row-a", "row-b"],
            },
        ),
        (
            "POST",
            apply_path,
            {"detection_hash": "sb1:hash", "skip_openings": ["opening-1"]},
        ),
    ]
    assert "Idempotency-Key" not in session.calls[0]["headers"]
    assert [call["headers"]["Idempotency-Key"] for call in session.calls[1:]] == [
        "scene-propose-0001",
        "scene-propose-0002",
        "scene-apply-0001",
        "scene-apply-0002",
        "scene-apply-0003",
    ]
    with pytest.raises(PandratorMcpError) as refused:
        client.propose_scene_breaks("session-1", idempotency_key="scene-propose-0003")
    assert refused.value.code == "llm_provider_required"
    assert str(refused.value) == remedy
    assert refused.value.details["status"] == 422


def test_mark_skip_openings_leaves_a_cleared_opening_alone_and_a_non_opening_is_refused(book):
    runtime = _runtime(SceneApplication(book))
    break_id, heading_id = book["segment_ids"][4], book["segment_ids"][5]
    first = mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash=preview(book)["detection_hash"],
            idempotency_key=f"scene-mcp:{uuid.uuid4()}",
        ),
    )
    assert first.result["skipped_count"] == 0
    for block_id, key in ((break_id, "scene_break_after"), (heading_id, "scene_heading")):
        assert _patch_block(book, block_id, {key: False}).status_code == 200

    previewed = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
    assert previewed.result["counts"]["cleared"] == 2
    # The mark action says what a cleared item needs, and skips the cleared opening as the
    # web dialog does.
    assert "skip_openings" in previewed.next_actions[-1].reason
    assert previewed.next_actions[-1].arguments["skip_openings"] == [heading_id]

    marked = mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash=previewed.result["detection_hash"],
            idempotency_key=f"scene-mcp:{uuid.uuid4()}",
            skip_openings=[heading_id],
        ),
    )
    assert marked.result["skipped_count"] == 2
    assert [
        (item["segment_id"], item["mark"])
        for item in marked.result["marks"]
        if item["status"] == "skipped"
    ] == [(break_id, "scene_break_after"), (heading_id, "scene_heading")]
    assert _marks(book)[break_id] == {"scene_break_after": False}
    assert _marks(book)[heading_id] == {"scene_heading": False}

    # An id that is not an opening is refused with the route's remedy, before anything is written.
    with pytest.raises(PandratorMcpError) as refused:
        mark_scene_breaks(
            runtime,
            MarkSceneBreaksInput(
                session_id=book["session_id"],
                detection_hash=previewed.result["detection_hash"],
                idempotency_key=f"scene-mcp:{uuid.uuid4()}",
                skip_openings=[book["segment_ids"][3]],
            ),
        )
    assert "Pass only the segment_id of a heading" in f"{refused.value} {refused.value.details}"
    assert _marks(book)[break_id] == {"scene_break_after": False}

    # Without skip_openings a cleared mark is written again.
    again = mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash=previewed.result["detection_hash"],
            idempotency_key=f"scene-mcp:{uuid.uuid4()}",
        ),
    )
    assert again.result["written_count"] == 2
    assert _marks(book)[break_id] == {"scene_break_after": True}


def test_the_preview_names_a_manual_pause_that_wins_over_a_scene_mark(book):
    runtime = _runtime(SceneApplication(book))
    break_id = book["segment_ids"][4]
    assert _patch_block(book, break_id, {"silence_after_ms": 900}).status_code == 200
    previewed = preview_scene_breaks(runtime, PreviewSceneBreaksInput(session_id=book["session_id"]))
    pause = [
        action
        for action in previewed.next_actions
        if action.tool == "pandrator_list_generation_segments"
    ]
    assert len(pause) == 1
    assert "manual pause" in pause[0].reason and "clear_silence_after" in pause[0].reason
    assert pause[0].arguments["session_id"] == book["session_id"]
    # It names the flagged block, so the listing shows that block and no other.
    assert pause[0].arguments["segment_ids"] == [break_id]
    ListGenerationSegmentsInput.model_validate(pause[0].arguments)


def test_propose_input_schema_rejects_inverted_chapter_range():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProposeSceneBreaksInput(
            session_id="session-1",
            first_chapter=5,
            last_chapter=2,
            idempotency_key="scene-propose-bad",
        )


def test_list_generation_segments_projects_scene_marks(book):
    from pandrator_mcp.tools.generation import list_generation_segments

    runtime = _runtime(SceneApplication(book))
    mark_scene_breaks(
        runtime,
        MarkSceneBreaksInput(
            session_id=book["session_id"],
            detection_hash=preview(book)["detection_hash"],
            idempotency_key=f"scene-list:{uuid.uuid4()}",
        ),
    )
    # view="full" with fields=None exercises _segment_projection in pandrator_mcp/tools/generation.py.
    full = list_generation_segments(
        runtime,
        ListGenerationSegmentsInput(session_id=book["session_id"], view="full"),
    )
    by_id = {item["id"]: item for item in full["items"]}
    assert by_id[book["segment_ids"][1]]["scene_heading"] is True
    assert by_id[book["segment_ids"][4]]["scene_break_after"] is True
    assert by_id[book["segment_ids"][2]]["scene_break_after"] is False
    assert by_id[book["segment_ids"][2]]["scene_heading"] is False

    # And requesting explicit fields keeps scene marks as next_actions directs.
    filtered = list_generation_segments(
        runtime,
        ListGenerationSegmentsInput(
            session_id=book["session_id"],
            fields=["scene_break_after", "scene_heading", "assembly_silence_after_ms"],
        ),
    )
    filtered_by_id = {item["id"]: item for item in filtered["items"]}
    assert filtered_by_id[book["segment_ids"][1]]["scene_heading"] is True
    assert filtered_by_id[book["segment_ids"][4]]["scene_break_after"] is True


def test_registered_mcp_wrappers_forward_mark_and_segment_scene_mark_calls():
    import asyncio

    import mcp

    from pandrator_mcp.server import build_server

    calls: list[tuple[str, dict[str, Any]]] = []

    class RecordingApp:
        def apply_scene_breaks(self, session_id: str, **kwargs: Any) -> dict[str, Any]:
            calls.append(("apply", {"session_id": session_id, **kwargs}))
            return {
                "session_id": session_id,
                "plan_revision_id": "rev-1",
                "detection_hash": kwargs["detection_hash"],
                "written_count": 1,
                "already_set_count": 0,
                "skipped_count": len(kwargs.get("skip_openings") or ()),
                "marks": [],
            }

        def update_generation_segment(
            self,
            segment_id: str,
            changes: dict[str, Any],
            *,
            expected_revision: int,
            idempotency_key: str,
        ) -> dict[str, Any]:
            calls.append(
                (
                    "update",
                    {
                        "segment_id": segment_id,
                        "changes": changes,
                        "expected_revision": expected_revision,
                        "idempotency_key": idempotency_key,
                    },
                )
            )
            return {
                "segment": {
                    "id": segment_id,
                    "ordinal": 4,
                    "revision": expected_revision + 1,
                    "scene_break_after": changes.get("scene_break_after", False),
                    "scene_heading": changes.get("scene_heading", False),
                },
                "plan_revision_id": "rev-1",
            }

    async def invoke():
        runtime = _runtime(RecordingApp())
        async with mcp.Client(build_server(runtime), mode="auto", raise_exceptions=True) as client:
            # Omitting optional accepted_proposals and skip_openings must not fail validation.
            await client.call_tool(
                "pandrator_mark_scene_breaks",
                {
                    "session_id": "session-1",
                    "detection_hash": "sb1:hash",
                    "idempotency_key": "wrapper-mark-1",
                },
            )
            await client.call_tool(
                "pandrator_mark_scene_breaks",
                {
                    "session_id": "session-1",
                    "detection_hash": "sb1:hash",
                    "idempotency_key": "wrapper-mark-2",
                    "skip_openings": ["opening-1"],
                },
            )
            await client.call_tool(
                "pandrator_update_generation_segment",
                {
                    "session_id": "session-1",
                    "segment_id": "seg-4",
                    "expected_revision": 2,
                    "idempotency_key": "wrapper-seg-1",
                    "scene_break_after": False,
                },
            )

    asyncio.run(invoke())
    assert calls == [
        (
            "apply",
            {
                "session_id": "session-1",
                "detection_hash": "sb1:hash",
                "idempotency_key": "wrapper-mark-1",
                "proposal_job_id": None,
                "accepted_proposals": [],
                "skip_openings": [],
            },
        ),
        (
            "apply",
            {
                "session_id": "session-1",
                "detection_hash": "sb1:hash",
                "idempotency_key": "wrapper-mark-2",
                "proposal_job_id": None,
                "accepted_proposals": [],
                "skip_openings": ["opening-1"],
            },
        ),
        (
            "update",
            {
                "segment_id": "seg-4",
                "changes": {"scene_break_after": False},
                "expected_revision": 2,
                "idempotency_key": "wrapper-seg-1",
            },
        ),
    ]
