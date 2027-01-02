"""Boundary regression tests for provider HTTP pooling, event requests, and lazy audio.cpp metadata."""

from __future__ import annotations

import gc
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import requests

from pandrator.logic import (
    audio_cpp_inventory_data,
    elevenlabs_catalogue_http,
    kobold_qwen_http,
    rvc_handler,
    silero_catalogue_http,
    xtts_catalogue_http,
)
from pandrator.web.api import create_app
from pandrator_manager.components import catalog as manager_catalog
from tests.web_test_support import append_job_log, latest_event_id

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_app(tmp_path: Path):
    app = create_app(data_root=tmp_path / "data", testing=True, background_maintenance=False)
    auth = app.extensions["pandrator"]["auth"]
    auth.initialize_owner("transport-test-password")
    _, token = auth.create_api_token(
        "transport-test",
        scopes=("app.read", "app.write", "app.run", "app.admin"),
    )
    return app, {"Authorization": f"Bearer {token}"}


def _json_response(payload: object, *, status_code: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


# ---------------------------------------------------------------------------
# R15: Provider HTTP session pooling
# ---------------------------------------------------------------------------


def test_provider_http_modules_reuse_pooled_sessions(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[int, str, str]] = []

    def fake_request(self: requests.Session, method: str, url: str, **kwargs):
        seen.append((id(self), method.upper(), url))
        if url.endswith("/health"):
            return _json_response({"ready": True, "status": "ok", "kobold_online": True})
        if url.endswith("/readyz"):
            return _json_response({"ok": True})
        if url.endswith("/v1/models"):
            if "elevenlabs" in url:
                return _json_response([{"model_id": "eleven_v3", "name": "Eleven v3"}])
            if "silero" in url:
                return _json_response({"data": [{"id": "v4_ru"}]})
            return _json_response({"models": ["m1"], "data": [{"id": "xtts-v2"}]})
        if url.endswith("/v2/voices"):
            return _json_response({"voices": [{"voice_id": "v1"}], "has_more": False})
        if url.endswith("/v1/audio/voices"):
            return _json_response({"data": [{"id": "aidar"}], "voices": ["v1"]})
        if url.endswith("/v1/files"):
            return _json_response({"data": []})
        return _json_response({})

    monkeypatch.setattr(requests.Session, "request", fake_request)

    def forbidden_bare(*_args, **_kwargs):
        raise AssertionError("Bare requests.<verb> must not be called; use pooled Session.")

    monkeypatch.setattr(requests, "get", forbidden_bare)
    monkeypatch.setattr(requests, "post", forbidden_bare)
    monkeypatch.setattr(requests, "delete", forbidden_bare)

    # 1. kobold_qwen_http
    seen.clear()
    assert kobold_qwen_http._kobold_qwen_is_ready(
        "http://127.0.0.1:8042", resolve_api_key=lambda: ""
    )
    assert kobold_qwen_http._kobold_qwen_is_ready(
        "http://127.0.0.1:8042", resolve_api_key=lambda: ""
    )
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 2. rvc_handler
    seen.clear()
    assert rvc_handler.is_rvc_available() is True
    assert rvc_handler.get_rvc_models() == ["m1"]
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 3. elevenlabs_catalogue_http
    seen.clear()
    models = elevenlabs_catalogue_http.get_elevenlabs_model_catalog(
        "https://api.elevenlabs.test",
        normalize_base_url=lambda u: u.rstrip("/"),
        auth_headers=lambda _k: {},
        catalog_status=lambda _e: 0,
        error_factory=lambda: lambda op, code=0, *, incomplete=False: RuntimeError(op),
    )
    voices = elevenlabs_catalogue_http.get_elevenlabs_voice_catalog(
        "https://api.elevenlabs.test",
        normalize_base_url=lambda u: u.rstrip("/"),
        auth_headers=lambda _k: {},
        catalog_status=lambda _e: 0,
        error_factory=lambda: lambda op, code=0, *, incomplete=False: RuntimeError(op),
    )
    assert models and voices
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 4. xtts_catalogue_http
    seen.clear()
    xtts_catalogue_http.get_xtts_models(
        "http://127.0.0.1:8020",
        _openai_models_urls=lambda base: [f"{base}/v1/models"],
        _openai_auth_headers=lambda: {},
        _should_try_next_openai_candidate=lambda code: code == 404,
        _extract_models_from_openai_payload=lambda payload: ["xtts-v2"],
        default_model=lambda: "xtts-v2",
        _merge_catalog_with_discovered=lambda base, disc: list(dict.fromkeys([*base, *disc])),
    )
    xtts_catalogue_http.get_xtts_speakers(
        "http://127.0.0.1:8020",
        _openai_voice_catalog_urls=lambda base: [f"{base}/v1/audio/voices"],
        _openai_auth_headers=lambda: {},
        _should_try_next_openai_candidate=lambda code: code == 404,
        _extract_voices_from_openai_payload=lambda _payload: ["v1"],
        _openai_files_urls=lambda base: [f"{base}/v1/files"],
        _extract_file_ids_from_openai_payload=lambda _payload, *, allowed_purposes: [],
        discoverable_file_purposes=lambda: ("tts_voice",),
        _dedupe_ordered=lambda items: list(dict.fromkeys(str(i) for i in items)),
    )
    assert len(seen) >= 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 5. silero_catalogue_http
    seen.clear()
    silero_catalogue_http.get_silero_model_catalog(
        "http://silero.local:8001",
        _normalize_base_url=lambda u, _d: u.rstrip("/"),
        default_base_url=lambda: "http://silero.local:8001",
    )
    silero_catalogue_http.get_silero_voice_catalog(
        "http://silero.local:8001",
        _normalize_base_url=lambda u, _d: u.rstrip("/"),
        default_base_url=lambda: "http://silero.local:8001",
        normalize_silero_language_code=lambda v: str(v or ""),
    )
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1


def test_service_routes_reuses_pooled_session_and_closes_on_service_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, headers = _make_app(tmp_path)
    services = app.extensions["pandrator"]["services"]
    seen_sessions: list[requests.Session] = []
    closed_session_ids: list[int] = []

    original_close = requests.Session.close

    def tracked_close(self: requests.Session) -> None:
        closed_session_ids.append(id(self))
        original_close(self)

    def fake_request(self: requests.Session, method: str, url: str, **kwargs):
        seen_sessions.append(self)
        if url.endswith("/health"):
            return _json_response({"version": "2.0", "status": "ok"})
        return _json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": "xtts-v2",
                        "object": "model",
                        "owned_by": "local",
                        "is_default": True,
                        "is_local": True,
                        "removable": False,
                        "source": "builtin",
                        "bundle_complete": True,
                    }
                ],
            }
        )

    monkeypatch.setattr(requests.Session, "request", fake_request)
    monkeypatch.setattr(requests.Session, "close", tracked_close)
    monkeypatch.setattr(
        services.tts_catalogue,
        "snapshot",
        lambda **_kwargs: (
            {
                "services": [
                    {
                        "id": "xtts",
                        "provider": "xtts",
                        "api_base": "http://127.0.0.1:8020",
                        "selected": True,
                        "enabled": True,
                    }
                ]
            },
            "rev-1",
        ),
    )

    try:
        client = app.test_client()
        first = client.get("/api/v1/services/tts/xtts/models", headers=headers)
        second = client.get("/api/v1/services/tts/xtts/models", headers=headers)
        assert first.status_code == 200
        assert second.status_code == 200
        assert len(seen_sessions) == 4
        assert len({id(session) for session in seen_sessions}) == 1
        pooled_id = id(seen_sessions[0])
    finally:
        services.close()

    assert pooled_id in closed_session_ids


