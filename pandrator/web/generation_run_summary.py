"""Promoted summary fields and audio-version presence helpers for ``GenerationRun``.

Large audiobook runs can store multi-megabyte ``settings_snapshot_json`` and
``audio_version_json`` blobs. The hot read paths (time estimates, scheduling,
comparison exports, segment reads, publication, and assembly invalidation) read
lightweight promoted columns maintained by SQLAlchemy mapper events on
``GenerationRun`` without decoding the full blobs.

``has_audio_version`` is also the presence contract handed off to Story 8.3:
it is backfilled from ``audio_version_json IS NOT NULL`` (excluding legacy JSON
text ``'null'``), set to ``True`` whenever ``audio_version_json`` is populated,
and never cleared when ``audio_version_json`` is ``None`` so normalized recast
runs can keep ``has_audio_version = True`` without a legacy manifest blob.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Text, cast, event, func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql.elements import ColumnElement

from pandrator.logic.tts_service_identity import normalize_service_id

from . import models as m
from .resource_keys import tts_resource_keys

_MAX_SUMMARY_REQUEST_SEGMENT_IDS = 64
_JSON_WHITESPACE = " \t\r\n"


def _stable_hash(value: Any) -> str:
    """Delegate to ``settings_policy.stable_hash`` without a static import cycle."""

    module = importlib.import_module("pandrator.web.settings_policy")
    return str(module.stable_hash(value))


def _uses_segment_speech_references_for_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Delegate to ``performance_runtime_settings`` + ``uses_segment_speech_references``."""

    perf_module = importlib.import_module("pandrator.web.generation_performance_snapshot")
    seg_module = importlib.import_module("pandrator.web.project_segment_speech")
    raw_audio = snapshot.get("audio")
    raw_tts = snapshot.get("tts")
    raw_override = snapshot.get("selected_segment_override")
    normalized: dict[str, Any] = {
        **dict(snapshot),
        "audio": dict(raw_audio) if isinstance(raw_audio, Mapping) else {},
        "tts": dict(raw_tts) if isinstance(raw_tts, Mapping) else {},
        "selected_segment_override": (
            dict(raw_override) if isinstance(raw_override, Mapping) else {}
        ),
    }
    runtime_settings = perf_module.performance_runtime_settings(normalized)
    return bool(seg_module.uses_segment_speech_references(runtime_settings))


def has_pending_snapshot_change(run: Any) -> bool:
    """Return True when ``settings_snapshot_json`` was mutated in-session before flush."""

    state = sa_inspect(run, raiseerr=False)
    if state is None:
        return False
    return (
        "settings_snapshot_json" not in state.unloaded
        and state.attrs["settings_snapshot_json"].history.has_changes()
    )


def settings_pace_key(settings: Any) -> tuple[str, str, int] | None:
    """The route attributes that change how long one block takes."""

    if not isinstance(settings, Mapping):
        return None
    raw_tts = settings.get("tts")
    tts = raw_tts if isinstance(raw_tts, Mapping) else settings
    service = normalize_service_id(tts.get("service") or tts.get("tts_service"))
    model = str(tts.get("model") or tts.get("xtts_model") or "").strip().lower()
    try:
        concurrency = int(tts.get("tts_concurrent_requests") or 1)
    except (TypeError, ValueError):
        concurrency = 1
    return service, model, concurrency


