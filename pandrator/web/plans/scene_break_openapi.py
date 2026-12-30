"""HTTP contract for marking a voiced book's scene breaks."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from pandrator.logic.scene_breaks import SkipReason

from ..http.schemas import StrictModel
from .scene_break_proposals import ProposalSetStatus, ProposalSkip

OpeningKind = Literal["heading", "separator"]
SceneMarkKey = Literal["scene_break_after", "scene_heading"]
MarkSource = Literal["rule", "proposal"]


class SceneBreakApplyRequest(StrictModel):
    detection_hash: str = Field(
        min_length=1,
        max_length=128,
        description="The detection_hash of the preview being applied.",
    )
    proposal_job_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description=(
            "The proposal_set.job_id of the preview whose proposals are accepted; needed "
            "with accepted_proposals."
        ),
    )
    accepted_proposals: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list,
        max_length=5000,
        description=(
            "The segment_id of each proposed opening to accept. Only the accepted ones are "
            "marked (scene_break_after on the block before the opening); the rest change "
            "nothing. An id that is not a current, acceptable proposal of that finished "
            "request refuses the whole apply (409 scene_break_proposals_changed)."
        ),
    )

    skip_openings: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list,
        max_length=20000,
        description=(
            "The segment_id of each opening (a heading, separator or skipped opening of the "
            "preview) whose rule marks are left unchanged: its heading mark and the scene "
            "break before it are not written, and the result lists them as skipped. Use it "
            "for an opening whose mark was cleared on purpose. Empty (the default) writes "
            "every rule mark not set, a cleared one included. An id that is not an opening "
            "of the current preview is refused (422) with the ids to correct."
        ),
    )

    @model_validator(mode="after")
    def _job_names_the_accepted(self):
        if self.accepted_proposals and not self.proposal_job_id:
            raise ValueError(
                "Send proposal_job_id (the proposal_set.job_id of the preview) with "
                "accepted_proposals."
            )
        return self


class SceneBreakProposalsRequest(StrictModel):
    first_chapter: int | None = Field(
        default=None,
        ge=1,
        le=100000,
        description="The first chapter to read (1-based); the whole book when left out.",
    )
    last_chapter: int | None = Field(
        default=None,
        ge=1,
        le=100000,
        description="The last chapter to read (1-based, not before first_chapter).",
    )

    @model_validator(mode="after")
    def _range_in_order(self):
        if (
            self.first_chapter is not None
            and self.last_chapter is not None
            and self.first_chapter > self.last_chapter
        ):
            raise ValueError("first_chapter must not come after last_chapter.")
        return self


class SceneBreakProposalsQueued(StrictModel):
    job_id: str = Field(description="The job making the proposals; follow it, then preview.")
    status: str = Field(description="The job's status when queued.")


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
    proposals: int = Field(
        description="Proposed openings listed from the latest proposal request; not marks."
    )
    proposals_acceptable: int = Field(
        description="Listed proposals that can be accepted; the others carry a skipped reason."
    )
    cleared: int = Field(
        description=(
            "Marks the rule would set that are stored false: cleared, or sent false, on purpose. "
            "An apply writes them again unless their opening is in skip_openings."
        )
    )
    manual_pause_overrides: int = Field(
        description=(
            "Distinct heading or break blocks that carry a manual pause, which wins over a "
            "scene mark: the mark has no effect until the manual pause is cleared."
        )
    )
    unmatched_headings: int = Field(
        description="Rows carrying a heading mark the rule does not mark (unmatched_headings)."
    )


class SceneBreakRow(StrictModel):
    """A row the rule found, as the preview lists it."""

    segment_id: str
    ordinal: int = Field(description="The block's zero-based position in the plan.")
    text: str = Field(description="An excerpt of the block's text, at most 160 characters.")


class SceneBreakHeading(SceneBreakRow):
    """A heading-style row, which gets the scene heading mark."""

    already_marked: bool
    cleared: bool = Field(
        description=(
            "The mark is stored false (cleared, or sent false, on purpose); an apply sets it "
            "again unless its opening is in skip_openings."
        )
    )
    manual_pause_overrides: bool = Field(
        description="The block has a manual pause, so the mark has no effect until it is cleared."
    )


class SceneBreakBlock(SceneBreakRow):
    """A block that ends a scene, with the row that opens the next one."""

    already_marked: bool
    cleared: bool = Field(
        description=(
            "The mark is stored false (cleared, or sent false, on purpose); an apply sets it "
            "again unless its opening is in skip_openings."
        )
    )
    manual_pause_overrides: bool = Field(
        description="The block has a manual pause, so the mark has no effect until it is cleared."
    )
    opening_segment_id: str
    opening_ordinal: int = Field(description="The opening row's zero-based position in the plan.")
    opening_kind: OpeningKind


class SceneBreakSkipped(SceneBreakRow):
    """An opening whose break is not marked, with the reason."""

    opening_kind: OpeningKind
    reason: SkipReason


class SceneBreakProposalBlock(SceneBreakRow):
    """The block before a proposed opening, which would get the scene break."""

    already_marked: bool
    cleared: bool = Field(
        description=(
            "The block's scene break mark is stored false (cleared, or sent false, on purpose); "
            "accepting the proposal sets it again."
        )
    )
    manual_pause_overrides: bool = Field(
        description="The block has a manual pause, so the mark has no effect until it is cleared."
    )


class SceneBreakProposal(SceneBreakRow):
    """A row the model proposes as a scene opening; segment_id and text are the opening's."""

    reason: str = Field(description="The model's reason, in its own words.")
    break_block: SceneBreakProposalBlock | None = Field(
        description="The nearest earlier row that is not a separator row; null when there is none."
    )
    skipped: ProposalSkip | None = Field(
        description="Why the proposal cannot be accepted; null when it can."
    )
    acceptable: bool = Field(description="Whether the proposal can be accepted.")


