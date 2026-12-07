"""HTTP contract for marking a voiced book's scene breaks."""

from pydantic import Field

from .schemas import StrictModel


class SceneBreakApplyRequest(StrictModel):
    detection_hash: str = Field(
        min_length=1,
        max_length=128,
        description="The detection_hash of the preview being applied.",
    )


SCENE_BREAK_SCHEMAS = {"SceneBreakApplyRequest": SceneBreakApplyRequest}

_JSON_OBJECT = {"type": "object", "additionalProperties": True}


def scene_break_paths() -> dict:
    preview = {
        "operationId": "previewSceneBreaks",
        "summary": "List the scene headings, break blocks and separator rows the rule finds",
        "security": [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": ["app.read"]}],
        "parameters": [],
        "responses": {
            "200": {
                "description": "The marks the rule finds and a detection hash; nothing is written",
                "content": {"application/json": {"schema": _JSON_OBJECT}},
            },
            "404": {"description": "Project not found, or it has no speech plan yet"},
        },
    }
    apply = {
        "operationId": "applySceneBreaks",
        "summary": "Mark the previewed scene breaks in place",
        "security": [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": ["app.write"]}],
        "parameters": [
            {
                "name": "Idempotency-Key",
                "in": "header",
                "required": True,
                "schema": {"type": "string", "minLength": 8, "maxLength": 200},
            }
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/SceneBreakApplyRequest"}
                }
            },
        },
        "responses": {
            "200": {
                "description": "The marks written and those already set",
                "content": {"application/json": {"schema": _JSON_OBJECT}},
            },
            "404": {"description": "Project not found, or it has no speech plan yet"},
            "409": {"description": "The speech plan or its scene breaks changed since the preview"},
            "422": {"description": "Invalid request"},
        },
    }
    return {
        "/api/v1/sessions/{sessionId}/scene-breaks/preview": {"post": preview},
        "/api/v1/sessions/{sessionId}/scene-breaks/apply": {"post": apply},
    }
