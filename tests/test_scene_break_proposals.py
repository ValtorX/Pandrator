"""An LLM pass proposes unmarked scene breaks; only the accepted ones are marked, in place.

The pass is a background job (``scene_breaks.propose``) that writes no mark and no pause:
its result holds only ids, ordinals and reasons. The preview lists the latest request's
proposals beside the rule's openings, and an apply marks the accepted ones with
``scene_break_after`` on the block before the opening, as the rule's apply does. The model
is stubbed, as the other LLM pass tests do; no network is used.
"""

from __future__ import annotations

import contextlib
import json
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from pandrator.logic.scene_breaks import SceneRow, detect_scene_breaks
from pandrator.web.cast.scene_break_rows import MarkedRow
from pandrator.web.db import models as m
from pandrator.web.jobs.jobs import Worker
from pandrator.web.plans.scene_break_openapi import SceneBreakApplyResult, SceneBreakPreview
from pandrator.web.plans.scene_break_proposals import (
    NO_PROVIDER_MESSAGE,
    PROPOSALS_CHANGED_MESSAGE,
    PROPOSE_JOB_KIND,
    SYSTEM_PROMPT,
    acceptable_proposals,
    chapter_ranges,
    parse_openings,
    proposal_batches,
    reading_rows,
    resolve_range,
    run_scene_break_proposals,
)
from tests.test_playlist_pause_projection import _assemble, _book, _pauses
from tests.test_scene_break_marks import (
    BREAKS,
    HEADINGS,
    MANIFEST_BEFORE,
    PLAYLIST_BEFORE,
    SCENE_BOOK,
    _assert_only_marks_changed,
    _ids,
    _marks,
    apply,
    preview,
)
from tests.test_scene_break_marks import book as book
from tests.test_segment_pause_edit import _block, _state

pytest_plugins = ("tests.test_performance_plans",)

SECRET = "sk-scene-proposals-secret-value"


def _settings(*_args, **_kwargs):
    """A provider the app could use; its credential must never reach a payload or result."""

    return (
        SimpleNamespace(
            provider_configs=[{"id": "local", "api_key": SECRET}],
            default_model="local/test",
            request_timeout_seconds=600,
            provider_binding_id=None,
            workspace_id=None,
        ),
        "local/test",
    )


def _reply(content: str):
    from pandrator.logic.llm_handler import ChatCompletionResult

    return ChatCompletionResult(
        content=content,
        model="local/test",
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )


def _llm(chosen: dict[int, str], calls: list[dict[str, Any]] | None = None):
    """A model that names the chosen ordinals found among the rows of each request."""

    def respond(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        request = json.loads(kwargs["messages"][1]["content"])
        valid = {row["ordinal"] for row in request["rows"] if "kind" not in row}
        return _reply(
            json.dumps(
                {
                    "openings": [
                        {"ordinal": ordinal, "reason": reason}
                        for ordinal, reason in chosen.items()
                        if ordinal in valid
                    ]
                }
            )
        )

    return respond


@contextlib.contextmanager
def stubbed(side_effect):
    """The configured provider and the model, both stubbed; yields the model's mock."""

    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings", side_effect=_settings
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata", side_effect=side_effect
        ) as model,
    ):
        yield model


def ask(book: dict, body: dict | None = None, key: str | None = None):
    return book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/proposals",
        json=body or {},
        headers={**book["headers"], "Idempotency-Key": key or f"propose:{uuid.uuid4()}"},
    )


def run_job(book: dict) -> None:
    services = book["services"]
    # The fixture's run left its job queued; a proposal job runs beside it, as it would
    # beside a running render.
    worker = Worker(
        services["jobs"],
        "scene-proposals-test",
        services["workflow_handlers"].handlers(),
        kinds=[PROPOSE_JOB_KIND],
    )
    assert worker.run_once()


def propose(book: dict, chosen: dict[int, str], body: dict | None = None) -> str:
    """Ask, let the job run against the stubbed model, and return the job id."""

    with stubbed(_llm(chosen)):
        queued = ask(book, body)
        assert queued.status_code == 202, queued.get_json()
        run_job(book)
    job_id = queued.get_json()["job_id"]
    with book["services"]["database"].session() as session:
        job = session.get(m.Job, job_id)
        assert job.status == "succeeded", job.error_message
    return job_id


def accept(book: dict, preview_result: dict, opening_indexes: list[int], key: str | None = None):
    return book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
        json={
            "detection_hash": preview_result["detection_hash"],
            "proposal_job_id": preview_result["proposal_set"]["job_id"],
            "accepted_proposals": _ids(book, opening_indexes),
        },
        headers={**book["headers"], "Idempotency-Key": key or f"accept:{uuid.uuid4()}"},
    )


# The rule lists openings 1, 5 and the separator 8. The model proposes 3 (a dialogue row
# after a plain paragraph), 7 (after the point-of-view name row), 6 (that name row, which
# directly follows the rule's heading 5, so it belongs to that opening and is dropped) and
# 1 (a rule heading).
CHOSEN = {1: "again", 3: "The scene jumps to the corridor.", 6: "Another viewpoint.", 7: "later"}


