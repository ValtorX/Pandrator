"""Read project-owned segment choices independently of mutable library links."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy.orm import Session

from ..access.current_session_policy import require_current_session_access
from .project_speech_references import (
    StoredProjectSpeechReference,
    list_project_speech_references,
    normalize_speech_reference_binding,
    normalize_speech_reference_slot,
    speech_reference_selector,
)


class SegmentSpeechReferenceIndex:
    """Read-only memoization within one caller-owned DB unit and actor scope."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._revisions: dict[tuple[str, str], dict[str, StoredProjectSpeechReference]] = {}
        self._slots: dict[str, dict[str, StoredProjectSpeechReference | None]] = {}

    def for_revision(
        self, session_id: str, revision_id: str
    ) -> dict[str, StoredProjectSpeechReference]:
        key = (session_id, revision_id)
        if key not in self._revisions:

            def guard(current: Session) -> None:
                require_current_session_access(current, session_id)

            rows = list_project_speech_references(
                self.session,
                session_id,
                segment_revision_id=revision_id,
                authorization_guard=guard,
            )
            by_slot = {row.slot_key: row for row in rows}
            self._revisions[key] = by_slot
            self._slots.setdefault(session_id, {}).update(by_slot)
        return self._revisions[key]

    def for_segments(
        self, session_id: str, segment_ids: Collection[str]
    ) -> dict[str, StoredProjectSpeechReference]:
        """Fetch saved speech references only for canonical ``segment:<uuid>`` PKs."""
        if isinstance(segment_ids, (str, bytes)):
            raise TypeError("segment_ids must be a collection of segment IDs, not a string.")
        canonical_slots: list[str] = []
        seen: set[str] = set()
        for segment_id in segment_ids:
            if not isinstance(segment_id, str) or not segment_id:
                continue
            try:
                slot = normalize_speech_reference_slot(f"segment:{segment_id}")
            except ValueError:
                continue
            if slot not in seen:
                seen.add(slot)
                canonical_slots.append(slot)
        if not canonical_slots:
            return {}
        cache = self._slots.setdefault(session_id, {})
        missing = [slot for slot in canonical_slots if slot not in cache]
        if missing:

            def guard(current: Session) -> None:
                require_current_session_access(current, session_id)

            rows = list_project_speech_references(
                self.session,
                session_id,
                slot_keys=missing,
                authorization_guard=guard,
            )
            found = {row.slot_key: row for row in rows}
            for slot in missing:
                cache[slot] = found.get(slot)
        return {slot: stored for slot in canonical_slots if (stored := cache.get(slot)) is not None}


def has_selected_voice_override(snapshot: dict[str, Any]) -> bool:
    from .generation_rendering import is_strict_single_voice

    if is_strict_single_voice(snapshot.get("tts") or {}):
        return False
    alternate = (snapshot.get("selected_segment_override") or {}).get("tts") or {}
    return any(
        bool(str(alternate.get(key) or "").strip()) for key in ("voice_id", "voice", "speaker")
    )


def uses_segment_speech_references(settings: dict[str, Any]) -> bool:
    from .generation_rendering import is_strict_single_voice
    from .speech_inputs import speech_input_adapter

    return not is_strict_single_voice(settings) and speech_input_adapter(settings)[0] == "audio_cpp"


def retained_voice_projection(stored: StoredProjectSpeechReference) -> dict[str, Any]:
    """Expose the editable choice and label without pins or library authority."""
    return retained_voice_metadata_projection(stored.selector, stored.binding)


def retained_voice_metadata_projection(selector: object, binding: object) -> dict[str, Any]:
    """Project finite public metadata without loading a private material locator."""
    selected = normalize_speech_reference_binding(binding)
    return {
        "binding": speech_reference_selector(selector),
        "display_name": selected["display_name"],
        "adapter": selected["adapter"],
        "model": selected["model"],
    }