def test_thread_local_session_pool_isolates_threads_cookies_and_closes_cross_thread(
    monkeypatch: pytest.MonkeyPatch,
):
    from pandrator.logic.http_session_pool import ThreadLocalSessionPool

    pool = ThreadLocalSessionPool()
    closed_ids: list[int] = []
    original_close = requests.Session.close

    def tracked_close(self: requests.Session) -> None:
        closed_ids.append(id(self))
        original_close(self)

    monkeypatch.setattr(requests.Session, "close", tracked_close)

    worker_sessions: list[tuple[int, int]] = []
    ready = threading.Barrier(3)
    allow_exit = threading.Event()
    reacquired: list[int] = []

    def worker() -> None:
        first = pool.session()
        second = pool.session()
        worker_sessions.append((id(first), id(second)))
        ready.wait(timeout=2.0)
        assert allow_exit.wait(timeout=2.0)
        reacquired.append(id(pool.session()))

    t1 = threading.Thread(target=worker, daemon=True)
    t2 = threading.Thread(target=worker, daemon=True)
    t1.start()
    t2.start()
    ready.wait(timeout=2.0)

    assert len(worker_sessions) == 2
    assert worker_sessions[0][0] == worker_sessions[0][1]
    assert worker_sessions[1][0] == worker_sessions[1][1]
    assert worker_sessions[0][0] != worker_sessions[1][0]

    # Verify cookie policy rejects Set-Cookie storage across callers.
    main_session = pool.session()
    from urllib3.response import HTTPResponse

    raw_response = HTTPResponse(
        body=b"{}",
        headers={"Set-Cookie": "session_id=secret-workspace-a; Path=/"},
        status=200,
        preload_content=False,
    )
    req = requests.Request("GET", "https://provider.example/v1/models").prepare()
    requests.cookies.extract_cookies_to_jar(main_session.cookies, req, raw_response)
    assert len(main_session.cookies) == 0

    # Cross-thread close() must close worker threads' sessions and force fresh sessions after.
    first_ids = {worker_sessions[0][0], worker_sessions[1][0], id(main_session)}
    pool.close()
    assert first_ids <= set(closed_ids)
    allow_exit.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert len(reacquired) == 2
    assert not (set(reacquired) & first_ids)
    pool.close()

    # Exiting worker thread closes its pooled session via weakref finalizer without pool.close().
    ephemeral_pool = ThreadLocalSessionPool()
    ephemeral_ids: list[int] = []

    def ephemeral_worker() -> None:
        ephemeral_ids.append(id(ephemeral_pool.session()))

    ephemeral = threading.Thread(target=ephemeral_worker, daemon=True)
    ephemeral.start()
    ephemeral.join(timeout=2.0)
    del ephemeral
    gc.collect()
    assert ephemeral_ids and ephemeral_ids[0] in closed_ids
    ephemeral_pool.close()