def test_asking_queues_a_job_and_writes_nothing_then_the_preview_lists_the_proposals(book):
    before = _state(book)
    rule = preview(book)
    assert rule["proposals"] == []
    assert rule["proposal_set"]["status"] == "none" and rule["proposal_set"]["job_id"] is None
    assert rule["counts"]["proposals"] == rule["counts"]["proposals_acceptable"] == 0
    calls: list[dict[str, Any]] = []
    with stubbed(_llm(CHOSEN, calls)):
        queued = ask(book)
        assert queued.status_code == 202, queued.get_json()
        job_id = queued.get_json()["job_id"]
        assert queued.get_json()["status"] == "queued"
        # Asking writes no mark and no pause, only the job.
        assert _state(book) == before
        assert _marks(book) == {block_id: {} for block_id in book["segment_ids"]}
        running = preview(book)
        assert running["proposals"] == []
        assert running["proposal_set"]["status"] == "running"
        assert running["proposal_set"]["job_id"] == job_id
        assert "queued, waiting for a worker" in running["proposal_set"]["message"]
        assert running["detection_hash"] == rule["detection_hash"]
        run_job(book)

    with book["services"]["database"].session() as session:
        job = session.get(m.Job, job_id)
        assert job.status == "succeeded", job.error_message
        assert job.session_id == book["session_id"]
        result = job.result_json
        usage = list(session.scalars(select(m.UsageEvent).where(m.UsageEvent.job_id == job_id)))
        stored = json.dumps([job.payload_json, result], ensure_ascii=False)
    assert result["plan_revision_id"] == book["revision_id"]
    assert result["model"] == "local/test"
    assert (result["first_chapter"], result["last_chapter"], result["chapter_count"]) == (1, 1, 1)
    # Only ids, ordinals and reasons are stored, no row text and no credential. Row 1 is a
    # heading the rule finds: the request marks it, so the model may not name it.
    assert [(item["segment_id"], item["ordinal"]) for item in result["proposals"]] == [
        (book["segment_ids"][index], index) for index in sorted(set(CHOSEN) - {1})
    ]
    assert SECRET not in stored and "Rain had been tapping" not in stored
    assert [event.stage for event in usage] == ["scene_break_proposals"]
    assert usage[0].input_tokens == 10 and usage[0].output_tokens == 5
    # The request sent the system prompt and rows, with the plan's ordinals as ids.
    assert len(calls) == 1 and calls[0]["messages"][0]["content"] == SYSTEM_PROMPT
    sent = json.loads(calls[0]["messages"][1]["content"])
    assert [row["ordinal"] for row in sent["rows"]] == list(range(10))
    assert {row["ordinal"]: row["kind"] for row in sent["rows"] if "kind" in row} == {
        0: "chapter_title",
        1: "scene_heading",
        5: "scene_heading",
        8: "separator",
    }
    assert SECRET not in json.dumps(calls[0]["messages"], default=str)

    listed = preview(book)
    typed = SceneBreakPreview.model_validate(listed)
    assert typed.model_dump() == listed
    # The rule's openings and counts are unchanged; the proposals sit beside them.
    assert {key: listed[key] for key in ("headings", "breaks", "separators", "skipped")} == {
        key: rule[key] for key in ("headings", "breaks", "separators", "skipped")
    }
    assert listed["detection_hash"] == rule["detection_hash"]
    assert listed["proposal_set"] == {
        "job_id": job_id,
        "status": "succeeded",
        "message": "2 proposed openings, 2 acceptable.",
        "model": "local/test",
        "plan_revision_id": book["revision_id"],
        "first_chapter": 1,
        "last_chapter": 1,
        "chapter_count": 1,
    }
    # The rule's own opening (1) and the row right after its heading (6) are dropped; the
    # others carry their break block and reason.
    by_ordinal = {item["ordinal"]: item for item in listed["proposals"]}
    assert sorted(by_ordinal) == [3, 7]
    assert by_ordinal[3]["segment_id"] == book["segment_ids"][3]
    assert by_ordinal[3]["reason"] == "The scene jumps to the corridor."
    assert by_ordinal[3]["break_block"] == {
        "segment_id": book["segment_ids"][2],
        "ordinal": 2,
        "text": SCENE_BOOK[2]["text"],
        "already_marked": False,
        "cleared": False,
        "manual_pause_overrides": False,
    }
    assert (by_ordinal[3]["acceptable"], by_ordinal[3]["skipped"]) == (True, None)
    assert by_ordinal[7]["break_block"]["ordinal"] == 6  # the name row is a block too
    assert (by_ordinal[7]["acceptable"], by_ordinal[7]["skipped"]) == (True, None)
    assert listed["counts"]["proposals"] == 2 and listed["counts"]["proposals_acceptable"] == 2
    # Still nothing written.
    assert _state(book) == before
    assert _marks(book) == {block_id: {} for block_id in book["segment_ids"]}


def test_accepting_some_marks_only_their_break_blocks_in_place(book):
    before = _state(book)
    propose(book, CHOSEN)
    listed = preview(book)
    assert listed["counts"]["proposals_acceptable"] == 2
    # Accept proposal 3 (break block 2) only, with the rule's marks.
    response = accept(book, listed, [3])
    assert response.status_code == 200, response.get_json()
    applied = response.get_json()
    SceneBreakApplyResult.model_validate(applied)
    assert (applied["written_count"], applied["already_set_count"]) == (5, 0)
    sources = [(item["segment_id"], item["mark"], item["source"]) for item in applied["marks"]]
    assert sources[:4] == [
        (book["segment_ids"][1], "scene_heading", "rule"),
        (book["segment_ids"][4], "scene_break_after", "rule"),
        (book["segment_ids"][5], "scene_heading", "rule"),
        (book["segment_ids"][7], "scene_break_after", "rule"),
    ]
    assert sources[4] == (book["segment_ids"][2], "scene_break_after", "proposal")
    assert {item["status"] for item in applied["marks"]} == {"written"}
    marked = _ids(book, HEADINGS + BREAKS + [2])
    _assert_only_marks_changed(before, _state(book), marked)
    marks = _marks(book)
    # The unaccepted proposal (7, break block 6) writes nothing.
    assert marks[book["segment_ids"][6]] == {}
    assert marks[book["segment_ids"][2]] == {"scene_break_after": True}
    assert marks[book["segment_ids"][5]] == {"scene_heading": True}
    expected = [1750, 1000, 2000, 700, 2000, 1000, 700, 2000, 700, 700]
    assert _pauses(book, generation_run_id=book["run_id"]) == expected
    # The accepted proposal is an in-place mark: no node kind change, no revision.
    assert _block(book, book["segment_ids"][2]).node_kind == "paragraph"
    assert _state(book)["revisions"] == before["revisions"]
    # The book re-assembles with the extra scene pause; no take changed.
    assert _assemble(book, book["run_id"])[1] == [*expected[:-1], 0]
    # A repeat reports the marks as already set; the proposal is no longer acceptable.
    again = preview(book)
    assert [(item["ordinal"], item["skipped"]) for item in again["proposals"]] == [
        (3, "break_already_marked"),
        (7, None),
    ]
    refused = accept(book, again, [3])
    assert refused.status_code == 409
    assert refused.get_json()["error"]["code"] == "scene_break_proposals_changed"


