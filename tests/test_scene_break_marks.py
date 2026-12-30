"""Scene breaks marked on a voiced book, in place, through the preview and apply routes.

A book with an adopted speaker plan and a completed run gets its heading rows and
the blocks before them marked (``scene_heading``, ``scene_break_after``) in the
blocks' speech plans: same block ids, takes, take reuse, plan revision count and
speaker plan, and the run frozen before the marks re-assembles with the scene
pauses. A mark is cleared per block through the segment edit.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.plans.scene_break_marks import CHANGED_MESSAGE, NO_PLAN_MESSAGE
from pandrator.web.plans.scene_break_openapi import SceneBreakApplyResult, SceneBreakPreview
from tests.test_performance_plans import adopt, create, edit
from tests.test_playlist_pause_projection import (
    _assemble,
    _book,
    _complete_with_takes,
    _current_assembly,
    _pauses,
)
from tests.test_segment_pause_edit import _block, _state

pytest_plugins = ("tests.test_performance_plans",)

DIALOGUE = '"You\'ve got—" Harry began.'
SCENE_BOOK = [
    {"text": "Chapter One", "node_kind": "chapter_marker", "paragraph": "yes"},
    {"text": "Saturday Afternoon — Harry.", "paragraph": "yes"},  # 1 heading after a title
    {"text": "Rain had been tapping against the library windows.", "paragraph": "yes"},
    {"text": DIALOGUE, "paragraph": "yes"},
    {"text": "He left the library.", "paragraph": "yes"},  # 4 break block
    {"text": "Monday morning — The Great Hall.", "paragraph": "yes"},  # 5 heading
    {"text": "Draconia.", "paragraph": "yes"},
    {"text": "She ate in silence.", "paragraph": "yes"},  # 7 break block
    {"text": "* * *", "paragraph": "yes"},  # 8 separator
    {"text": "The castle slept.", "paragraph": "yes"},
]
HEADINGS, BREAKS, SEPARATORS = [1, 5], [4, 7], [8]
# Defaults: 1750 after a chapter title, 700 after a paragraph, 2000 after a scene
# break, 1000 after a heading; assembly gives the last block no pause.
PLAYLIST_BEFORE = [1750, 700, 700, 700, 700, 700, 700, 700, 700, 700]
PLAYLIST_MARKED = [1750, 1000, 700, 700, 2000, 1000, 700, 2000, 700, 700]
MANIFEST_BEFORE = [*PLAYLIST_BEFORE[:-1], 0]
MANIFEST_MARKED = [*PLAYLIST_MARKED[:-1], 0]


@pytest.fixture
def book(case) -> dict:
    """The scene book with an adopted speaker plan, a completed run with takes, and its assembly."""

    book = _book(case, segments=SCENE_BOOK)
    services = book["services"]
    with services["database"].session() as session:
        # A run cannot voice an ornament line; its spoken form stands in for it. The rule
        # reads the row's display text.
        plan_blocks.block_by_id(session, book["segment_ids"][8]).optimized_text = "Pause."
    services["workspace_settings"].update(book["session_id"], "output", 0, {"format": "wav"})
    adopt(book, edit(book, create(book)))
    run_id = services["generation"].start(book["session_id"])["id"]
    _complete_with_takes(book, run_id)
    assembly_id, manifest = _assemble(book, run_id)
    assert manifest == MANIFEST_BEFORE
    return {**book, "run_id": run_id, "assembly_id": assembly_id}


def _post(book: dict, path: str, body: Any = None, *, key: str | None = None):
    headers = dict(book["headers"])
    if key is not None:
        headers["Idempotency-Key"] = key
    return book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/{path}",
        json=body if body is not None else {},
        headers=headers,
    )


def preview(book: dict) -> dict:
    response = _post(book, "preview")
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def apply(book: dict, detection_hash: str, key: str | None = None):
    return _post(
        book, "apply", {"detection_hash": detection_hash}, key=key or f"scene:{uuid.uuid4()}"
    )


def _ids(book: dict, indexes: list[int]) -> list[str]:
    return [book["segment_ids"][index] for index in indexes]


def _marks(book: dict) -> dict[str, dict[str, Any]]:
    """Each block's scene marks as its speech plan holds them."""

    with book["services"]["database"].session() as session:
        return {
            row.id: {
                key: value
                for key, value in (row.speech_plan_json or {}).items()
                if key in {"scene_break_after", "scene_heading"}
            }
            for row in session.scalars(
                select(m.GenerationSegment).where(
                    m.GenerationSegment.plan_revision_id == book["revision_id"]
                )
            )
        }


