"""Inputs for previewing, proposing and marking a voiced book's scene breaks."""

from typing import Annotated

from pydantic import Field, model_validator

from .common import ToolInput

_IDEMPOTENCY_KEY = Field(
    min_length=8, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"
)


class PreviewSceneBreaksInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)


class ProposeSceneBreaksInput(PreviewSceneBreaksInput):
    first_chapter: int | None = Field(default=None, ge=1, le=100000)
    last_chapter: int | None = Field(default=None, ge=1, le=100000)
    idempotency_key: str = _IDEMPOTENCY_KEY

    @model_validator(mode="after")
    def _range_in_order(self):
        if (
            self.first_chapter is not None
            and self.last_chapter is not None
            and self.first_chapter > self.last_chapter
        ):
            raise ValueError("first_chapter must not come after last_chapter.")
        return self


class MarkSceneBreaksInput(PreviewSceneBreaksInput):
    detection_hash: str = Field(min_length=1, max_length=128)
    idempotency_key: str = _IDEMPOTENCY_KEY
    proposal_job_id: str | None = Field(default=None, min_length=1, max_length=80)
    accepted_proposals: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=5000
    )
    skip_openings: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list,
        max_length=20000,
        description=(
            "segment_id of each opening of the preview (a heading, separator or skipped "
            "opening) whose marks are left unchanged, for example one whose mark was cleared "
            "on purpose; with none given every rule mark not set is written."
        ),
    )

    @model_validator(mode="after")
    def _job_names_the_accepted(self):
        if self.accepted_proposals and not self.proposal_job_id:
            raise ValueError(
                "Send proposal_job_id (proposal_set.job_id of the preview) with "
                "accepted_proposals."
            )
        return self


SCENE_BREAK_INPUT_MODELS = (
    PreviewSceneBreaksInput,
    ProposeSceneBreaksInput,
    MarkSceneBreaksInput,
)