def test_accepting_none_is_the_rule_apply_and_marks_no_proposal(book):
    before = _state(book)
    propose(book, CHOSEN)
    listed = preview(book)
    plain = apply(book, listed["detection_hash"])
    assert plain.status_code == 200, plain.get_json()
    assert {item["source"] for item in plain.get_json()["marks"]} == {"rule"}
    assert plain.get_json()["written_count"] == 4
    empty = book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
        json={
            "detection_hash": listed["detection_hash"],
            "proposal_job_id": listed["proposal_set"]["job_id"],
            "accepted_proposals": [],
        },
        headers={**book["headers"], "Idempotency-Key": f"accept:{uuid.uuid4()}"},
    )
    assert empty.status_code == 200, empty.get_json()
    assert (empty.get_json()["written_count"], empty.get_json()["already_set_count"]) == (0, 4)
    _assert_only_marks_changed(before, _state(book), _ids(book, HEADINGS + BREAKS))
    assert _pauses(book, generation_run_id=book["run_id"])[2] == PLAYLIST_BEFORE[2]


def test_apply_refuses_every_proposal_that_is_not_current_and_acceptable(book):
    propose(book, CHOSEN)
    listed = preview(book)
    job_id = listed["proposal_set"]["job_id"]
    before = _state(book)
    marks_before = _marks(book)

    def refused(response):
        assert response.status_code == 409, response.get_json()
        error = response.get_json()["error"]
        assert error["code"] == "scene_break_proposals_changed"
        assert error["message"] == PROPOSALS_CHANGED_MESSAGE
        assert "preview the scene breaks again" in error["message"].lower()
        assert _state(book) == before and _marks(book) == marks_before

    # An id nobody proposed, a rule opening the model also named, and a dropped proposal.
    for index in (4, 1, 6):
        refused(accept(book, listed, [3, index]))
    refused(accept(book, listed, [0]))
    # A job that is not the session's, not a proposal job or not finished.
    other = (
        book["client"]
        .post(
            "/api/v1/sessions",
            json={"name": "Another book", "workflow_kind": "audiobook"},
            headers=book["headers"],
        )
        .get_json()["id"]
    )
    with book["services"]["database"].session() as session:
        foreign = m.Job(
            kind=PROPOSE_JOB_KIND,
            workspace_id=session.get(m.Job, job_id).workspace_id,
            project_id=session.get(m.SessionRecord, other).project_id,
            session_id=other,
            status="succeeded",
            payload_json={},
            result_json=session.get(m.Job, job_id).result_json,
        )
        session.add(foreign)
        session.flush()
        foreign_id = foreign.id
        session.add(
            m.Job(
                kind="speech.performance",
                workspace_id=foreign.workspace_id,
                project_id=session.get(m.Job, job_id).project_id,
                session_id=book["session_id"],
                status="succeeded",
                payload_json={},
                result_json=foreign.result_json,
            )
        )
        session.flush()
        wrong_kind = session.scalar(select(m.Job.id).where(m.Job.kind == "speech.performance"))
    for bad_id in (foreign_id, wrong_kind, "no-such-job"):
        refused(
            book["client"].post(
                f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
                json={
                    "detection_hash": listed["detection_hash"],
                    "proposal_job_id": bad_id,
                    "accepted_proposals": _ids(book, [3]),
                },
                headers={**book["headers"], "Idempotency-Key": f"accept:{uuid.uuid4()}"},
            )
        )
    with book["services"]["database"].session() as session:
        session.get(m.Job, job_id).status = "failed"
    refused(accept(book, listed, [3]))
    with book["services"]["database"].session() as session:
        session.get(m.Job, job_id).status = "succeeded"
    # Accepted ids need the job that proposed them.
    no_job = book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
        json={
            "detection_hash": listed["detection_hash"],
            "accepted_proposals": _ids(book, [3]),
        },
        headers={**book["headers"], "Idempotency-Key": f"accept:{uuid.uuid4()}"},
    )
    assert no_job.status_code == 422
    assert "proposal_job_id" in no_job.get_json()["error"]["message"]
    # The same request with a proposed, acceptable id is applied.
    assert accept(book, listed, [3, 7]).status_code == 200


def test_proposals_belong_to_the_plan_revision_they_were_made_on(book):
    job_id = propose(book, CHOSEN)
    listed = preview(book)
    assert listed["proposal_set"]["status"] == "succeeded"
    # A text edit makes a new active revision: the proposals no longer apply.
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
    stale = preview(book)
    assert stale["plan_revision_id"] != book["revision_id"]
    assert stale["proposals"] == []
    assert stale["proposal_set"]["status"] == "stale"
    assert stale["proposal_set"]["job_id"] == job_id
    assert "Ask again" in stale["proposal_set"]["message"]
    before = _state(book)
    response = book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
        json={
            "detection_hash": stale["detection_hash"],
            "proposal_job_id": job_id,
            "accepted_proposals": _ids(book, [3]),
        },
        headers={**book["headers"], "Idempotency-Key": f"accept:{uuid.uuid4()}"},
    )
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "scene_break_proposals_changed"
    assert _state(book) == before
    # A job queued on the old revision fails rather than proposing on the new one.
    with book["services"]["database"].session() as session:
        payload = dict(session.get(m.Job, job_id).payload_json)
    with (
        stubbed(_llm(CHOSEN)),
        pytest.raises(ValueError, match="Ask for scene-break proposals again"),
    ):
        run_scene_break_proposals(
            book["services"]["workflow_handlers"], payload, lambda *_a: None, threading.Event()
        )


