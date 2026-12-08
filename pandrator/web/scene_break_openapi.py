"""HTTP contract for marking a voiced book's scene breaks."""

from typing import Literal

from pydantic import Field

from pandrator.logic.scene_breaks import SkipReason

from .schemas import StrictModel

OpeningKind = Literal["heading", "separator"]
SceneMarkKey = Literal["scene_break_after", "scene_heading"]


class SceneBreakApplyRequest(StrictModel):
    detection_hash: str = Field(
        min_length=1,
        max_length=128,
        description="The detection_hash of the preview being applied.",
    )


class SceneBreakCounts(StrictModel):
    headings: int = Field(description="Heading-style rows found; each gets a scene heading mark.")
    breaks: int = Field(description="Blocks that end a scene; each gets a scene break mark.")
    separators: int = Field(
        description="Separator rows found. They carry no mark themselves, so they are not marks."
    )
    skipped: int = Field(
        description="Openings whose break is not marked (see the reason of each); not marks."
    )
    marks: int = Field(description="Marks the rule sets: headings plus breaks.")
    already_marked: int = Field(description="Marks the blocks already carry.")
    to_mark: int = Field(description="Marks an apply would write: marks minus already_marked.")


class SceneBreakRow(StrictModel):
    """A row the rule found, as the preview lists it."""

    segment_id: str
    ordinal: int = Field(description="The block's zero-based position in the plan.")
    text: str = Field(description="An excerpt of the block's text, at most 160 characters.")


class SceneBreakHeading(SceneBreakRow):
    """A heading-style row, which gets the scene heading mark."""

    already_marked: bool


class SceneBreakBlock(SceneBreakRow):
    """A block that ends a scene, with the row that opens the next one."""

    already_marked: bool
    opening_segment_id: str
    opening_ordinal: int = Field(description="The opening row's zero-based position in the plan.")
    opening_kind: OpeningKind


class SceneBreakSkipped(SceneBreakRow):
    """An opening whose break is not marked, with the reason."""

    opening_kind: OpeningKind
    reason: SkipReason


class SceneBreakPreview(StrictModel):
    session_id: str
    plan_revision_id: str
    detection_hash: str = Field(description="Send this with the apply request.")
    counts: SceneBreakCounts
    headings: list[SceneBreakHeading]
    breaks: list[SceneBreakBlock]
    separators: list[SceneBreakRow]
    skipped: list[SceneBreakSkipped]


class SceneBreakMarkResult(StrictModel):
    segment_id: str
    ordinal: int = Field(description="The block's zero-based position in the plan.")
    mark: SceneMarkKey
    status: Literal["written", "already_set"]


class SceneBreakApplyResult(StrictModel):
    session_id: str
    plan_revision_id: str
    detection_hash: str
    written_count: int
    already_set_count: int
    marks: list[SceneBreakMarkResult]


SCENE_BREAK_SCHEMAS = {
    "SceneBreakApplyRequest": SceneBreakApplyRequest,
    "SceneBreakCounts": SceneBreakCounts,
    "SceneBreakRow": SceneBreakRow,
    "SceneBreakHeading": SceneBreakHeading,
    "SceneBreakBlock": SceneBreakBlock,
    "SceneBreakSkipped": SceneBreakSkipped,
    "SceneBreakPreview": SceneBreakPreview,
    "SceneBreakMarkResult": SceneBreakMarkResult,
    "SceneBreakApplyResult": SceneBreakApplyResult,
}


def scene_break_paths() -> dict:
    preview = {
        "operationId": "previewSceneBreaks",
        "summary": "List the scene headings, break blocks and separator rows the rule finds",
        "security": [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": ["app.read"]}],
        "parameters": [],
        "responses": {
            "200": {
                "description": "The marks the rule finds and a detection hash; nothing is written",
                "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/SceneBreakPreview"}}
                },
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
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/SceneBreakApplyResult"}
                    }
                },
            },
            "404": {"description": "Project not found, or it has no speech plan yet"},
            "400": {"description": "The Idempotency-Key header is missing or malformed"},
            "409": {
                "description": (
                    "The speech plan or its scene breaks changed since the preview "
                    "(code scene_breaks_changed), a block's revision conflicts, or the "
                    "Idempotency-Key was already used for another request"
                )
            },
            "422": {"description": "Invalid request"},
        },
    }
    return {
        "/api/v1/sessions/{sessionId}/scene-breaks/preview": {"post": preview},
        "/api/v1/sessions/{sessionId}/scene-breaks/apply": {"post": apply},
    }