class SceneBreakProposalSet(StrictModel):
    """The session's latest proposal request."""

    job_id: str | None
    status: ProposalSetStatus = Field(
        description=(
            "none (never asked), running (queued or running), succeeded, failed, canceled, or "
            "stale (made on an earlier speech plan revision, so no proposals are listed)."
        )
    )
    message: str = Field(description="What the status means and what to do next.")
    model: str | None
    plan_revision_id: str | None
    first_chapter: int | None
    last_chapter: int | None
    chapter_count: int | None


class SceneBreakPreview(StrictModel):
    session_id: str
    plan_revision_id: str
    detection_hash: str = Field(description="Send this with the apply request.")
    counts: SceneBreakCounts
    headings: list[SceneBreakHeading]
    breaks: list[SceneBreakBlock]
    separators: list[SceneBreakRow]
    skipped: list[SceneBreakSkipped]
    unmatched_headings: list[SceneBreakRow] = Field(
        description=(
            "Rows that carry a heading mark the rule does not mark: in place the rule finds "
            "the headings with a spaced dash, so a heading marked at preparation without "
            "one, or by hand, is listed here, and so is the later row of a run of headings "
            "an earlier version marked as a heading of its own. They are listed for "
            "information; nothing is changed, and each still takes the heading pause until "
            "its mark is cleared on the segment."
        )
    )
    proposals: list[SceneBreakProposal] = Field(
        description="The latest proposal request's proposals; empty unless it succeeded on this revision."
    )
    proposal_set: SceneBreakProposalSet


class SceneBreakMarkResult(StrictModel):
    segment_id: str
    ordinal: int = Field(description="The block's zero-based position in the plan.")
    mark: SceneMarkKey
    status: Literal["written", "already_set", "skipped"]
    source: MarkSource = Field(description="rule (found by the rule) or proposal (accepted).")