def test_the_provider_is_checked_before_a_job_is_queued(book):
    def unconfigured(*_args, **_kwargs):
        raise ValueError("Configure an enabled LLM provider and select a default model.")

    with patch(
        "pandrator.web.providers.provider_settings.build_llm_settings", side_effect=unconfigured
    ):
        response = ask(book)
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "llm_provider_required"
    # The provider module's own remedy is kept, not replaced by the generic one.
    assert error["message"] == "Configure an enabled LLM provider and select a default model."
    with book["services"]["database"].session() as session:
        assert session.scalar(select(m.Job.id).where(m.Job.kind == PROPOSE_JOB_KIND)) is None

    def bound(*_args, **_kwargs):
        raise ValueError("This workspace has no credential bound for the provider.")

    with patch("pandrator.web.providers.provider_settings.build_llm_settings", side_effect=bound):
        assert ask(book).get_json()["error"]["message"] == (
            "This workspace has no credential bound for the provider."
        )

    def silent(*_args, **_kwargs):
        raise ValueError()

    with patch("pandrator.web.providers.provider_settings.build_llm_settings", side_effect=silent):
        assert ask(book).get_json()["error"]["message"] == NO_PROVIDER_MESSAGE
    with book["services"]["database"].session() as session:
        assert session.scalar(select(m.Job.id).where(m.Job.kind == PROPOSE_JOB_KIND)) is None


def test_no_plan_and_a_bad_range_name_their_remedy(book, case):
    created = case["client"].post(
        "/api/v1/sessions",
        json={"name": "No plan yet", "workflow_kind": "audiobook"},
        headers=case["headers"],
    )
    empty = {**case, "session_id": created.get_json()["id"]}
    with stubbed(_llm({})):
        missing = ask(empty)
        assert missing.status_code == 404, missing.get_json()
        assert "Prepare the narration" in missing.get_json()["error"]["message"]
        assert ask({**case, "session_id": "missing-session"}).status_code == 404
        for body in (
            {"first_chapter": 2},
            {"last_chapter": 2},
            {"first_chapter": 1, "last_chapter": 3},
        ):
            response = ask(book, body)
            assert response.status_code == 422, (body, response.get_json())
            assert "1 chapter." in response.get_json()["error"]["message"]
        reversed_range = ask(book, {"first_chapter": 3, "last_chapter": 1})
        assert reversed_range.status_code == 422
        assert ask(book, {"first_chapter": 0}).status_code == 422
        assert ask(book, {"unknown": 1}).status_code == 422
        no_key = book["client"].post(
            f"/api/v1/sessions/{book['session_id']}/scene-breaks/proposals",
            json={},
            headers=book["headers"],
        )
        assert no_key.status_code == 400
    with book["services"]["database"].session() as session:
        assert session.scalar(select(m.Job.id).where(m.Job.kind == PROPOSE_JOB_KIND)) is None


def test_a_request_already_running_is_refused_naming_the_job_and_a_replay_is_replayed(book):
    with stubbed(_llm(CHOSEN)):
        queued = ask(book, key="propose-once-key")
        assert queued.status_code == 202
        job_id = queued.get_json()["job_id"]
        replay = ask(book, key="propose-once-key")
        assert replay.status_code == 202
        assert replay.headers.get("Idempotency-Replayed") == "true"
        assert replay.get_json() == queued.get_json()
        again = ask(book)
        assert again.status_code == 409, again.get_json()
        error = again.get_json()["error"]
        assert error["code"] == "scene_break_proposals_running"
        assert job_id in error["message"] and "Wait for it" in error["message"]
        assert error["details"] == {"job_id": job_id}
        assert ask(book, {"first_chapter": 1}, key="propose-once-key").status_code == 409
        run_job(book)
        # Finished: a new request is accepted again.
        assert ask(book).status_code == 202
    with book["services"]["database"].session() as session:
        jobs = list(session.scalars(select(m.Job.id).where(m.Job.kind == PROPOSE_JOB_KIND)))
    assert len(jobs) == 2


def test_an_unusable_reply_is_retried_once_with_the_error_then_the_job_fails(book):
    replies = iter(["this is not json", json.dumps({"openings": [{"ordinal": 3, "reason": "ok"}]})])
    calls: list[dict[str, Any]] = []

    def second_time_valid(**kwargs):
        calls.append(kwargs)
        return _reply(next(replies))

    with stubbed(second_time_valid):
        queued = ask(book)
        run_job(book)
        job_id = queued.get_json()["job_id"]
    assert len(calls) == 2
    retry = calls[1]["messages"]
    assert [message["role"] for message in retry] == ["system", "user", "assistant", "user"]
    assert "not a JSON object" in retry[3]["content"]
    assert [item["ordinal"] for item in preview(book)["proposals"]] == [3]

    # Unknown ids twice: the job fails naming the batch and the remedy, and stores nothing.
    unknown = _reply(json.dumps({"openings": [{"ordinal": 0, "reason": "a title"}]}))
    with stubbed(lambda **_kwargs: unknown) as model:
        queued = ask(book)
        run_job(book)
    assert model.call_count == 2
    failed_id = queued.get_json()["job_id"]
    with book["services"]["database"].session() as session:
        job = session.get(m.Job, failed_id)
        assert job.status == "failed"
        assert job.result_json is None
        assert "batch 1 of 1" in job.error_message
        assert "Ask again" in job.error_message and "default model" in job.error_message
        assert "ordinals are not rows you may name: 0" in job.error_message
    after = preview(book)
    assert after["proposals"] == []
    assert after["proposal_set"]["status"] == "failed"
    assert after["proposal_set"]["job_id"] == failed_id != job_id
    assert "batch 1 of 1" in after["proposal_set"]["message"]


def test_a_cancelled_request_stores_no_proposals_and_the_preview_says_so(book):
    cancelled = threading.Event()
    cancelled.set()
    payload = {
        "session_id": book["session_id"],
        "plan_revision_id": book["revision_id"],
        "first_chapter": 1,
        "last_chapter": 1,
    }
    with stubbed(_llm(CHOSEN)) as model:
        result = run_scene_break_proposals(
            book["services"]["workflow_handlers"], payload, lambda *_a: None, cancelled
        )
        assert model.call_count == 0
        assert result == {"cancelled": True}
        queued = ask(book)
        with book["services"]["database"].session() as session:
            job = session.get(m.Job, queued.get_json()["job_id"])
            job.status, job.result_json = "canceled", result
        listed = preview(book)
        assert listed["proposals"] == []
        assert listed["proposal_set"]["status"] == "canceled"
        assert "cancelled" in listed["proposal_set"]["message"]
        assert "Ask again" in listed["proposal_set"]["message"]
        assert accept(book, listed, [3]).status_code == 409
        # A cancelled request no longer blocks a new one.
        assert ask(book).status_code == 202