def _assert_only_marks_changed(before: dict, after: dict, block_ids: list[str]) -> None:
    """The same revision, block ids, takes, reuse and speaker plan; only marked blocks' plans."""

    assert after["active"] == before["active"]
    assert after["revisions"] == before["revisions"]
    assert list(after["blocks"]) == list(before["blocks"])
    for block_id, values in before["blocks"].items():
        if block_id not in block_ids:
            assert after["blocks"][block_id] == values
        else:
            # ordinal, text, status and stored pause are kept; only the speech plan changes.
            assert after["blocks"][block_id][:4] == values[:4]
    assert after["takes"] == before["takes"]
    assert after["run_takes"] == before["run_takes"]
    assert after["reuse"] == before["reuse"]
    assert set(after["adopted"]) == set(before["adopted"])
    for revision_id, plan in before["adopted"].items():
        followed = after["adopted"][revision_id]
        assert followed["id"] == plan["id"]
        assert followed["annotations"] == plan["annotations"]
        assert set(followed["units"]) == set(plan["units"])
        for block_id, unit in plan["units"].items():
            if block_id not in block_ids:
                assert followed["units"][block_id] == unit
            else:
                for key in ("speaker", "speech_xml", "spoken_text", "text"):
                    assert followed["units"][block_id].get(key) == unit.get(key)
    assert all(after["fits"].values()), after["fits"]


def test_preview_lists_headings_breaks_separators_and_skips_and_writes_nothing(book):
    before = _state(book)
    result = preview(book)
    assert result["plan_revision_id"] == book["revision_id"]
    assert result["detection_hash"].startswith("sb1:")
    assert [item["segment_id"] for item in result["headings"]] == _ids(book, HEADINGS)
    assert [item["text"] for item in result["headings"]] == [
        "Saturday Afternoon — Harry.",
        "Monday morning — The Great Hall.",
    ]
    assert [item["segment_id"] for item in result["breaks"]] == _ids(book, BREAKS)
    assert [(item["opening_segment_id"], item["opening_kind"]) for item in result["breaks"]] == [
        (book["segment_ids"][5], "heading"),
        (book["segment_ids"][8], "separator"),
    ]
    assert [(item["ordinal"], item["text"]) for item in result["separators"]] == [(8, "* * *")]
    assert [(item["segment_id"], item["reason"]) for item in result["skipped"]] == [
        (book["segment_ids"][1], "after_chapter_title")
    ]
    listed = {
        item["segment_id"]
        for key in ("headings", "breaks", "separators", "skipped")
        for item in result[key]
    }
    assert book["segment_ids"][3] not in listed  # the dialogue dash line
    assert not any(item["already_marked"] for item in [*result["headings"], *result["breaks"]])
    assert result["counts"] == {
        "headings": 2,
        "breaks": 2,
        "separators": 1,
        "skipped": 1,
        "marks": 4,
        "already_marked": 0,
        "to_mark": 4,
        "cleared": 0,
        "manual_pause_overrides": 0,
        "unmatched_headings": 0,
        "proposals": 0,
        "proposals_acceptable": 0,
    }
    assert result["unmatched_headings"] == []
    assert _state(book) == before
    assert preview(book)["detection_hash"] == result["detection_hash"]


def test_apply_marks_in_place_and_an_existing_run_reassembles_with_the_scene_pauses(book):
    before = _state(book)
    assert all(before["fits"].values())
    assert _pauses(book, generation_run_id=book["run_id"]) == PLAYLIST_BEFORE
    response = apply(book, preview(book)["detection_hash"])
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert (result["written_count"], result["already_set_count"]) == (4, 0)
    assert [(item["segment_id"], item["mark"], item["status"]) for item in result["marks"]] == [
        (book["segment_ids"][1], "scene_heading", "written"),
        (book["segment_ids"][4], "scene_break_after", "written"),
        (book["segment_ids"][5], "scene_heading", "written"),
        (book["segment_ids"][7], "scene_break_after", "written"),
    ]
    marked = _ids(book, HEADINGS + BREAKS)
    _assert_only_marks_changed(before, _state(book), marked)
    marks = _marks(book)
    assert {block_id: marks[block_id] for block_id in marked} == {
        book["segment_ids"][1]: {"scene_heading": True},
        book["segment_ids"][4]: {"scene_break_after": True},
        book["segment_ids"][5]: {"scene_heading": True},
        book["segment_ids"][7]: {"scene_break_after": True},
    }
    # No node kind changed: a heading row stays a paragraph.
    assert {_block(book, block_id).node_kind for block_id in marked} == {"paragraph"}
    # The run frozen before the marks: its assembly is out of date, the playlist with it
    # and its re-assembly give the scene pauses, and the expected-assembly check matches
    # the new assembly. Nothing is synthesized.
    assert _current_assembly(book, book["run_id"]) is None
    assert _pauses(book, generation_run_id=book["run_id"]) == PLAYLIST_MARKED
    assert _pauses(book) == PLAYLIST_MARKED
    second_id, manifest = _assemble(book, book["run_id"])
    assert manifest == MANIFEST_MARKED
    assert _current_assembly(book, book["run_id"]) == second_id
    _assert_only_marks_changed(before, _state(book), marked)
    # The segment reads show the marks.
    items = book["services"]["generation"].list_segments(
        book["session_id"], fields=["scene_break_after", "scene_heading"]
    )["items"]
    assert [index for index, item in enumerate(items) if item["scene_heading"]] == HEADINGS
    assert [index for index, item in enumerate(items) if item["scene_break_after"]] == BREAKS