class SceneBreakApplyResult(StrictModel):
    session_id: str
    plan_revision_id: str
    detection_hash: str
    written_count: int
    already_set_count: int
    skipped_count: int = Field(
        description="Rule marks left unchanged because their opening was in skip_openings."
    )
    marks: list[SceneBreakMarkResult]


SCENE_BREAK_SCHEMAS = {
    "SceneBreakApplyRequest": SceneBreakApplyRequest,
    "SceneBreakProposalsRequest": SceneBreakProposalsRequest,
    "SceneBreakProposalsQueued": SceneBreakProposalsQueued,
    "SceneBreakProposalBlock": SceneBreakProposalBlock,
    "SceneBreakProposal": SceneBreakProposal,
    "SceneBreakProposalSet": SceneBreakProposalSet,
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
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/SceneBreakPreview"}
                    }
                },
            },
            "404": {"description": "Project not found, or it has no speech plan yet"},
        },
    }
    apply = {
        "operationId": "applySceneBreaks",
        "summary": "Mark the previewed scene breaks in place",
        "description": (
            "Writes the previewed rule marks not yet set, and the accepted proposals of the "
            "latest proposal request. In place the rule finds only headings with a spaced "
            "dash (undashed headings are marked when a book is prepared), and it never sets "
            "a pause: a manual pause on a block wins over its scene mark."
        ),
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
                    "(code scene_breaks_changed), an accepted proposal is not a current, "
                    "acceptable proposal of the latest finished request, or the named request "
                    "was replaced by a newer one (code scene_break_proposals_changed: preview "
                    "again and apply the latest proposal_set.job_id), a block's revision "
                    "conflicts, or the "
                    "Idempotency-Key was already used for another request"
                )
            },
            "422": {
                "description": (
                    "Invalid request, or skip_openings names an id that is not an opening of "
                    "the current preview"
                )
            },
        },
    }
    propose = {
        "operationId": "proposeSceneBreaks",
        "summary": "Ask the configured LLM to propose scene openings the rule does not find",
        "description": (
            "Queues a background job that reads the active speech plan's rows (optionally a "
            "chapter range) and asks the app's configured LLM provider and default model which "
            "rows open a new scene. It writes no mark and no pause; follow the job, then preview "
            "to list the proposals and apply the ones accepted. The rows' text (up to 1,200 "
            "characters a row) is sent to the configured third-party provider, which is used and "
            "may cost. Chapter k starts at the k-th chapter title row; rows before the first "
            "belong to chapter 1, and a book without chapter titles is one chapter. A new "
            "request replaces the listed proposals: only the latest request is listed."
        ),
        "security": [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": ["app.run"]}],
        "parameters": [
            {
                "name": "Idempotency-Key",
                "in": "header",
                "required": True,
                "schema": {"type": "string", "minLength": 8, "maxLength": 200},
            }
        ],
        "requestBody": {
            "required": False,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/SceneBreakProposalsRequest"}
                }
            },
        },
        "responses": {
            "202": {
                "description": "The proposal job is queued",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/SceneBreakProposalsQueued"}
                    }
                },
            },
            "400": {"description": "The Idempotency-Key header is missing or malformed"},
            "404": {"description": "Project not found, or it has no speech plan yet"},
            "409": {
                "description": (
                    "A proposal request for the project is already queued or running (code "
                    "scene_break_proposals_running), or the Idempotency-Key was already used "
                    "for another request"
                )
            },
            "422": {
                "description": (
                    "The chapter range is outside the book, or no enabled LLM provider with a "
                    "default model is configured (code llm_provider_required)"
                )
            },
        },
    }
    return {
        "/api/v1/sessions/{sessionId}/scene-breaks/preview": {"post": preview},
        "/api/v1/sessions/{sessionId}/scene-breaks/apply": {"post": apply},
        "/api/v1/sessions/{sessionId}/scene-breaks/proposals": {"post": propose},
    }
