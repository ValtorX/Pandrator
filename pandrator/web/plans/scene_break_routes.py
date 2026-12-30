"""Preview and apply a voiced book's scene breaks, for browser and MCP clients."""

from flask import jsonify, request

from ..access.contracts import ProjectAction
from ..access.generation_resource_policy import require_generation_resource_access
from ..cast.scene_break_rows import active_revision_id
from ..http.http_session_access import require_session_action
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..settings.settings_policy import RevisionConflict
from .scene_break_marks import (
    NoSpeechPlan,
    SceneBreaksChanged,
    apply_scene_breaks,
    preview_scene_breaks,
)
from .scene_break_openapi import SceneBreakApplyRequest, SceneBreakProposalsRequest
from .scene_break_proposals import (
    LlmProviderRequired,
    SceneBreakProposalsChanged,
    SceneBreakProposalsRunning,
    queue_scene_break_proposals,
    require_llm_provider,
)


def _json_object_body() -> dict:
    raw = request.get_data(cache=True)
    if not raw or not raw.strip():
        return {}
    parsed = request.get_json(silent=True)
    if not isinstance(parsed, dict):
        raise ValueError("Request body must be a JSON object.")
    return parsed


def register_scene_break_routes(app, context):
    services, guards = context.services, context.guards

    def failure(error):
        if isinstance(error, NoSpeechPlan):
            return guards.error_response("not_found", str(error.args[0]), 404)
        if isinstance(error, KeyError):
            return guards.error_response("not_found", "Project not found.", 404)
        if isinstance(error, (SceneBreaksChanged, SceneBreakProposalsChanged)):
            return guards.error_response(error.code, str(error), 409)
        if isinstance(error, SceneBreakProposalsRunning):
            return guards.error_response(
                error.code, str(error), 409, details={"job_id": error.job_id}
            )
        if isinstance(error, LlmProviderRequired):
            return guards.error_response(error.code, str(error), 422)
        if isinstance(error, RevisionConflict):
            return guards.error_response("revision_conflict", str(error), 409)
        if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
            return guards.error_response(error.code, str(error), 409)
        return guards.error_response("validation_error", str(error), 422)

    @app.post("/api/v1/sessions/<session_id>/scene-breaks/preview")
    @guards.require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def scene_breaks_preview(session_id):
        try:
            with services.database.snapshot_session() as session:
                require_generation_resource_access(
                    session, "session", session_id, ProjectAction.READ
                )
                return jsonify(preview_scene_breaks(session, session_id))
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.post("/api/v1/sessions/<session_id>/scene-breaks/apply")
    @guards.require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT)
    def scene_breaks_apply(session_id):
        try:
            body = SceneBreakApplyRequest.model_validate(_json_object_body())
            key = request.headers.get("Idempotency-Key", "")
            try:
                services.idempotency.validate_key(key)
            except ValueError as error:
                return guards.error_response("idempotency_key_required", str(error), 400)
            with services.database.immediate_session() as session:
                require_generation_resource_access(
                    session, "session", session_id, ProjectAction.EDIT
                )
                reservation = services.idempotency.begin(
                    session,
                    principal=guards.principal(),
                    operation_id="applySceneBreaks",
                    idempotency_key=key,
                    payload={"session_id": session_id, **body.model_dump()},
                )
                if reservation.response is not None:
                    result, status = reservation.response
                    response = jsonify(result)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                result = apply_scene_breaks(
                    services.generation,
                    session,
                    session_id,
                    body.detection_hash,
                    proposal_job_id=body.proposal_job_id,
                    accepted_proposal_ids=body.accepted_proposals,
                    skip_openings=body.skip_openings,
                )
                services.idempotency.complete(
                    session,
                    reservation,
                    response=result,
                    status_code=200,
                    resource_kind="generation_segment_batch",
                    resource_id=session_id,
                )
            return jsonify(result)
        except (
            KeyError,
            ValueError,
            RevisionConflict,
            SceneBreaksChanged,
            SceneBreakProposalsChanged,
            IdempotencyConflict,
            IdempotencyInProgress,
        ) as error:
            return failure(error)

    @app.post("/api/v1/sessions/<session_id>/scene-breaks/proposals")
    @guards.require_scope("app.run")
    @require_session_action(context, ProjectAction.EDIT)
    def scene_breaks_propose(session_id):
        try:
            body = SceneBreakProposalsRequest.model_validate(_json_object_body())
            key = request.headers.get("Idempotency-Key", "")
            try:
                services.idempotency.validate_key(key)
            except ValueError as error:
                return guards.error_response("idempotency_key_required", str(error), 400)
            idempotency_payload = {"session_id": session_id, **body.model_dump()}
            with services.database.session() as session:
                require_generation_resource_access(
                    session, "session", session_id, ProjectAction.EDIT
                )
                replayed = services.idempotency.replay_if_present(
                    session,
                    principal=guards.principal(),
                    operation_id="proposeSceneBreaks",
                    idempotency_key=key,
                    payload=idempotency_payload,
                )
                if replayed is not None and replayed.response is not None:
                    result, status = replayed.response
                    response = jsonify(result)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                active_revision_id(session, session_id)
            # The provider's credentials are resolved before the write lock is taken.
            require_llm_provider(services.database, services.paths, session_id)
            with services.database.immediate_session() as session:
                require_generation_resource_access(
                    session, "session", session_id, ProjectAction.EDIT
                )
                reservation = services.idempotency.begin(
                    session,
                    principal=guards.principal(),
                    operation_id="proposeSceneBreaks",
                    idempotency_key=key,
                    payload=idempotency_payload,
                )
                if reservation.response is not None:
                    result, status = reservation.response
                    response = jsonify(result)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                result = queue_scene_break_proposals(
                    services.jobs,
                    session,
                    session_id,
                    body.first_chapter,
                    body.last_chapter,
                )
                services.idempotency.complete(
                    session,
                    reservation,
                    response=result,
                    status_code=202,
                    resource_kind="job",
                    resource_id=result["job_id"],
                )
            response = jsonify(result)
            response.status_code = 202
            return response
        except (
            KeyError,
            ValueError,
            LlmProviderRequired,
            SceneBreakProposalsRunning,
            IdempotencyConflict,
            IdempotencyInProgress,
        ) as error:
            return failure(error)