# ---------------------------------------------------------------------------
# R15: Each event request takes a fresh snapshot.
def test_event_requests_preserve_access_reset_and_log_suppression(tmp_path: Path):
    app, headers = _make_app(tmp_path)
    services = app.extensions["pandrator"]["services"]
    try:

        def read(cursor, auth=headers):
            response = app.test_client().get(f"/api/v1/events?after={cursor}", headers=auth)
            assert response.status_code == 200
            return response.get_data(as_text=True)

        job = services.jobs.enqueue("noop")
        cursor = latest_event_id(services.database)
        append_job_log(services.jobs, job.id, "secret-worker-log-line")
        answer = read(cursor)
        assert "event: stream.cursor" in answer
        assert "secret-worker-log-line" not in answer
        stale_cursor = latest_event_id(services.database)
        for progress in (0.2, 0.4):
            conn = sqlite3.connect(str(services.paths.database))
            try:
                conn.execute(
                    "INSERT INTO job_events (job_id,event_type,payload_json,created_at) VALUES (?,?,?,datetime('now'))",
                    (job.id, "job.progress", json.dumps({"progress": progress})),
                )
                conn.commit()
                if progress == 0.2:
                    assert "event: job.progress" in read(stale_cursor)
                else:
                    conn.execute("DELETE FROM job_events WHERE id <= ?", (stale_cursor + 1,))
                    conn.commit()
            finally:
                conn.close()
        reset = read(stale_cursor)
        assert "event: stream.reset" in reset and '"reason": "cursor_expired"' in reset
        token_record, token = services.auth.create_api_token("revocable-sse", scopes=("app.read",))
        auth = {"Authorization": f"Bearer {token}"}
        read(stale_cursor, auth)
        services.auth.revoke_token(token_record.id)
        denied = app.test_client().get("/api/v1/events", headers=auth)
        assert denied.status_code in (401, 403)
        assert "job.queued" not in denied.get_data(as_text=True)

        from pandrator.web.accounts.credential_resources import default_personal_resources
        from pandrator.web.accounts.installation_mode import INSTALLATION_POLICY_KEY
        from pandrator.web.db.models import AppSetting

        alice_created = app.test_client().post(
            "/api/v1/admin/users",
            headers={**headers, "Idempotency-Key": "create-sse-alice"},
            json={"login_name": "sse_alice", "display_name": "SSE Alice", "role": "user"},
        )
        assert alice_created.status_code == 201, alice_created.get_json()
        alice_payload = alice_created.get_json()
        alice_user_id = alice_payload["user_id"]
        alice_auth_rev = alice_payload["auth_revision"]
        owner_account = services.auth.initial_account()

        with services.database.immediate_session() as db_session:
            db_session.add(
                AppSetting(
                    key=INSTALLATION_POLICY_KEY,
                    value_json={"schema_version": 1, "mode": "collaboration"},
                    revision=1,
                )
            )
            alice_resources = default_personal_resources(db_session, alice_user_id)
            _alice_token_rec, alice_token = services.auth.create_api_token_in_session(
                db_session,
                "alice-sse",
                scopes=("app.read",),
                user_id=alice_user_id,
                auth_revision=alice_auth_rev,
                resource_grants=alice_resources,
            )
            owner_resources = default_personal_resources(db_session, owner_account.user_id)
            _owner_token_rec, owner_scoped_token = services.auth.create_api_token_in_session(
                db_session,
                "owner-sse",
                scopes=("app.read", "app.write"),
                user_id=owner_account.user_id,
                auth_revision=owner_account.auth_revision,
                resource_grants=owner_resources,
            )

        owner_headers = {"Authorization": f"Bearer {owner_scoped_token}"}
        alice_headers = {"Authorization": f"Bearer {alice_token}"}
        owner_session = app.test_client().post(
            "/api/v1/sessions",
            headers={**owner_headers, "Idempotency-Key": "create-owner-sse-session"},
            json={"name": "Owner Private SSE Session"},
        )
        assert owner_session.status_code == 201, owner_session.get_json()
        owner_session_id = owner_session.get_json()["id"]

        cursor = latest_event_id(services.database)
        services.jobs.enqueue("noop", session_id=owner_session_id)
        owner = read(cursor, owner_headers)
        alice = read(cursor, alice_headers)
        assert "event: job.queued" in owner and owner_session_id in owner
        assert "event: stream.cursor" in alice
        assert "job.queued" not in alice and owner_session_id not in alice
    finally:
        services.close()


