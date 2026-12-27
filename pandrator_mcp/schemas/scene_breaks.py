"""Inputs for previewing and marking a voiced book's scene breaks."""

from typing import Annotated

from pydantic import Field

from .common import ToolInput

_IDEMPOTENCY_KEY = Field(
    min_length=8, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"
)


class PreviewSceneBreaksInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)


class MarkSceneBreaksInput(PreviewSceneBreaksInput):
    detection_hash: str = Field(min_length=1, max_length=128)
    idempotency_key: str = _IDEMPOTENCY_KEY
    skip_openings: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list,
        max_length=20000,
        description=(
            "segment_id of each opening of the preview (a heading, separator or skipped "
            "opening) whose marks are left unchanged, for example one whose mark was cleared "
            "on purpose; with none given every rule mark not set is written."
        ),
    )


SCENE_BREAK_INPUT_MODELS = (
    PreviewSceneBreaksInput,
    MarkSceneBreaksInput,
)