def extract_generation_run_summary(
    snapshot: Any,
    *,
    audio_version: Any = None,
    existing_has_audio_version: bool = False,
) -> dict[str, Any]:
    """Extract lightweight promoted columns from a run's snapshot and audio version."""

    mapping = snapshot if isinstance(snapshot, Mapping) else None
    pace = settings_pace_key(mapping) if mapping is not None else None
    estimate_service = pace[0] if pace is not None else None
    estimate_model = pace[1] if pace is not None else None
    estimate_concurrency = pace[2] if pace is not None else None

    raw_interrupted = (
        mapping.get("interrupted_generation_run_id") if mapping is not None else None
    )
    interrupted_id = (
        raw_interrupted
        if isinstance(raw_interrupted, str) and raw_interrupted
        else None
    )

    snapshot_hash = _stable_hash(dict(mapping) if mapping is not None else (snapshot or {}))
    has_audio_version = bool(existing_has_audio_version or audio_version is not None)

    if mapping is not None:
        raw_audio = mapping.get("audio")
        audio_section = dict(raw_audio) if isinstance(raw_audio, Mapping) else None
        raw_tts = mapping.get("tts")
        tts_section = dict(raw_tts) if isinstance(raw_tts, Mapping) else {}
        resource_keys = list(tts_resource_keys(tts_section))
        has_request_ids = "generation_request_segment_ids" in mapping
        raw_req = mapping.get("generation_request_segment_ids") if has_request_ids else None
        req_list = list(raw_req) if isinstance(raw_req, (list, tuple)) else []
        has_nonempty_request_ids = bool(
            isinstance(raw_req, (list, tuple))
            and req_list
            and all(isinstance(item, str) and bool(item) for item in req_list)
        )
        raw_guards = mapping.get("generation_selection_guards")
        has_selection_guards = bool(isinstance(raw_guards, Mapping) and raw_guards)
        truncated = bool(has_request_ids and len(req_list) > _MAX_SUMMARY_REQUEST_SEGMENT_IDS)
        request_ids: list[str] | None = (
            req_list if (has_request_ids and not truncated) else None
        )
        uses_refs = _uses_segment_speech_references_for_snapshot(mapping)
        summary_payload: dict[str, Any] = {
            "audio": audio_section,
            "tts_resource_keys": resource_keys,
            "has_request_segment_ids": has_request_ids,
            "has_nonempty_request_segment_ids": has_nonempty_request_ids,
            "has_selection_guards": has_selection_guards,
            "request_segment_ids": request_ids,
            "request_segment_ids_truncated": truncated,
            "uses_segment_speech_references": uses_refs,
        }
    else:
        summary_payload = {
            "audio": None,
            "tts_resource_keys": list(tts_resource_keys({})),
            "has_request_segment_ids": False,
            "has_nonempty_request_segment_ids": False,
            "has_selection_guards": False,
            "request_segment_ids": None,
            "request_segment_ids_truncated": False,
            "uses_segment_speech_references": False,
        }

    return {
        "estimate_service": estimate_service,
        "estimate_model": estimate_model,
        "estimate_concurrency": estimate_concurrency,
        "interrupted_generation_run_id": interrupted_id,
        "settings_snapshot_hash": snapshot_hash,
        "has_audio_version": has_audio_version,
        "run_summary_json": summary_payload,
    }


def run_has_audio_version(run: Any) -> bool:
    """Return whether ``run`` owns a recast audio version without lazy-loading blobs."""

    if bool(getattr(run, "has_audio_version", False)):
        return True
    state = sa_inspect(run, raiseerr=False)
    if state is None:
        return getattr(run, "audio_version_json", None) is not None
    if "audio_version_json" not in state.unloaded:
        return state.dict.get("audio_version_json") is not None
    return False


def run_has_audio_version_sql() -> ColumnElement[bool]:
    """SQLite/SQL boolean presence predicate that never transfers ``audio_version_json``."""

    raw_present = m.GenerationRun.audio_version_json.is_not(None) & (
        func.trim(cast(m.GenerationRun.audio_version_json, Text), _JSON_WHITESPACE) != "null"
    )
    return m.GenerationRun.has_audio_version.is_(True) | raw_present


def run_settings_snapshot_hash(run: m.GenerationRun) -> str:
    """Return the canonical ``stable_hash(settings_snapshot_json or {})`` without decoding."""

    if not has_pending_snapshot_change(run) and run.settings_snapshot_hash:
        return str(run.settings_snapshot_hash)
    snapshot = run.settings_snapshot_json
    return _stable_hash(dict(snapshot) if isinstance(snapshot, Mapping) else (snapshot or {}))


def run_audio_settings(run: m.GenerationRun) -> Mapping[str, Any] | None:
    """Return the run's ``audio`` settings section from ``run_summary_json`` when available."""

    if not has_pending_snapshot_change(run):
        summary = run.run_summary_json
        if isinstance(summary, Mapping) and "audio" in summary:
            audio = summary["audio"]
            return audio if isinstance(audio, Mapping) else None
    snapshot = run.settings_snapshot_json
    audio = snapshot.get("audio") if isinstance(snapshot, Mapping) else None
    return audio if isinstance(audio, Mapping) else None