# ---------------------------------------------------------------------------
# R16: Lazy audio.cpp metadata loading and caching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "module_name",
    [
        "pandrator.logic.audio_cpp_generation_models",
        "pandrator_manager.components.builtin",
        "pandrator_manager.cli",
    ],
)
def test_importing_modules_performs_zero_audio_cpp_json_reads(module_name: str):
    script = f"""
import builtins
import importlib
from pathlib import Path

forbidden = ("audio_cpp_inventory.json", "audio_cpp_model_metadata.json")
orig_open = builtins.open
orig_read_text = Path.read_text
orig_read_bytes = Path.read_bytes

def check_path(target):
    text = str(target)
    for name in forbidden:
        if name in text:
            raise AssertionError(f"Eager JSON read during import of {module_name}: {{text}}")

def guarded_open(file, *args, **kwargs):
    check_path(file)
    return orig_open(file, *args, **kwargs)

def guarded_read_text(self, *args, **kwargs):
    check_path(self)
    return orig_read_text(self, *args, **kwargs)

def guarded_read_bytes(self, *args, **kwargs):
    check_path(self)
    return orig_read_bytes(self, *args, **kwargs)

builtins.open = guarded_open
Path.read_text = guarded_read_text
Path.read_bytes = guarded_read_bytes

importlib.import_module({module_name!r})
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_manager_presentation_for_audio_cpp_reuses_cached_models(
    monkeypatch: pytest.MonkeyPatch,
):
    from pandrator.logic import audio_cpp_generation_models
    from pandrator_manager import audio_cpp_inventory as manager_inventory
    from pandrator_manager.components import audiocpp as manager_audiocpp

    # Clear caches so we verify single-read reuse for both inventory and metadata.
    manager_catalog._audio_cpp_models.cache_clear()
    manager_inventory.inventory.cache_clear()
    manager_audiocpp._ensure_model_packages_loaded.cache_clear()
    audio_cpp_inventory_data.inventory.cache_clear()
    audio_cpp_generation_models._registry.cache_clear()
    audio_cpp_generation_models.model_ids.cache_clear()

    reads: dict[str, int] = {}
    original_read_text = Path.read_text

    def counted_read_text(self: Path, *args, **kwargs):
        if self.name in {"audio_cpp_model_metadata.json", "audio_cpp_inventory.json"}:
            key = f"{self.parent.name}/{self.name}"
            reads[key] = reads.get(key, 0) + 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)

    # Logic generation models reuse audio_cpp_inventory_data.inventory() without re-reading JSON.
    audio_cpp_inventory_data.inventory()
    first_models = audio_cpp_generation_models.all_models()
    second_models = audio_cpp_generation_models.all_models()
    assert first_models == second_models
    assert audio_cpp_generation_models.get_model(audio_cpp_generation_models.DEFAULT_MODEL_ID)
    assert reads.get("logic/audio_cpp_inventory.json") == 1

    # Manager presentation_for("audio_cpp") reads inventory and metadata once and reuses cache.
    first = manager_catalog.presentation_for("audio_cpp")
    second = manager_catalog.presentation_for("audio_cpp")
    assert first.models == second.models
    assert first.models is second.models
    assert reads.get("pandrator_manager/audio_cpp_model_metadata.json") == 1
    assert reads.get("pandrator_manager/audio_cpp_inventory.json") == 1

    # Lazy BUILTIN_COMPONENTS and builtin_registry() compatibility
    from pandrator_manager.components.builtin import BUILTIN_COMPONENTS, builtin_registry

    assert any(component.id == "audio_cpp" for component in BUILTIN_COMPONENTS)
    registry = builtin_registry()
    assert registry.definition("audio_cpp").models == first.models
