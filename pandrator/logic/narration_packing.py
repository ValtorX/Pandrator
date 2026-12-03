"""Pure settings helpers for audiobook sentence packing."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DEFAULT_SENTENCE_PACKING = "auto"
DEFAULT_SENTENCE_PACKING_THRESHOLD = 300
MAX_SENTENCE_PACKING_THRESHOLD = 8192
SENTENCE_PACKING_MODES = frozenset({"auto", "sentences", "clauses"})

_PACKING_ERROR = "audiobook_sentence_packing must be 'auto', 'sentences' or 'clauses'."
_THRESHOLD_ERROR = (
    "audiobook_sentence_packing_threshold must be an integer between 1 and 8192."
)
MAX_SHORT_PARAGRAPH_WORDS = 10
_SHORT_PARAGRAPH_ERROR = (
    "audiobook_short_paragraph_words must be an integer between 0 and "
    f"{MAX_SHORT_PARAGRAPH_WORDS}; enter a whole number from 0 to "
    f"{MAX_SHORT_PARAGRAPH_WORDS} (0 turns it off)."
)


def validate_sentence_packing_settings(settings: Mapping[str, Any]) -> None:
    """Validate optional sentence-packing values without importing app code."""

    if "audiobook_sentence_packing" in settings:
        mode = settings["audiobook_sentence_packing"]
        if not isinstance(mode, str) or mode not in SENTENCE_PACKING_MODES:
            raise ValueError(_PACKING_ERROR)

    if "audiobook_sentence_packing_threshold" not in settings:
        return

    threshold: object = settings["audiobook_sentence_packing_threshold"]
    if isinstance(threshold, str):
        try:
            threshold = int(threshold.strip())
        except ValueError as error:
            raise ValueError(_THRESHOLD_ERROR) from error
    elif type(threshold) is not int:
        raise ValueError(_THRESHOLD_ERROR)

    if not isinstance(threshold, int) or not 1 <= threshold <= MAX_SENTENCE_PACKING_THRESHOLD:
        raise ValueError(_THRESHOLD_ERROR)


def validate_short_paragraph_words(settings: Mapping[str, Any]) -> None:
    """Validate the optional short-paragraph word limit (0 is off)."""

    if "audiobook_short_paragraph_words" not in settings:
        return

    value: object = settings["audiobook_short_paragraph_words"]
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError as error:
            raise ValueError(_SHORT_PARAGRAPH_ERROR) from error
    elif type(value) is not int:
        raise ValueError(_SHORT_PARAGRAPH_ERROR)

    if not isinstance(value, int) or not 0 <= value <= MAX_SHORT_PARAGRAPH_WORDS:
        raise ValueError(_SHORT_PARAGRAPH_ERROR)


def short_paragraph_words(settings: Mapping[str, Any]) -> int:
    """The ``audiobook_short_paragraph_words`` limit; 0 (off) when unset or unusable.

    A numeric string counts as its number, as the validator accepts it.
    """

    value = settings.get("audiobook_short_paragraph_words")
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            return 0
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return min(max(value, 0), MAX_SHORT_PARAGRAPH_WORDS)


def preserve_sentence_boundaries(
    settings: Mapping[str, Any], target_chars: int
) -> bool:
    """Resolve sentence packing from mode and the effective character target."""

    validate_sentence_packing_settings(settings)
    mode = settings.get("audiobook_sentence_packing", DEFAULT_SENTENCE_PACKING)
    if mode == "sentences":
        return True
    if mode == "clauses":
        return False
    threshold = settings.get(
        "audiobook_sentence_packing_threshold",
        DEFAULT_SENTENCE_PACKING_THRESHOLD,
    )
    if isinstance(threshold, str):
        threshold = int(threshold.strip())
    return target_chars >= threshold


__all__ = [
    "DEFAULT_SENTENCE_PACKING",
    "DEFAULT_SENTENCE_PACKING_THRESHOLD",
    "MAX_SENTENCE_PACKING_THRESHOLD",
    "MAX_SHORT_PARAGRAPH_WORDS",
    "SENTENCE_PACKING_MODES",
    "preserve_sentence_boundaries",
    "short_paragraph_words",
    "validate_sentence_packing_settings",
    "validate_short_paragraph_words",
]