def run_tts_resource_keys(run: m.GenerationRun) -> list[str]:
    """Return queue resource keys for ``run`` without decoding ``settings_snapshot_json``."""

    if not has_pending_snapshot_change(run):
        summary = run.run_summary_json
        if isinstance(summary, Mapping) and isinstance(summary.get("tts_resource_keys"), list):
            return [
                f"session:{run.session_id}",
                *(str(key) for key in summary["tts_resource_keys"]),
            ]
    snapshot = run.settings_snapshot_json
    tts = snapshot.get("tts") if isinstance(snapshot, Mapping) else None
    return [
        f"session:{run.session_id}",
        *tts_resource_keys(dict(tts) if isinstance(tts, Mapping) else {}),
    ]


def run_request_segment_ids(run: m.GenerationRun) -> tuple[bool, list[str]]:
    """Return ``(has_key, segment_ids)`` for ``generation_request_segment_ids``."""

    if not has_pending_snapshot_change(run):
        summary = run.run_summary_json
        if (
            isinstance(summary, Mapping)
            and "has_request_segment_ids" in summary
            and not summary.get("request_segment_ids_truncated")
        ):
            if summary["has_request_segment_ids"]:
                raw = summary.get("request_segment_ids")
                return True, list(raw) if isinstance(raw, (list, tuple)) else []
            return False, []
    snapshot = run.settings_snapshot_json
    if isinstance(snapshot, Mapping) and "generation_request_segment_ids" in snapshot:
        return True, list(snapshot["generation_request_segment_ids"] or [])
    return False, []


def run_uses_segment_speech_references(run: m.GenerationRun) -> bool:
    """Return whether ``run`` uses per-segment saved speech references without decoding."""

    if not has_pending_snapshot_change(run):
        summary = run.run_summary_json
        if isinstance(summary, Mapping) and "uses_segment_speech_references" in summary:
            return bool(summary["uses_segment_speech_references"])
    snapshot = run.settings_snapshot_json
    return (
        _uses_segment_speech_references_for_snapshot(snapshot)
        if isinstance(snapshot, Mapping)
        else False
    )


@event.listens_for(m.GenerationRun, "before_insert")
def _generation_run_populate_summary(_mapper, _connection, target: m.GenerationRun) -> None:
    """Populate promoted summary columns whenever a ``GenerationRun`` is inserted."""

    state = sa_inspect(target)
    snapshot = state.dict.get("settings_snapshot_json")
    if snapshot is None:
        snapshot = {}
    audio_version = state.dict.get("audio_version_json")
    existing_has_av = bool(state.dict.get("has_audio_version"))
    summary = extract_generation_run_summary(
        snapshot,
        audio_version=audio_version,
        existing_has_audio_version=existing_has_av,
    )
    target.estimate_service = summary["estimate_service"]
    target.estimate_model = summary["estimate_model"]
    target.estimate_concurrency = summary["estimate_concurrency"]
    target.interrupted_generation_run_id = summary["interrupted_generation_run_id"]
    target.settings_snapshot_hash = summary["settings_snapshot_hash"]
    target.has_audio_version = summary["has_audio_version"]
    target.run_summary_json = summary["run_summary_json"]


@event.listens_for(m.GenerationRun, "before_update")
def _generation_run_sync_summary(_mapper, _connection, target: m.GenerationRun) -> None:
    """Keep promoted columns synchronized without lazy-loading deferred JSON blobs."""

    state = sa_inspect(target)
    unloaded = state.unloaded
    if (
        "settings_snapshot_json" not in unloaded
        and state.attrs["settings_snapshot_json"].history.has_changes()
    ):
        snapshot = state.dict.get("settings_snapshot_json")
        existing_has_av = (
            bool(state.dict.get("has_audio_version"))
            if "has_audio_version" not in unloaded
            else False
        )
        audio_version = (
            state.dict.get("audio_version_json")
            if "audio_version_json" not in unloaded
            else None
        )
        summary = extract_generation_run_summary(
            snapshot,
            audio_version=audio_version,
            existing_has_audio_version=existing_has_av,
        )
        target.estimate_service = summary["estimate_service"]
        target.estimate_model = summary["estimate_model"]
        target.estimate_concurrency = summary["estimate_concurrency"]
        target.interrupted_generation_run_id = summary["interrupted_generation_run_id"]
        target.settings_snapshot_hash = summary["settings_snapshot_hash"]
        target.run_summary_json = summary["run_summary_json"]
        if summary["has_audio_version"]:
            target.has_audio_version = True
    if (
        "audio_version_json" not in unloaded
        and state.attrs["audio_version_json"].history.has_changes()
        and state.dict.get("audio_version_json") is not None
    ):
        target.has_audio_version = True