def test_cancelling_through_the_queue_while_the_job_runs_ends_it_canceled(book):
    from pandrator.web.plans import scene_break_proposals as module

    real_batches = module.proposal_batches
    queued = None
    calls = []

    def small_batches(rows, first, last, **kwargs):
        return real_batches(rows, first, last, batch_rows=4, **kwargs)

    def model(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            # The person cancels while the first batch is out; the worker's monitor sets the
            # handler's event, which the next batch sees. The call waits for it.
            book["services"]["jobs"].request_cancel(queued.get_json()["job_id"])
            assert kwargs["cancel_event"].wait(10)
        return _llm(CHOSEN)(**kwargs)

    with patch.object(module, "proposal_batches", small_batches), stubbed(model):
        queued = ask(book)
        assert queued.status_code == 202
        run_job(book)
    assert len(calls) == 1  # the second batch never asked the model
    job_id = queued.get_json()["job_id"]
    with book["services"]["database"].session() as session:
        job = session.get(m.Job, job_id)
        assert job.status == "canceled"
        events = list(session.scalars(select(m.UsageEvent).where(m.UsageEvent.job_id == job_id)))
    assert [event.stage for event in events] == ["scene_break_proposals"]
    assert events[0].input_tokens == 10
    listed = preview(book)
    assert listed["proposals"] == []
    assert listed["proposal_set"]["status"] == "canceled"
    with stubbed(_llm(CHOSEN)):
        assert ask(book).status_code == 202


def test_a_failed_request_is_shown_with_the_jobs_message(book):
    with stubbed(_llm(CHOSEN)):
        queued = ask(book)
    with book["services"]["database"].session() as session:
        job = session.get(m.Job, queued.get_json()["job_id"])
        job.status, job.error_message = "failed", "The provider refused the request."
    listed = preview(book)
    assert listed["proposals"] == []
    assert listed["proposal_set"]["status"] == "failed"
    assert "The provider refused the request." in listed["proposal_set"]["message"]
    with book["services"]["database"].session() as session:
        job = session.get(m.Job, queued.get_json()["job_id"])
        job.error_message = "Provider at http://127.0.0.1:9999 refused the request."
    assert "127.0.0.1" in preview(book)["proposal_set"]["message"]
    with patch("pandrator.web.http_lifecycle.ApiGuards.caller_sees_the_host", return_value=False):
        message = preview(book)["proposal_set"]["message"]
        assert "127.0.0.1" not in message and "Ask again" in message
        with patch(
            "pandrator.web.plans.scene_break_routes.require_llm_provider",
            side_effect=ValueError("Provider at http://127.0.0.1:9999 failed. Try again."),
        ):
            refused = ask(book)
        assert refused.status_code == 422
        assert b"127.0.0.1" not in refused.data and b"Try again" in refused.data
    # The job's message ends in a full stop before "Ask again", or says there was none.
    for given, shown in (
        ("The provider refused the request", "failed: The provider refused the request. Ask again"),
        (None, "failed: no message was given. Ask again"),
        ("  ", "failed: no message was given. Ask again"),
        ("Why?", "failed: Why? Ask again"),
    ):
        with book["services"]["database"].session() as session:
            session.get(m.Job, queued.get_json()["job_id"]).error_message = given
        assert shown in preview(book)["proposal_set"]["message"]


def test_an_empty_reply_fails_the_job_at_once_naming_the_provider(book):
    # The provider call gave nothing back (no model resolved, or it failed after its retries).
    empty = _reply("")
    with stubbed(lambda **_kwargs: empty) as model:
        queued = ask(book)
        run_job(book)
    assert model.call_count == 1
    job_id = queued.get_json()["job_id"]
    with book["services"]["database"].session() as session:
        job = session.get(m.Job, job_id)
        assert job.status == "failed" and job.result_json is None
        for words in ("no reply", "batch 1 of 1", "provider", "credentials", "default model"):
            assert words in job.error_message
        assert "unusable" not in job.error_message
        events = list(session.scalars(select(m.UsageEvent).where(m.UsageEvent.job_id == job_id)))
    assert [event.stage for event in events] == ["scene_break_proposals"]


def test_a_chapter_range_limits_what_the_model_reads(case):
    book = _book(
        case,
        segments=[
            {"text": "Chapter One", "node_kind": "chapter_marker", "paragraph": "yes"},
            {"text": "The first chapter opens.", "paragraph": "yes"},
            {"text": "It goes on.", "paragraph": "yes"},
            {"text": "Chapter Two", "node_kind": "chapter_marker", "paragraph": "yes"},
            {"text": "The second chapter opens.", "paragraph": "yes"},
            {"text": "Weeks later, she left.", "paragraph": "yes"},
        ],
    )
    calls: list[dict[str, Any]] = []
    with stubbed(_llm({2: "in chapter one", 5: "weeks pass"}, calls)):
        assert ask(book, {"first_chapter": 3}).status_code == 422
        queued = ask(book, {"first_chapter": 2, "last_chapter": 2})
        assert queued.status_code == 202, queued.get_json()
        run_job(book)
        sent = json.loads(calls[0]["messages"][1]["content"])
        # Chapter 2 alone, with no context from chapter 1: only the range's rows are sent.
        assert [row["ordinal"] for row in sent["rows"]] == [3, 4, 5]
        assert sent["context_before"] == []
        listed = preview(book)
        assert len(calls) == 1
        assert [item["ordinal"] for item in listed["proposals"]] == [5]
        assert (
            listed["proposal_set"]["first_chapter"] == listed["proposal_set"]["last_chapter"] == 2
        )
        assert listed["proposal_set"]["chapter_count"] == 2
        assert listed["proposals"][0]["break_block"]["ordinal"] == 4
        # The whole book is the default.
        assert ask(book).status_code == 202
        run_job(book)
        assert len(calls) == 2
        whole = json.loads(calls[1]["messages"][1]["content"])
        assert [row["ordinal"] for row in whole["rows"]] == list(range(6))
        assert [item["ordinal"] for item in preview(book)["proposals"]] == [2, 5]


def _row(index: int, text: str, node_kind: str = "paragraph") -> SceneRow:
    return SceneRow(f"id-{index}", index, node_kind, text)


def test_chapters_start_at_the_kth_chapter_marker_and_rows_before_the_first_belong_to_chapter_1():
    rows = [
        _row(0, "Prologue text."),
        _row(1, "Chapter One", "chapter_marker"),
        _row(2, "Text."),
        _row(3, "Chapter Two", "chapter_marker"),
        _row(4, "Text."),
        _row(5, "Text."),
        _row(6, "Chapter Three", "chapter_marker"),
    ]
    assert chapter_ranges(rows) == [(0, 3), (3, 6), (6, 7)]
    # A book that opens with a title: the first chapter starts at it.
    assert chapter_ranges(rows[1:]) == [(0, 2), (2, 5), (5, 6)]
    assert chapter_ranges([_row(0, "No titles at all.")]) == [(0, 1)]
    assert chapter_ranges([]) == [(0, 0)]
    assert resolve_range(rows, None, None) == (1, 3, 3)
    assert resolve_range(rows, 2, None) == (2, 3, 3)
    assert resolve_range(rows, None, 2) == (1, 2, 3)
    for first, last in ((0, 1), (2, 1), (1, 4), (4, 4)):
        with pytest.raises(ValueError, match="3 chapters"):
            resolve_range(rows, first, last)


def test_batches_hold_about_sixty_rows_with_context_and_cap_a_rows_text():
    rows = [_row(0, "Chapter One", "chapter_marker")]
    rows += [_row(index, f"Paragraph number {index}.") for index in range(1, 131)]
    rows += [_row(131, "* * *"), _row(132, "x" * 5000), _row(133, "Chapter Two", "chapter_marker")]
    rows += [_row(134, "Another chapter.")]
    batches = proposal_batches(rows, 1, 1)
    assert [len(batch.valid) for batch in batches] == [60, 60, 11]
    assert batches[0].request["context_before"] == []
    assert [row["ordinal"] for row in batches[1].request["context_before"]] == [57, 58, 59, 60]
    # The title and the separator are shown but cannot be named.
    assert 0 not in batches[0].valid and 131 not in batches[2].valid
    assert {row["ordinal"]: row["kind"] for row in batches[2].request["rows"] if "kind" in row} == {
        131: "separator"
    }
    long_row = next(row for row in batches[2].request["rows"] if row["ordinal"] == 132)
    assert len(long_row["text"]) == 1200 and long_row["text"].endswith("…")
    # Chapter 2 alone starts after chapter 1, and none of chapter 1's rows is sent as context.
    second = proposal_batches(rows, 2, 2)
    assert [batch.first_ordinal for batch in second] == [133]
    assert second[0].request["context_before"] == []
    assert second[0].request["rows"][0] == {
        "ordinal": 133,
        "text": "Chapter Two",
        "kind": "chapter_title",
    }
    assert reading_rows([_row(0, "cue", "subtitle_cue"), _row(1, "text")]) == [_row(1, "text")]


def test_a_batch_also_closes_at_its_character_budget_but_holds_one_row():
    from pandrator.web.plans.scene_break_proposals import BATCH_CHARS

    rows = [_row(0, "Chapter One", "chapter_marker")]
    rows += [_row(index, f"{index:04d} " + "w" * 995) for index in range(1, 51)]  # 1000 each
    batches = proposal_batches(rows, 1, 1)
    per_batch = BATCH_CHARS // 1000
    assert [len(batch.valid) for batch in batches] == [
        per_batch - 1,
        per_batch,
        50 - 2 * per_batch + 1,
    ]
    assert all(len(row["text"]) <= 1000 for batch in batches for row in batch.request["rows"])
    # A budget smaller than one row still sends one nameable row a request.
    tiny = proposal_batches(rows, 1, 1, batch_chars=10)
    assert [len(batch.valid) for batch in tiny] == [1] * 50
    assert {ordinal for batch in tiny for ordinal in batch.valid} == set(range(1, 51))


def test_replies_are_parsed_strictly():
    valid = frozenset({3, 4, 5})
    assert parse_openings('{"openings": []}', valid) == []
    assert parse_openings(
        '```json\n{"openings": [{"ordinal": "4", "reason": " a \\n b "}, {"ordinal": 3}]}\n```',
        valid,
    ) == [(3, ""), (4, "a b")]
    # Duplicates collapse; an over-long reason is capped.
    assert parse_openings(
        json.dumps(
            {"openings": [{"ordinal": 3, "reason": "r" * 900}, {"ordinal": 3, "reason": "z"}]}
        ),
        valid,
    ) == [(3, "r" * 300)]
    for raw in (
        "no json",
        '{"openings": "none"}',
        '{"rows": []}',
        '{"openings": [{"ordinal": 9}]}',
        '{"openings": [{"ordinal": true}]}',
        '{"openings": [{"reason": "x"}]}',
        '{"openings": [3.5]}',
        # A superscript digit is not a decimal ordinal: unknown, so retried, not a crash.
        '{"openings": [{"ordinal": "²"}]}',
    ):
        with pytest.raises(ValueError):
            parse_openings(raw, valid)


def test_a_proposal_is_dropped_or_skipped_by_the_rows_around_it():
    rows = [
        _row(0, "Chapter One", "chapter_marker"),
        _row(1, "Rain tapped at the windows."),
        _row(2, "She waited."),
        _row(3, "* * *"),
        _row(4, "The castle slept."),
        _row(5, "Monday morning — The Great Hall"),
        _row(6, "He ate."),
        _row(7, "Chapter Two", "chapter_marker"),
        _row(8, "A new beginning."),
        _row(9, "More text."),
    ]
    marked = {1: frozenset({"scene_break_after"})}
    items = [MarkedRow(row, 1, marked.get(row.ordinal, frozenset())) for row in rows]
    detection = detect_scene_breaks(rows)
    assert [row.ordinal for row in detection.headings] == [5]
    result = {
        "proposals": [
            {"segment_id": f"id-{ordinal}", "ordinal": ordinal, "reason": f"r{ordinal}"}
            for ordinal in (1, 2, 4, 5, 6, 8, 9, 7, 3, 99)
        ]
    }
    proposals, dropped = acceptable_proposals(items, detection, result)
    # Dropped: the rule's heading (5), the separator row (3), the row right after each rule
    # opening (6 after the heading, 4 after the separator), a chapter title (7), an unknown id.
    assert dropped == 6
    assert [(p.opening.ordinal, p.skipped) for p in proposals] == [
        (1, "after_chapter_title"),
        (2, "break_already_marked"),  # the break block is 1, which carries scene_break_after
        (8, "after_chapter_title"),
        (9, None),
    ]
    by_opening = {p.opening.ordinal: p for p in proposals}
    assert by_opening[2].break_block.row.ordinal == 1
    assert by_opening[9].break_block.row.ordinal == 8
    assert by_opening[9].acceptable and not by_opening[1].acceptable
    # With nothing before it, a proposal has no break block.
    first_only = [MarkedRow(rows[1], 1, frozenset())]
    alone, _ = acceptable_proposals(
        first_only, detect_scene_breaks([rows[1]]), {"proposals": [{"segment_id": "id-1"}]}
    )
    assert [(p.break_block, p.skipped) for p in alone] == [(None, "first_block")]
    assert acceptable_proposals(items, detection, None) == ([], 0)
    assert acceptable_proposals(items, detection, {"proposals": "nonsense"}) == ([], 0)


def test_the_proposal_job_is_registered_beside_the_workflow_handlers(book):
    registry = book["services"]["workflow_handlers"].handler_registry
    assert PROPOSE_JOB_KIND in registry


def test_the_manifest_without_marks_is_untouched_by_asking(book):
    """Asking, running and previewing leave the existing assembly current."""

    propose(book, CHOSEN)
    preview(book)
    assert _pauses(book, generation_run_id=book["run_id"]) == PLAYLIST_BEFORE
    assert _assemble(book, book["run_id"])[1] == MANIFEST_BEFORE


def test_an_older_request_s_proposals_are_refused_and_name_the_latest(book):
    before = _state(book)
    older = propose(book, CHOSEN)
    older_preview = preview(book)
    assert older_preview["proposal_set"]["job_id"] == older
    newer = propose(book, {3: "again"})
    assert newer != older
    refused = accept(book, older_preview, [3])
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "scene_break_proposals_changed"
    for words in (
        older,
        newer,
        "not the latest",
        "Preview the scene breaks again",
        "latest proposal_set.job_id",
    ):
        assert words in error["message"]
    assert _state(book) == before
    assert _marks(book) == {block_id: {} for block_id in book["segment_ids"]}
    # The latest request's proposals are accepted.
    latest = preview(book)
    assert latest["proposal_set"]["job_id"] == newer
    accepted = accept(book, latest, [3])
    assert accepted.status_code == 200, accepted.get_json()
    assert _marks(book)[book["segment_ids"][2]] == {"scene_break_after": True}


def test_a_marked_heading_row_and_the_row_after_it_are_not_proposals():
    rows = [
        _row(0, "Chapter One", "chapter_marker"),
        _row(1, "The scene ends."),
        _row(2, "Dawn."),  # carries the heading mark; the rule does not find it
        _row(3, "Draconia."),  # right after a marked heading
        _row(4, "She walked in."),
        _row(5, "Part Two", "heading"),  # a heading node
        _row(6, "A new beginning."),  # right after a heading node
        _row(7, "Later she left."),
    ]
    items = [
        MarkedRow(row, 1, frozenset({"scene_heading"}) if row.ordinal == 2 else frozenset())
        for row in rows
    ]
    detection = detect_scene_breaks(rows)
    assert detection.headings == ()
    result = {
        "proposals": [
            {"segment_id": f"id-{ordinal}", "ordinal": ordinal, "reason": "r"}
            for ordinal in (2, 3, 4, 5, 6, 7)
        ]
    }
    proposals, dropped = acceptable_proposals(items, detection, result)
    assert dropped == 4
    assert [(p.opening.ordinal, p.acceptable) for p in proposals] == [(4, True), (7, True)]


def test_the_request_marks_headings_and_does_not_let_the_model_name_them():
    rows = [
        _row(0, "Chapter One", "chapter_marker"),
        _row(1, "Dawn."),
        _row(2, "Draconia."),
        _row(3, "Part Two", "heading"),
        _row(4, "She walked in."),
    ]
    batch = proposal_batches(rows, 1, 1, scene_headings=frozenset({"id-1"}))[0]
    assert batch.valid == frozenset({2, 4})
    assert {row["ordinal"]: row["kind"] for row in batch.request["rows"] if "kind" in row} == {
        0: "chapter_title",
        1: "scene_heading",
        3: "scene_heading",
    }
    assert "scene_heading" in SYSTEM_PROMPT and "never name either" in SYSTEM_PROMPT


def test_the_job_tells_the_model_which_rows_are_marked_headings(book):
    heading = book["segment_ids"][3]
    marked = book["client"].patch(
        f"/api/v1/generation-segments/{heading}",
        json={"scene_heading": True},
        headers={
            **book["headers"],
            "If-Match": f'"{_block(book, heading).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert marked.status_code == 200, marked.get_json()
    calls: list[dict[str, Any]] = []
    with stubbed(_llm({3: "a heading already", 4: "later", 7: "x"}, calls)):
        queued = ask(book)
        assert queued.status_code == 202, queued.get_json()
        run_job(book)
    sent = json.loads(calls[0]["messages"][1]["content"])
    kinds = {row["ordinal"]: row["kind"] for row in sent["rows"] if "kind" in row}
    assert kinds[3] == "scene_heading"
    listed = preview(book)
    assert 3 not in [item["ordinal"] for item in listed["proposals"]]
    # The row right after the marked heading is dropped by the preview, not named.
    assert 4 not in [item["ordinal"] for item in listed["proposals"]]


APPLY_BODY_FIXTURE = Path(__file__).parent / "fixtures" / "scene-break-apply-body.json"


def test_the_apply_body_the_web_client_sends_is_accepted_by_the_server(book):
    """V4: the body the web unit test captures from ``sceneBreakApi.apply`` is posted as is.

    ``web/unit-tests/scene-breaks.test.mjs`` asserts the client's body equals this fixture,
    so a drift in either the client's field names or the server's request model fails one
    side of the pair.
    """

    before = _state(book)
    propose(book, CHOSEN)
    listed = preview(book)
    ids = book["segment_ids"]
    values = {
        "detection_hash": listed["detection_hash"],
        "proposal_job_id": listed["proposal_set"]["job_id"],
        "accepted_proposal": ids[3],
        # Opening 5 is a rule heading: its heading mark and the break before it are skipped.
        "skipped_opening": ids[5],
    }
    text = APPLY_BODY_FIXTURE.read_text(encoding="utf-8")
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", value)
    assert "{{" not in text
    body = json.loads(text)
    assert set(body) == {"detection_hash", "proposal_job_id", "accepted_proposals", "skip_openings"}

    response = book["client"].post(
        f"/api/v1/sessions/{book['session_id']}/scene-breaks/apply",
        json=body,
        headers={**book["headers"], "Idempotency-Key": f"fixture:{uuid.uuid4()}"},
    )
    assert response.status_code == 200, response.get_json()
    applied = response.get_json()
    SceneBreakApplyResult.model_validate(applied)
    by_status = {}
    for item in applied["marks"]:
        by_status.setdefault(item["status"], []).append((item["segment_id"], item["mark"]))
    assert sorted(by_status["skipped"]) == sorted(
        [(ids[4], "scene_break_after"), (ids[5], "scene_heading")]
    )
    assert (ids[2], "scene_break_after") in by_status["written"]
    assert applied["skipped_count"] == 2
    marks = _marks(book)
    assert marks[ids[2]] == {"scene_break_after": True}
    assert marks[ids[5]] == {}
    assert marks[ids[4]] == {}
    _assert_only_marks_changed(before, _state(book), [ids[1], ids[2], ids[7]])


def test_malformed_or_non_object_json_on_proposals_is_refused(book):
    with stubbed(_llm({})):
        for raw in (b'{"first_chapter": 1', b"[]", b'"hello"', b"null"):
            response = book["client"].post(
                f"/api/v1/sessions/{book['session_id']}/scene-breaks/proposals",
                data=raw,
                content_type="application/json",
                headers={**book["headers"], "Idempotency-Key": f"bad:{uuid.uuid4()}"},
            )
            assert response.status_code == 422, (raw, response.get_json())
    with book["services"]["database"].session() as session:
        assert session.scalars(select(m.Job).where(m.Job.kind == PROPOSE_JOB_KIND)).all() == []


def test_parse_openings_refuses_malformed_and_oversized_ordinal_strings():
    from pandrator.web.plans.scene_break_proposals import UnusableReply

    for bad in ("--1", "- 1", "1" * 5000):
        with pytest.raises(UnusableReply):
            parse_openings({"openings": [{"ordinal": bad, "reason": "x"}]}, frozenset({1}))


def test_propose_replays_idempotently_after_provider_removed_and_checks_plan_before_provider(
    book, case
):
    key = f"replay-provider:{uuid.uuid4()}"
    with stubbed(_llm({})):
        first = ask(book, key=key)
        assert first.status_code == 202, first.get_json()
        first_body = first.get_json()

    # Even if the LLM provider is later removed, an idempotent retry replays the 202 response.
    with patch(
        "pandrator.web.providers.provider_settings.build_llm_settings",
        side_effect=ValueError(NO_PROVIDER_MESSAGE),
    ):
        replayed = ask(book, key=key)
        assert replayed.status_code == 202, replayed.get_json()
        assert replayed.headers.get("Idempotency-Replayed") == "true"
        assert replayed.get_json() == first_body

        # A project without a speech plan and without a provider returns 404 (not 422).
        created = case["client"].post(
            "/api/v1/sessions",
            json={"name": "No plan and no provider", "workflow_kind": "audiobook"},
            headers=case["headers"],
        )
        empty = {**case, "session_id": created.get_json()["id"]}
        missing = ask(empty)
        assert missing.status_code == 404, missing.get_json()


def test_proposal_request_schema_rejects_inverted_chapter_range():
    from pydantic import ValidationError

    from pandrator.web.plans.scene_break_openapi import SceneBreakProposalsRequest

    with pytest.raises(ValidationError):
        SceneBreakProposalsRequest.model_validate({"first_chapter": 5, "last_chapter": 2})


def test_proposal_preview_flags_manual_pause_and_cleared_on_break_block(book):
    propose(book, {3: "First proposed.", 7: "Second proposed."})
    # Proposal 3's break block is row 2; proposal 7's break block is row 6.
    cleared_block = book["segment_ids"][2]
    manual_block = book["segment_ids"][6]
    for block_id, changes in (
        (cleared_block, {"scene_break_after": False}),
        (manual_block, {"silence_after_ms": 900}),
    ):
        resp = book["client"].patch(
            f"/api/v1/generation-segments/{block_id}",
            json=changes,
            headers={
                **book["headers"],
                "If-Match": f'"{_block(book, block_id).revision}"',
                "Idempotency-Key": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 200, resp.get_json()

    listed = preview(book)
    SceneBreakPreview.model_validate(listed)
    by_opening = {item["segment_id"]: item for item in listed["proposals"]}
    assert by_opening[book["segment_ids"][3]]["break_block"]["cleared"] is True
    assert by_opening[book["segment_ids"][3]]["break_block"]["manual_pause_overrides"] is False
    assert by_opening[book["segment_ids"][7]]["break_block"]["cleared"] is False
    assert by_opening[book["segment_ids"][7]]["break_block"]["manual_pause_overrides"] is True