def test_apply_twice_replays_or_reports_every_mark_as_already_set(book):
    detection_hash = preview(book)["detection_hash"]
    first = apply(book, detection_hash, key="scene-apply-once")
    assert first.status_code == 200, first.get_json()
    after_first = _state(book)

    replay = apply(book, detection_hash, key="scene-apply-once")
    assert replay.status_code == 200
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.get_json() == first.get_json()

    again = preview(book)
    assert again["detection_hash"] == detection_hash
    assert again["counts"]["already_marked"] == 4 and again["counts"]["to_mark"] == 0
    second = apply(book, detection_hash)
    assert second.status_code == 200, second.get_json()
    assert (second.get_json()["written_count"], second.get_json()["already_set_count"]) == (0, 4)
    assert {item["status"] for item in second.get_json()["marks"]} == {"already_set"}
    assert _state(book) == after_first

    # The same key with another hash is a different request.
    conflict = apply(book, "sb1:another", key="scene-apply-once")
    assert conflict.status_code == 409


def test_clearing_a_mark_restores_the_pause_and_keeps_the_takes(book):
    before = _state(book)
    apply(book, preview(book)["detection_hash"])
    break_id, heading_id = book["segment_ids"][4], book["segment_ids"][5]
    single = book["client"].patch(
        f"/api/v1/generation-segments/{break_id}",
        json={"scene_break_after": False},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, break_id).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert single.status_code == 200, single.get_json()
    assert single.get_json()["id"] == break_id
    assert single.get_json()["scene_break_after"] is False
    batch = book["client"].patch(
        f"/api/v1/sessions/{book['session_id']}/generation-segments",
        json={
            "updates": [
                {
                    "id": heading_id,
                    "revision": _block(book, heading_id).revision,
                    "changes": {"scene_heading": False},
                }
            ]
        },
        headers={**book["headers"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert batch.status_code == 200, batch.get_json()
    assert [item["id"] for item in batch.get_json()["items"]] == [heading_id]
    after = _state(book)
    _assert_only_marks_changed(before, after, _ids(book, HEADINGS + BREAKS))
    # The cleared blocks are back to what they were before the apply, except that the plan
    # remembers the mark was cleared (stored false, which the pause rules do not read).
    for block_id, key in ((break_id, "scene_break_after"), (heading_id, "scene_heading")):
        assert after["blocks"][block_id][:4] == before["blocks"][block_id][:4]
        assert after["blocks"][block_id][4] == {**before["blocks"][block_id][4], key: False}
    expected = list(PLAYLIST_MARKED)
    expected[4], expected[5] = PLAYLIST_BEFORE[4], PLAYLIST_BEFORE[5]
    assert _pauses(book, generation_run_id=book["run_id"]) == expected
    assert _assemble(book, book["run_id"])[1] == [*expected[:-1], 0]
    # Setting a mark by hand is written in place too.
    reset = book["client"].patch(
        f"/api/v1/generation-segments/{break_id}",
        json={"scene_break_after": True, "silence_after_ms": 900, "marked": True},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, break_id).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert reset.status_code == 200, reset.get_json()
    assert reset.get_json()["id"] == break_id
    assert _state(book)["revisions"] == before["revisions"]
    # The manual pause wins over the mark.
    assert _pauses(book, generation_run_id=book["run_id"])[4] == 900


def test_a_stale_preview_is_refused_and_names_its_remedy(book):
    detection_hash = preview(book)["detection_hash"]
    # A row that now reads as a heading changes what the rule finds.
    with book["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, book["segment_ids"][9]).text = "Late that night"
    before = _state(book)
    refused = apply(book, detection_hash)
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "scene_breaks_changed"
    assert error["message"] == CHANGED_MESSAGE
    assert "preview the scene breaks again" in error["message"].lower()
    assert _state(book) == before
    assert apply(book, "sb1:unknown").status_code == 409
    fresh = preview(book)
    assert fresh["detection_hash"] != detection_hash
    assert apply(book, fresh["detection_hash"]).status_code == 200


def test_a_mark_cleared_after_the_preview_stales_it(book):
    stale = preview(book)
    assert stale["counts"]["cleared"] == 0
    break_id = book["segment_ids"][4]
    assert _patch_block(book, break_id, {"scene_break_after": False}).status_code == 200
    refused = apply(book, stale["detection_hash"])
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "scene_breaks_changed"
    assert _marks(book)[break_id] == {"scene_break_after": False}
    # The fresh preview flags the cleared mark, so the caller can skip its opening.
    fresh = preview(book)
    assert fresh["counts"]["cleared"] == 1
    assert fresh["detection_hash"] != stale["detection_hash"]


def test_a_mark_with_a_content_change_is_refused(book):
    block_id = book["segment_ids"][4]
    before = _state(book)
    single = book["client"].patch(
        f"/api/v1/generation-segments/{block_id}",
        json={"scene_break_after": True, "text": "He left the library at once."},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, block_id).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert single.status_code == 422, single.get_json()
    assert "own edit" in single.get_json()["error"]["message"]
    # A voice that does not exist is not looked up first: the mark's remedy is given.
    unknown_voice = book["client"].patch(
        f"/api/v1/generation-segments/{block_id}",
        json={"scene_break_after": True, "voice_id": "no-such-voice"},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, block_id).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert unknown_voice.status_code == 422, unknown_voice.get_json()
    assert "own edit" in unknown_voice.get_json()["error"]["message"]
    for changes in (
        {"scene_heading": True, "voice": "Narrator"},
        {"scene_heading": True, "voice_id": "no-such-voice"},
        {"scene_break_after": False, "removed": True},
    ):
        batch = book["client"].patch(
            f"/api/v1/sessions/{book['session_id']}/generation-segments",
            json={
                "updates": [
                    {
                        "id": block_id,
                        "revision": _block(book, block_id).revision,
                        "changes": changes,
                    }
                ]
            },
            headers={**book["headers"], "Idempotency-Key": str(uuid.uuid4())},
        )
        assert batch.status_code == 422, batch.get_json()
        assert "own edit" in batch.get_json()["error"]["message"]
    null = book["client"].patch(
        f"/api/v1/generation-segments/{block_id}",
        json={"scene_break_after": None},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, block_id).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert null.status_code == 422
    assert _state(book) == before


def test_a_mark_beside_another_items_content_change_is_refused(book):
    """A content change forks an edit copy, so a mark in the same batch would not stay in place."""

    mark_id, text_id = book["segment_ids"][4], book["segment_ids"][9]
    before = _state(book)
    response = book["client"].patch(
        f"/api/v1/sessions/{book['session_id']}/generation-segments",
        json={
            "updates": [
                {
                    "id": mark_id,
                    "revision": _block(book, mark_id).revision,
                    "changes": {"scene_break_after": True},
                },
                {
                    "id": text_id,
                    "revision": _block(book, text_id).revision,
                    "changes": {"text": "The castle slept on."},
                },
            ]
        },
        headers={**book["headers"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 422, response.get_json()
    message = response.get_json()["error"]["message"]
    assert "batch of their own" in message and "text" in message
    assert _state(book) == before


def test_a_mark_edit_of_a_historical_block_is_refused(book):
    last = book["segment_ids"][9]
    edited = book["client"].patch(
        f"/api/v1/generation-segments/{last}",
        json={"text": "The castle slept on."},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, last).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert edited.status_code == 200, edited.get_json()
    copied = _state(book)
    assert copied["active"] != book["revision_id"]
    block_id = book["segment_ids"][4]
    response = book["client"].patch(
        f"/api/v1/generation-segments/{block_id}?plan_revision_id={book['revision_id']}",
        json={"scene_break_after": True},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, block_id, book["revision_id"]).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"]["code"] == "revision_conflict"
    assert "Select this historical speech plan" in response.get_json()["error"]["message"]
    assert _state(book) == copied
    # The preview and apply read the active revision, the edit copy.
    assert preview(book)["plan_revision_id"] == copied["active"]


def test_a_session_without_a_speech_plan_names_the_remedy(case):
    created = case["client"].post(
        "/api/v1/sessions",
        json={"name": "No plan yet", "workflow_kind": "audiobook"},
        headers=case["headers"],
    )
    assert created.status_code == 201, created.get_json()
    book = {**case, "session_id": created.get_json()["id"]}
    for response in (_post(book, "preview"), apply(book, "sb1:any")):
        assert response.status_code == 404, response.get_json()
        assert response.get_json()["error"]["message"] == NO_PLAN_MESSAGE
        assert "Prepare the narration" in NO_PLAN_MESSAGE
    missing = {**case, "session_id": "missing-session"}
    assert _post(missing, "preview").status_code == 404


def test_apply_needs_an_idempotency_key_and_a_hash(book):
    detection_hash = preview(book)["detection_hash"]
    no_key = book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
        json={"detection_hash": detection_hash},
        headers=book["headers"],
    )
    assert no_key.status_code == 400
    assert _post(book, "apply", {}, key=str(uuid.uuid4())).status_code == 422
    assert (
        _post(
            book, "apply", {"detection_hash": detection_hash, "extra": 1}, key=str(uuid.uuid4())
        ).status_code
        == 422
    )


def test_the_typed_responses_describe_the_real_preview_and_apply(book):
    """The OpenAPI models (extra fields forbidden) accept the real responses, so they cannot drift."""

    result = preview(book)
    typed = SceneBreakPreview.model_validate(result)
    assert typed.model_dump() == result
    assert typed.counts.headings == len(typed.headings)

    response = apply(book, result["detection_hash"])
    assert response.status_code == 200, response.get_json()
    applied = response.get_json()
    typed_apply = SceneBreakApplyResult.model_validate(applied)
    assert typed_apply.model_dump() == applied
    assert typed_apply.written_count == len(typed_apply.marks) == 4

    repeat = apply(book, result["detection_hash"])
    assert repeat.status_code == 200, repeat.get_json()
    again = SceneBreakApplyResult.model_validate(repeat.get_json())
    assert {item.status for item in again.marks} == {"already_set"}
    assert SceneBreakPreview.model_validate(preview(book)).counts.to_mark == 0


def _patch_block(book: dict, block_id: str, changes: dict[str, Any]):
    return book["client"].patch(
        f"/api/v1/generation-segments/{block_id}",
        json=changes,
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, block_id).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )


def _apply_with(book: dict, detection_hash: str, **fields: Any):
    return _post(
        book,
        "apply",
        {"detection_hash": detection_hash, **fields},
        key=f"scene:{uuid.uuid4()}",
    )


def test_a_cleared_mark_is_listed_as_cleared_and_written_again_unless_its_opening_is_skipped(book):
    break_id, heading_id = book["segment_ids"][4], book["segment_ids"][5]
    assert apply(book, preview(book)["detection_hash"]).status_code == 200
    assert _patch_block(book, break_id, {"scene_break_after": False}).status_code == 200
    assert _marks(book)[break_id] == {"scene_break_after": False}

    listed = preview(book)
    by_id = {item["segment_id"]: item for item in [*listed["headings"], *listed["breaks"]]}
    assert [item["segment_id"] for item in listed["breaks"] if item["cleared"]] == [break_id]
    assert not by_id[heading_id]["cleared"] and by_id[heading_id]["already_marked"]
    assert (listed["counts"]["cleared"], listed["counts"]["to_mark"]) == (1, 1)

    # The opening the cleared break belongs to is left alone: both its marks are skipped,
    # nothing is written and the block keeps what it has.
    before = _state(book)
    skipped = _apply_with(book, listed["detection_hash"], skip_openings=[heading_id])
    assert skipped.status_code == 200, skipped.get_json()
    result = skipped.get_json()
    SceneBreakApplyResult.model_validate(result)
    assert (result["written_count"], result["already_set_count"], result["skipped_count"]) == (
        0,
        2,
        2,
    )
    statuses = {(item["segment_id"], item["mark"]): item["status"] for item in result["marks"]}
    assert statuses[(break_id, "scene_break_after")] == "skipped"
    assert statuses[(heading_id, "scene_heading")] == "skipped"
    assert _state(book) == before
    assert _marks(book)[break_id] == {"scene_break_after": False}

    # Without a skip list a cleared mark is written again, as before.
    written = apply(book, listed["detection_hash"])
    assert written.status_code == 200, written.get_json()
    assert written.get_json()["written_count"] == 1 and written.get_json()["skipped_count"] == 0
    assert _marks(book)[break_id] == {"scene_break_after": True}


def test_skipping_an_opening_leaves_every_one_of_its_blocks_unchanged(book):
    before = _state(book)
    listed = preview(book)
    # The separator opening 8 has the break on block 7; the heading at 5 has block 4 and itself.
    result = _apply_with(
        book, listed["detection_hash"], skip_openings=[book["segment_ids"][8]]
    ).get_json()
    assert (result["written_count"], result["skipped_count"]) == (3, 1)
    assert [(item["segment_id"], item["status"]) for item in result["marks"]] == [
        (book["segment_ids"][1], "written"),
        (book["segment_ids"][4], "written"),
        (book["segment_ids"][5], "written"),
        (book["segment_ids"][7], "skipped"),
    ]
    assert _marks(book)[book["segment_ids"][7]] == {}
    assert _state(book)["revisions"] == before["revisions"]
    # A skipped opening that is a skipped (after a chapter title) one is a valid name too.
    assert (
        _apply_with(
            book, preview(book)["detection_hash"], skip_openings=[book["segment_ids"][1]]
        ).status_code
        == 200
    )


def test_skipping_something_that_is_not_an_opening_is_refused_with_its_remedy(book):
    before = _state(book)
    listed = preview(book)
    for unknown in (book["segment_ids"][3], "no-such-block"):
        refused = _apply_with(book, listed["detection_hash"], skip_openings=[unknown])
        assert refused.status_code == 422, refused.get_json()
        error = refused.get_json()["error"]
        assert error["code"] == "validation_error"
        assert (
            unknown in error["message"]
            and "Pass only the segment_id of a heading" in error["message"]
        )
        assert "heading, separator or skipped opening" in error["message"]
    assert _state(book) == before
    # A stale hash is still the first refusal.
    assert _apply_with(book, "sb1:stale", skip_openings=["no-such-block"]).status_code == 409


def test_a_manual_pause_on_a_marked_block_is_flagged_in_the_preview(book):
    break_id, heading_id = book["segment_ids"][4], book["segment_ids"][5]
    assert _patch_block(book, break_id, {"silence_after_ms": 900}).status_code == 200
    assert apply(book, preview(book)["detection_hash"]).status_code == 200
    assert _patch_block(book, heading_id, {"silence_after_ms": 400}).status_code == 200
    listed = preview(book)
    flagged = {
        item["segment_id"]
        for item in [*listed["headings"], *listed["breaks"]]
        if item["manual_pause_overrides"]
    }
    # The marks are set already, and the manual pause still wins: both are flagged.
    assert flagged == {break_id, heading_id}
    assert listed["counts"]["manual_pause_overrides"] == 2
    SceneBreakPreview.model_validate(listed)
    # The mark has no effect while the manual pause is there.
    assert _pauses(book, generation_run_id=book["run_id"])[4] == 900
    cleared = _patch_block(book, break_id, {"silence_after_ms": None})
    assert cleared.status_code == 200, cleared.get_json()
    assert preview(book)["counts"]["manual_pause_overrides"] == 1


def test_a_block_that_is_both_a_heading_and_a_break_block_is_counted_once(book):
    heading_id = book["segment_ids"][5]
    assert _patch_block(book, heading_id, {"silence_after_ms": 400}).status_code == 200
    # A separator right after the heading puts the break on the heading row itself.
    with book["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, book["segment_ids"][6]).text = "* * *"
    listed = preview(book)
    assert heading_id in {item["segment_id"] for item in listed["headings"]}
    assert heading_id in {item["segment_id"] for item in listed["breaks"]}
    assert listed["counts"]["manual_pause_overrides"] == 1


def test_a_heading_mark_the_rule_does_not_find_is_listed_as_unmatched(book):
    undashed = book["segment_ids"][6]  # "Draconia.": not a heading in place
    assert _patch_block(book, undashed, {"scene_heading": True}).status_code == 200
    listed = preview(book)
    assert [(item["segment_id"], item["text"]) for item in listed["unmatched_headings"]] == [
        (undashed, "Draconia.")
    ]
    assert listed["counts"]["unmatched_headings"] == 1
    # Listed for information: it is neither a heading item nor part of the hash.
    assert undashed not in {item["segment_id"] for item in listed["headings"]}
    SceneBreakPreview.model_validate(listed)


def test_a_run_of_heading_rows_is_one_opening_in_the_preview(book):
    # "Draconia." read as a second heading row right after heading 5.
    with book["services"]["database"].session() as session:
        plan_blocks.block_by_id(
            session, book["segment_ids"][6]
        ).text = "Late Evening — The Citadel."
    listed = preview(book)
    assert [item["segment_id"] for item in listed["headings"]] == _ids(book, HEADINGS)
    assert (book["segment_ids"][6], "after_scene_heading") in [
        (item["segment_id"], item["reason"]) for item in listed["skipped"]
    ]
    # Only the run's first row gets the mark.
    assert apply(book, listed["detection_hash"]).status_code == 200
    assert _marks(book)[book["segment_ids"][6]] == {}


def test_a_heading_row_right_after_a_stored_heading_mark_continues_that_opening(book):
    # Row 2 carries a heading mark the rule does not find (preparation's undashed route,
    # say); row 3 reads as a heading too, and continues that opening.
    marked, follower = book["segment_ids"][2], book["segment_ids"][3]
    assert _patch_block(book, marked, {"scene_heading": True}).status_code == 200
    with book["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, follower).text = "Anna — The Hall."
    listed = preview(book)
    assert [item["segment_id"] for item in listed["headings"]] == _ids(book, HEADINGS)
    assert (follower, "after_scene_heading") in [
        (item["segment_id"], item["reason"]) for item in listed["skipped"]
    ]
    assert [item["segment_id"] for item in listed["breaks"]] == _ids(book, BREAKS)
    assert apply(book, listed["detection_hash"]).status_code == 200
    marks = _marks(book)
    # No second opening: no break on the marked row, no heading mark on the follower.
    assert marks[marked] == {"scene_heading": True}
    assert marks[follower] == {}


def test_a_heading_mark_on_a_chapter_title_does_not_take_the_heading_after_it(book):
    title_id, heading_id = book["segment_ids"][0], book["segment_ids"][1]
    assert _patch_block(book, title_id, {"scene_heading": True}).status_code == 200
    listed = preview(book)
    assert heading_id in {item["segment_id"] for item in listed["headings"]}
    # It keeps its own skip (no break after a chapter title), not a continuation's.
    assert (heading_id, "after_chapter_title") in [
        (item["segment_id"], item["reason"]) for item in listed["skipped"]
    ]
    assert (heading_id, "after_scene_heading") not in [
        (item["segment_id"], item["reason"]) for item in listed["skipped"]
    ]


def test_a_null_mark_is_refused_with_its_remedy_and_changes_nothing(book):
    block_id = book["segment_ids"][4]
    assert apply(book, preview(book)["detection_hash"]).status_code == 200
    before = _state(book)
    for key in ("scene_break_after", "scene_heading"):
        single = _patch_block(book, block_id, {key: None})
        assert single.status_code == 422, single.get_json()
        error = single.get_json()["error"]
        assert error["code"] == "validation_error"
        detail = json.dumps(error["details"])
        assert f"{key} cannot be null" in detail
        assert "send true to mark the block or false to clear the mark" in detail
        batch = book["client"].patch(
            f"/api/v1/sessions/{book['session_id']}/generation-segments",
            json={
                "updates": [
                    {
                        "id": block_id,
                        "revision": _block(book, block_id).revision,
                        "changes": {key: None},
                    }
                ]
            },
            headers={**book["headers"], "Idempotency-Key": str(uuid.uuid4())},
        )
        assert batch.status_code == 422, batch.get_json()
        assert f"{key} cannot be null" in json.dumps(batch.get_json()["error"]["details"])
    assert _marks(book)[block_id] == {"scene_break_after": True}
    assert _state(book) == before
    # Leaving the field out keeps the mark, and false clears it.
    assert _patch_block(book, block_id, {"marked": True}).status_code == 200
    assert _marks(book)[block_id] == {"scene_break_after": True}
    assert _patch_block(book, block_id, {"scene_break_after": False}).status_code == 200
    assert _marks(book)[block_id] == {"scene_break_after": False}


def test_the_segment_edit_does_not_import_the_scene_break_modules():
    """The edit refuses marks with content through scene_break_rows alone (7-A1, REQ-18)."""

    import ast
    from pathlib import Path

    import pandrator.web.generation.generation_segment_edits as segment_edits

    tree = ast.parse(Path(segment_edits.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not {
        name for name in imported if name.endswith(("scene_break_marks", "scene_break_proposals"))
    }
    assert any(name.endswith("scene_break_rows") for name in imported)


def test_the_contract_offers_the_marks_as_plain_booleans():
    """Null is refused, so the edit contract shows neither null nor a null default (F10)."""

    from pandrator.web.http.schemas import GenerationSegmentUpdate

    properties = GenerationSegmentUpdate.model_json_schema()["properties"]
    for key in ("scene_break_after", "scene_heading"):
        assert properties[key]["type"] == "boolean"
        assert "default" not in properties[key] and "anyOf" not in properties[key]


def test_a_heading_row_after_a_node_kind_heading_block_continues_it(book):
    heading_block, follower = book["segment_ids"][2], book["segment_ids"][3]
    with book["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, heading_block).node_kind = "heading"
        plan_blocks.block_by_id(session, follower).text = "Anna — The Hall."
    listed = preview(book)
    assert (follower, "after_scene_heading") in [
        (item["segment_id"], item["reason"]) for item in listed["skipped"]
    ]
    assert heading_block not in {item["segment_id"] for item in listed["breaks"]}
    assert follower not in {item["segment_id"] for item in listed["headings"]}


def test_unmatched_headings_excludes_non_paragraph_rows(book):
    title_id = book["segment_ids"][0]
    assert _patch_block(book, title_id, {"scene_heading": True}).status_code == 200
    listed = preview(book)
    assert listed["unmatched_headings"] == []
    assert listed["counts"]["unmatched_headings"] == 0


def test_text_edit_and_clearing_optimized_text_preserve_scene_marks(book):
    block_id = book["segment_ids"][4]
    assert (
        _patch_block(
            book, block_id, {"scene_break_after": True, "scene_heading": False}
        ).status_code
        == 200
    )
    opt = _patch_block(book, block_id, {"optimized_text": "He left the room."})
    assert opt.status_code == 200, opt.get_json()
    opt_id = opt.get_json()["id"]
    # Editing display text runs speech_plan_json = {} internally and must restore scene marks.
    edited = _patch_block(book, opt_id, {"text": "He walked out of the library."})
    assert edited.status_code == 200, edited.get_json()
    new_id = edited.get_json()["id"]
    assert {
        key: value
        for key, value in (_block(book, new_id).speech_plan_json or {}).items()
        if key in {"scene_break_after", "scene_heading"}
    } == {"scene_break_after": True, "scene_heading": False}
    # Clearing optimized_text also resets speech_plan_json and must preserve both marks.
    cleared = _patch_block(book, new_id, {"optimized_text": ""})
    assert cleared.status_code == 200, cleared.get_json()
    final_id = cleared.get_json()["id"]
    assert {
        key: value
        for key, value in (_block(book, final_id).speech_plan_json or {}).items()
        if key in {"scene_break_after", "scene_heading"}
    } == {"scene_break_after": True, "scene_heading": False}


def test_scene_mark_changes_stale_current_selection_assemblies(book):
    database = book["services"]["database"]
    with database.immediate_session() as session:
        existing = session.get(m.OutputAssembly, book["assembly_id"])
        assert existing is not None and existing.artifact_id is not None
        assembly = m.OutputAssembly(
            id=m.new_id(),
            session_id=book["session_id"],
            generation_run_id=None,
            status="completed",
            artifact_id=existing.artifact_id,
            settings_json={"takes": []},
        )
        session.add(assembly)
        assembly_id, artifact_id = assembly.id, existing.artifact_id

    # Batch apply invalidates current-selection assemblies and their artifacts.
    assert apply(book, preview(book)["detection_hash"]).status_code == 200
    with database.session() as session:
        assert session.get(m.OutputAssembly, assembly_id).status == "stale"
        assert session.get(m.Artifact, artifact_id).state == "stale"

    # Reset and verify single-segment scene-mark clear also marks them stale.
    with database.immediate_session() as session:
        session.get(m.OutputAssembly, assembly_id).status = "completed"
        session.get(m.Artifact, artifact_id).state = "current"
    assert (
        _patch_block(book, book["segment_ids"][4], {"scene_break_after": False}).status_code == 200
    )
    with database.session() as session:
        assert session.get(m.OutputAssembly, assembly_id).status == "stale"
        assert session.get(m.Artifact, artifact_id).state == "stale"


def test_marking_and_clearing_preserve_blocks_and_takes_with_performance_mode_off(case):
    plain = _book(case, segments=SCENE_BOOK)
    services = plain["services"]
    with services["database"].session() as session:
        plan_blocks.block_by_id(session, plain["segment_ids"][8]).optimized_text = "Pause."
    services["workspace_settings"].update(plain["session_id"], "output", 0, {"format": "wav"})
    run_id = services["generation"].start(plain["session_id"])["id"]
    _complete_with_takes(plain, run_id)
    _assemble(plain, run_id)
    before = _state(plain)

    listed = preview(plain)
    assert apply(plain, listed["detection_hash"]).status_code == 200
    _assert_only_marks_changed(before, _state(plain), _ids(plain, [*HEADINGS, *BREAKS]))
    assert _pauses(plain) == PLAYLIST_MARKED

    cleared = _patch_block(plain, plain["segment_ids"][4], {"scene_break_after": False})
    assert cleared.status_code == 200
    _assert_only_marks_changed(before, _state(plain), _ids(plain, [*HEADINGS, *BREAKS]))
    assert _pauses(plain)[4] == 700
