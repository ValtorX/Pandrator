"""Inputs for previewing and marking a voiced book's scene breaks."""

from pydantic import Field

from .common import ToolInput


class PreviewSceneBreaksInput(ToolInput):
    session_id: str = Field(min_length=1, max_length=80)


class MarkSceneBreaksInput(PreviewSceneBreaksInput):
    detection_hash: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(
        min_length=8, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$"
    )


SCENE_BREAK_INPUT_MODELS = (PreviewSceneBreaksInput, MarkSceneBreaksInput)
