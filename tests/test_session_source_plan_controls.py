"""Source reset safety and explicit preparation/review/selection regression tests."""

import io
import tempfile
import threading
import unittest
import uuid
import wave
from unittest.mock import patch

from sqlalchemy import func, select

from pandrator.web import models as m
from pandrator.web import plan_blocks
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore

SRT = "1\n00:00:01,000 --> 00:00:03,000\nHello, world.\n\n2\n00:00:04,000 --> 00:00:06,000\nA second complete thought.\n"


class SessionSourcePlanControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temp.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.addCleanup(self.app.extensions["pandrator"]["database"].dispose)
        self.client = self.app.test_client()
        # Start token lifetime after potentially slow app setup.
        token = bootstrap.issue()
        csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()["csrf_token"]
        self.headers = {"X-CSRF-Token": csrf}
        self.services = self.app.extensions["pandrator"]["services"]
        self.sid = self.client.post(
            "/api/v1/sessions",
            json={"name": "Source and plan controls", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        self.uploaded = self.upload(SRT.encode(), "original.srt", self.sid)
        self.base = f"/api/v1/sessions/{self.sid}"
        with self.services.database.session() as session:
            outcome = session.get(m.OutcomePlan, self.sid)
            if outcome is None:
                outcome = m.OutcomePlan(session_id=self.sid, value_json={})
                session.add(outcome)
            outcome.value_json = {
                **dict(outcome.value_json or {}),
                "inputs": {"generation": "source"},
            }

    def upload(self, data, filename, sid=None):
        fields = {"file": (io.BytesIO(data), filename)}
        if sid:
            fields["session_id"] = sid
        response = self.client.post(
            "/api/v1/uploads", data=fields, headers=self.headers
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    @staticmethod
    def wav_data(value):
        output = io.BytesIO()
        with wave.open(output, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(int(value).to_bytes(2, "little", signed=True) * 1600)
        return output.getvalue()

    def post(self, suffix, data, key=None):
        return self.client.post(
            self.base + suffix,
            json=data,
            headers={**self.headers, "Idempotency-Key": key or uuid.uuid4().hex},
        )

    def change(self, source_id, role="primary", preview=None, key=None):
        values = {"role": role, "new_source_asset_id": source_id}
        if preview is None:
            response = self.post("/sources/change-preview", values)
            self.assertEqual(response.status_code, 200, response.get_json())
            preview = response.get_json()
        return self.post(
            "/sources/change",
            {
                **values,
                "expected_revision": preview["session_revision"],
                "impact_token": preview["impact_token"],
            },
            key,
        )

    def prepare(self):
        status = self.client.get(self.base + "/generation-plan/status")
        self.assertEqual(status.status_code, 200, status.get_json())
        state = status.get_json()
        self.assertIsNotNone(state["current_input"], state)
        response = self.post(
            "/generation-plan/prepare",
            {
                "expected_revision": state["session_revision"],
                "expected_plan_revision_id": state["selected_revision_id"],
                "source_artifact_id": state["current_input"]["artifact_id"],
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def test_open_text_dispatch_does_not_block_new_audio_from_frozen_plan(self):
        plan = self.prepare()
        with self.services.database.session() as session:
            revision = session.scalar(select(m.DocumentRevision).join(m.Document).where(m.Document.session_id == self.sid))
            dispatch = m.DispatchRun(
                session_id=self.sid, kind="correction", output_role="correction",
                source_artifact_id=self.uploaded["artifact_id"],
                source_revision_id=revision.id, source_content_hash="fixture",
                input_hash="fixture", status="running",
            )
            session.add(dispatch)
            session.flush()
            dispatch_id = dispatch.id
        state = self.client.get(self.base + "/generation-plan/status").get_json()
        self.assertTrue(state["can_generate"], state)
        self.assertIsNone(state["generation_blocked_reason"])
        self.assertIn("editing dispatch", state["blocked_reason"])
        run = self.services.generation.start(self.sid, speech_plan_revision_id=plan["selected_revision_id"])
        self.assertEqual(run["plan_revision_id"], plan["selected_revision_id"])
        with self.services.database.session() as session:
            self.assertEqual(session.get(m.DispatchRun, dispatch_id).status, "running")
        # Once real audio work is queued, readiness must still block another run.
        state = self.client.get(self.base + "/generation-plan/status").get_json()
        self.assertFalse(state["can_generate"])
        self.assertTrue(state["generation_blocked_reason"])

    def test_reset_removes_derived_state_and_files_but_retains_source_library(self):
        plan = self.prepare()
        p = self.services.paths.uploads / "derived.bin"
        p.write_bytes(b"derived-output")
        artifact = self.services.artifacts.register(
            p, kind="audio", role="assembled_audio", session_id=self.sid
        )
        replacement = self.upload(
            SRT.replace("Hello", "Goodbye").encode(), "replacement.srt"
        )
        response = self.change(replacement["source_asset_id"])
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse(p.exists())
        with self.services.database.session() as session:
            self.assertIsNone(
                session.get(m.GenerationPlanRevision, plan["selected_revision_id"])
            )
            old = session.get(m.Artifact, self.uploaded["artifact_id"])
            self.assertIsNone(old.session_id)
            self.assertNotEqual(old.state, "deleted")
            self.assertEqual(session.get(m.Artifact, artifact.id).state, "deleted")
            self.assertEqual(
                session.scalar(
                    select(func.count())
                    .select_from(m.Document)
                    .where(m.Document.session_id == self.sid)
                ),
                1,
            )
        state = self.client.get(self.base + "/sources/status").get_json()
        self.assertEqual(
            state["primary"]["source_asset_id"], replacement["source_asset_id"]
        )
        self.assertFalse(state["subtitle"]["adoption_required"])

    def test_invalid_replacement_leaves_original_plan_and_source_untouched(self):
        plan = self.prepare()
        replacement = self.upload(b"invalid subtitle source", "broken.srt")
        response = self.change(replacement["source_asset_id"])
        self.assertEqual(response.status_code, 422, response.get_json())
        state = self.client.get(self.base + "/generation-plan/status").get_json()
        self.assertEqual(state["selected_revision_id"], plan["selected_revision_id"])
        self.assertEqual(
            self.client.get(self.base + "/sources/status").get_json()["primary"][
                "artifact_id"
            ],
            self.uploaded["artifact_id"],
        )

    def test_stale_reset_preview_and_active_work_are_refused(self):
        preview = self.post("/sources/change-preview", {"role": "primary"}).get_json()
        self.prepare()
        self.assertEqual(self.change(None, preview=preview).status_code, 409)
        with self.services.database.session() as session:
            self.services.jobs.enqueue_in_session(session, "noop", {}, session_id=self.sid)
        self.assertEqual(self.change(None).status_code, 409)
        self.assertIsNotNone(
            self.client.get(self.base + "/sources/status").get_json()["primary"]
        )

    def test_reset_does_not_remove_artifact_used_by_another_session(self):
        other = self.client.post(
            "/api/v1/sessions",
            json={"name": "Other session", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        parent_path = self.services.paths.uploads / "shared-parent.txt"
        child_path = self.services.paths.uploads / "shared-child.txt"
        parent_path.write_text("shared text")
        child_path.write_text("other-session derivative")
        parent = self.services.artifacts.register(
            parent_path, kind="txt", role="correction", session_id=self.sid
        )
        child = self.services.artifacts.register(
            child_path,
            kind="txt",
            role="translation",
            session_id=other,
            parent_ids=[parent.id],
        )
        response = self.change(None)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(parent_path.exists())
        self.assertTrue(child_path.exists())
        with self.services.database.session() as session:
            self.assertIsNone(session.get(m.Artifact, parent.id).session_id)
            self.assertEqual(session.get(m.Artifact, child.id).session_id, other)

    def test_recording_replacement_keeps_text_and_plan_but_invalidates_assembly(self):
        plan = self.prepare()
        media = self.upload(self.wav_data(100), "recording.wav")
        self.assertEqual(
            self.change(media["source_asset_id"], "media").status_code, 200
        )
        p = self.services.paths.uploads / "assembly.wav"
        p.write_bytes(b"assembly")
        assembly = self.services.artifacts.register(
            p, kind="audio", role="assembled_audio", session_id=self.sid
        )
        new_media = self.upload(self.wav_data(200), "replacement.wav")
        changed = self.change(new_media["source_asset_id"], "media")
        self.assertEqual(changed.status_code, 200, changed.get_json())
        with self.services.database.session() as session:
            self.assertIsNotNone(
                session.get(m.GenerationPlanRevision, plan["selected_revision_id"])
            )
            self.assertEqual(session.get(m.Artifact, assembly.id).state, "stale")
        self.assertEqual(
            self.client.get(self.base + "/sources/status").get_json()["primary"][
                "artifact_id"
            ],
            self.uploaded["artifact_id"],
        )

    def test_prepare_is_separate_from_generation_and_selection_does_not_copy(self):
        first = self.prepare()
        second = self.prepare()
        with self.services.database.session() as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(m.GenerationRun)), 0
            )
            self.assertEqual(session.scalar(select(func.count()).select_from(m.Job)), 0)
        selected = self.post(
            "/generation-plan/select",
            {
                "revision_id": first["selected_revision_id"],
                "expected_plan_revision_id": second["selected_revision_id"],
            },
        )
        self.assertEqual(selected.status_code, 200, selected.get_json())
        self.assertFalse(selected.get_json()["created_revision"])
        state = self.client.get(self.base + "/generation-plan/status").get_json()
        self.assertEqual(state["selected_revision_id"], first["selected_revision_id"])
        self.assertEqual(state["latest_revision_id"], second["selected_revision_id"])
        self.assertEqual(state["total"], 2)

    def test_review_is_invalidated_by_spoken_content_changes(self):
        plan = self.prepare()
        response = self.post(
            "/generation-plan/review",
            {
                "revision_id": plan["selected_revision_id"],
                "content_signature": plan["content_signature"],
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(
            self.client.get(self.base + "/generation-plan/status").get_json()["items"][
                0
            ]["reviewed"]
        )
        with self.services.database.session() as session:
            segment = session.scalar(
                select(m.GenerationSegment).where(
                    m.GenerationSegment.plan_revision_id == plan["selected_revision_id"]
                )
            )
            segment.optimized_text = "Changed wording."
        self.assertFalse(
            self.client.get(self.base + "/generation-plan/status").get_json()["items"][
                0
            ]["reviewed"]
        )
        response = self.post(
            "/generation-plan/review",
            {
                "revision_id": plan["selected_revision_id"],
                "content_signature": plan["content_signature"],
            },
        )
        self.assertEqual(response.status_code, 409)

    def test_generation_freezes_prepared_words_and_rejects_a_later_edit(self):
        plan = self.prepare()
        run = self.services.generation.start(
            self.sid, speech_plan_revision_id=plan["selected_revision_id"]
        )
        with self.services.database.session() as session:
            stored = session.get(m.GenerationRun, run["id"])
            self.assertTrue(stored.settings_snapshot_json["speech_plan_frozen"])
            self.assertFalse(
                stored.settings_snapshot_json["text"]["llm_tts_optimization"]
            )
            segment = session.scalar(
                select(m.GenerationSegment).where(
                    m.GenerationSegment.plan_revision_id == plan["selected_revision_id"]
                )
            )
            segment.text = "Changed after queueing."
        with patch(
            "pandrator.web.workflow_handlers.hydrate_tts_settings",
            side_effect=AssertionError("must stop before inference"),
        ):
            with self.assertRaisesRegex(
                ValueError, "changed after generation was queued"
            ):
                self.services.workflow_handlers.run_generation(
                    {"generation_run_id": run["id"]}, lambda *_: None, threading.Event()
                )

    def test_editing_reviewed_plan_creates_copy_without_changing_approved_text(self):
        first = self.prepare()
        self.post(
            "/generation-plan/review",
            {
                "revision_id": first["selected_revision_id"],
                "content_signature": first["content_signature"],
            },
        )
        segment = self.services.generation.list_segments(self.sid)["items"][0]
        result = self.services.generation.update_segment(
            segment["id"], segment["revision"], {"text": "Editorial revision."}
        )
        self.assertNotEqual(result["id"], segment["id"])
        with self.services.database.session() as session:
            self.assertEqual(
                plan_blocks.block_by_id(session, segment["id"]).text, segment["text"]
            )
            self.assertIsNotNone(
                session.get(m.SpeechPlanReview, first["selected_revision_id"])
            )
        state = self.client.get(self.base + "/generation-plan/status").get_json()
        self.assertNotEqual(
            state["selected_revision_id"], first["selected_revision_id"]
        )
        self.assertFalse(state["items"][0]["reviewed"])

    def test_batch_edits_copy_reviewed_plan_only_once(self):
        first = self.prepare()
        self.post(
            "/generation-plan/review",
            {
                "revision_id": first["selected_revision_id"],
                "content_signature": first["content_signature"],
            },
        )
        segments = self.services.generation.list_segments(self.sid)["items"]
        changes = [
            {
                "id": row["id"],
                "revision": row["revision"],
                "changes": {"text": row["text"] + " Edited."},
            }
            for row in segments
        ]
        result = self.services.generation.update_segments(self.sid, changes)
        self.assertEqual(len(result["items"]), len(changes))
        state = self.client.get(self.base + "/generation-plan/status").get_json()
        self.assertEqual(state["total"], 2)
        with self.services.database.session() as session:
            self.assertEqual(
                plan_blocks.block_by_id(session, segments[0]["id"]).text,
                segments[0]["text"],
            )

    def test_replacement_timing_requires_explicit_confirmation(self):
        from pandrator.web.source_management import require_recording_timing_review

        first = self.upload(self.wav_data(100), "first.wav")
        second = self.upload(self.wav_data(200), "second.wav")
        self.assertEqual(
            self.change(first["source_asset_id"], "media").status_code, 200
        )
        response = self.change(second["source_asset_id"], "media")
        self.assertEqual(response.status_code, 200, response.get_json())
        state = response.get_json()
        self.assertTrue(state["timing_review"]["required"])
        with self.assertRaisesRegex(ValueError, "Verify speech timing"):
            require_recording_timing_review(
                self.services.database,
                self.sid,
                {"export_mode": "audio", "audio_mode": "mixed"},
            )
        confirmation = self.post(
            "/sources/confirm-timing",
            {
                "expected_revision": state["session_revision"],
                "media_artifact_id": second["artifact_id"],
            },
        )
        self.assertEqual(confirmation.status_code, 200, confirmation.get_json())
        require_recording_timing_review(
            self.services.database,
            self.sid,
            {"export_mode": "audio", "audio_mode": "mixed"},
        )

    def test_invalid_recording_does_not_reset_the_session(self):
        first = self.prepare()
        source = self.upload(b"not real media", "broken.mp4")
        response = self.change(source["source_asset_id"])
        self.assertEqual(response.status_code, 422, response.get_json())
        self.assertEqual(
            self.client.get(self.base + "/generation-plan/status").get_json()[
                "selected_revision_id"
            ],
            first["selected_revision_id"],
        )

    def test_new_session_alternative_preserves_all_original_work(self):
        current = self.client.get(self.base).get_json()
        mode_update = self.client.patch(
            self.base,
            json={"interface_mode": "advanced"},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(mode_update.status_code, 200, mode_update.get_json())
        first = self.prepare()
        replacement = self.upload(
            SRT.replace("Hello", "Goodbye").encode(), "new-session.srt"
        )
        preview = self.post(
            "/sources/change-preview",
            {"role": "primary", "new_source_asset_id": replacement["source_asset_id"]},
        ).get_json()
        response = self.post(
            "/sources/start-new-session",
            {
                "role": "primary",
                "new_source_asset_id": replacement["source_asset_id"],
                "expected_revision": preview["session_revision"],
                "impact_token": preview["impact_token"],
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        created_id = response.get_json()["session_id"]
        self.assertNotEqual(created_id, self.sid)
        self.assertEqual(
            self.client.get(f"/api/v1/sessions/{created_id}").get_json()[
                "interface_mode"
            ],
            "advanced",
        )
        self.assertEqual(
            self.client.get(self.base + "/generation-plan/status").get_json()[
                "selected_revision_id"
            ],
            first["selected_revision_id"],
        )
        self.assertEqual(
            self.client.get(self.base + "/sources/status").get_json()["primary"][
                "artifact_id"
            ],
            self.uploaded["artifact_id"],
        )
        new_state = self.client.get(
            f"/api/v1/sessions/{created_id}/sources/status"
        ).get_json()
        self.assertEqual(
            new_state["primary"]["artifact_id"], replacement["artifact_id"]
        )
        self.assertFalse(new_state["subtitle"]["adoption_required"])
        with self.services.database.session() as session:
            self.assertEqual(
                session.get(m.OutcomePlan, created_id).value_json,
                session.get(m.OutcomePlan, self.sid).value_json,
            )

    def test_file_bundle_after_reset_skips_tombstones_and_includes_attached_source(
        self,
    ):
        import json
        import zipfile
        from pathlib import Path

        from pandrator.web.bundles import SessionBundleService

        replacement = self.upload(
            SRT.replace("Hello", "Goodbye").encode(), "replacement.srt"
        )
        self.assertEqual(self.change(replacement["source_asset_id"]).status_code, 200)
        destination = Path(self.temp.name) / "after-reset.pandrator-session"
        SessionBundleService(self.services.database, self.services.paths).export_bundle(
            self.sid, destination
        )
        with zipfile.ZipFile(destination) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        self.assertIn(
            replacement["artifact_id"],
            [row["source_id"] for row in manifest["artifacts"]],
        )
        self.assertFalse(
            any(row["state"] == "deleted" for row in manifest["artifacts"])
        )

    def test_source_reset_retries_are_idempotent(self):
        preview = self.post("/sources/change-preview", {"role": "primary"}).get_json()
        first = self.change(None, preview=preview, key="same-reset-request")
        second = self.change(None, preview=preview, key="same-reset-request")
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(first.get_json(), second.get_json())
        self.assertEqual(second.headers.get("Idempotency-Replayed"), "true")


class NarrationPrimarySourceReplacementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temp.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.addCleanup(self.app.extensions["pandrator"]["database"].dispose)
        self.client = self.app.test_client()
        token = bootstrap.issue()
        csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()["csrf_token"]
        self.headers = {"X-CSRF-Token": csrf}
        self.services = self.app.extensions["pandrator"]["services"]

    def upload(self, data: bytes, filename: str, sid: str | None = None) -> dict:
        fields = {"file": (io.BytesIO(data), filename)}
        if sid:
            fields["session_id"] = sid
        response = self.client.post(
            "/api/v1/uploads", data=fields, headers=self.headers
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    @staticmethod
    def _build_epub_bytes(
        chapters: list[tuple[str, list[str]]], *, shift_days: int = 0
    ) -> bytes:
        import zipfile
        from datetime import datetime, timedelta
        from pathlib import Path

        from ebooklib import epub

        book = epub.EpubBook()
        book.set_identifier("source-replace-test")
        book.set_title("Source Replace Fixture")
        book.set_language("en")
        spine: list = ["nav"]
        toc = []
        for idx, (title, paragraphs) in enumerate(chapters, start=1):
            chapter = epub.EpubHtml(
                title=title, file_name=f"chapter_{idx}.xhtml", lang="en"
            )
            body = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
            chapter.content = f"<html><body><h1>{title}</h1>{body}</body></html>"
            book.add_item(chapter)
            spine.append(chapter)
            toc.append(epub.Link(f"chapter_{idx}.xhtml", title, f"chap-{idx}"))
        book.toc = toc
        book.spine = spine
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        with tempfile.TemporaryDirectory() as tmp:
            epub_path = Path(tmp) / "book.epub"
            epub.write_epub(str(epub_path), book)
            raw = epub_path.read_bytes()
        if not shift_days:
            return raw
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w") as dst:
            for info in src.infolist():
                year, month, day, hour, minute, second = info.date_time[:6]
                moved = datetime(
                    year, max(month, 1), max(day, 1), hour, minute, second
                ) + timedelta(days=shift_days)
                entry = zipfile.ZipInfo(
                    info.filename,
                    (
                        moved.year,
                        moved.month,
                        moved.day,
                        moved.hour,
                        moved.minute,
                        moved.second,
                    ),
                )
                entry.compress_type = (
                    zipfile.ZIP_STORED
                    if info.filename == "mimetype" or info.is_dir()
                    else zipfile.ZIP_DEFLATED
                )
                dst.writestr(entry, src.read(info))
        return out.getvalue()

    @staticmethod
    def _build_pdf_bytes(lines: list[str], *, title: str = "Doc") -> bytes:
        import pymupdf as fitz

        with fitz.open() as document:
            document.set_metadata({"title": title})
            page = document.new_page(width=500, height=700)
            y = 72
            for line in lines:
                if line == "\f":
                    page, y = document.new_page(width=500, height=700), 72
                    continue
                page.insert_text((72, y), line, fontsize=12)
                y += 24
            return document.tobytes()

    def _create_voiced_audiobook(self, data: bytes, filename: str) -> dict:
        from pandrator.web.generation_audio_identity import IDENTITY_KEY
        from pandrator.web.workspace_settings import WorkspaceSettingsService

        created = self.client.post(
            "/api/v1/sessions",
            json={
                "name": f"Audiobook replacement {uuid.uuid4().hex[:8]}",
                "workflow_kind": "audiobook",
                "source_language": "en",
            },
            headers=self.headers,
        )
        self.assertEqual(created.status_code, 201, created.get_json())
        sid = created.get_json()["id"]
        uploaded = self.upload(data, filename, sid)
        WorkspaceSettingsService(self.services.database).update(
            sid, "text", 0, {"audiobook_chunking": "manual", "max_sentence_length": 160}
        )

        def _segment(text: str, _options: dict, progress_callback=None):
            return [
                {"original_sentence": line.strip()}
                for line in text.splitlines()
                if line.strip()
            ]

        with patch("pandrator.logic.text_preprocessor.preprocess_text", side_effect=_segment):
            cleaned = self.services.workflow_handlers.clean_source(
                self.services.workflows.resolve_stage(sid, "clean_source").payload,
                lambda *_a: None,
                threading.Event(),
            )
            prepared = self.services.workflow_handlers.prepare_text(
                self.services.workflows.resolve_stage(sid, "prepare_text").payload,
                lambda *_a: None,
                threading.Event(),
            )
        with self.services.database.session() as session:
            revision_id = session.scalar(
                select(m.GenerationPlan.active_revision_id).where(
                    m.GenerationPlan.session_id == sid
                )
            )
            record = session.get(m.SessionRecord, sid)
            session_dir = self.services.paths.sessions / record.storage_key
            segments = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(
                        m.GenerationSegment.plan_revision_id == revision_id,
                        m.GenerationSegment.removed.is_(False),
                    )
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
            block_ids = [seg.id for seg in segments]
        start_prep = self.services.generation.prepare_start(
            sid, speech_plan_revision_id=revision_id, retain_speech_inputs=False
        )
        identities = start_prep["frozen_snapshot"]["generation_audio_identities"]
        session_dir.mkdir(parents=True, exist_ok=True)
        for seg_id in block_ids:
            take_path = session_dir / f"take-{seg_id}.wav"
            take_path.write_bytes(SessionSourcePlanControlTests.wav_data(120))
            take_artifact = self.services.artifacts.register(
                take_path,
                kind="audio",
                role="audio_take",
                session_id=sid,
                metadata={IDENTITY_KEY: identities[seg_id]},
            )
            with self.services.database.immediate_session() as session:
                segment = session.get(m.GenerationSegment, (revision_id, seg_id))
                segment.status = "completed"
                session.add(
                    m.AudioTake(
                        generation_segment_id=seg_id,
                        artifact_id=take_artifact.id,
                        kind="tts",
                        status="completed",
                        is_active=True,
                    )
                )
        return {
            "sid": sid,
            "base": f"/api/v1/sessions/{sid}",
            "uploaded": uploaded,
            "clean_artifact_id": cleaned["artifact_id"],
            "prepared_artifact_id": prepared["artifact_id"],
            "revision_id": revision_id,
            "block_ids": block_ids,
        }

    def _post(self, base: str, suffix: str, data: dict):
        return self.client.post(
            base + suffix,
            json=data,
            headers={**self.headers, "Idempotency-Key": uuid.uuid4().hex},
        )

    def _preview(self, base: str, asset_id: str | None) -> dict:
        response = self._post(
            base,
            "/sources/change-preview",
            {"role": "primary", "new_source_asset_id": asset_id},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def _change(self, base: str, asset_id: str | None, preview: dict | None = None):
        if preview is None:
            preview = self._preview(base, asset_id)
        return self._post(
            base,
            "/sources/change",
            {
                "role": "primary",
                "new_source_asset_id": asset_id,
                "expected_revision": preview["session_revision"],
                "impact_token": preview["impact_token"],
            },
        )

    def test_byte_identical_primary_epub_preserves_plan_and_takes(self):
        chapters = [
            ("Chapter One", ["The lantern burned beside the window.", "Rain tapped on the glass."]),
            ("Chapter Two", ["Nobody came up the stairs."]),
        ]
        epub_bytes = self._build_epub_bytes(chapters)
        book = self._create_voiced_audiobook(epub_bytes, "book.epub")
        replacement = self.upload(epub_bytes, "book-copy.epub")

        preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertFalse(preview["destructive"])
        self.assertTrue(preview["text_unchanged"])
        self.assertEqual(preview["counts"], {})
        self.assertEqual(preview["artifact_counts"], {})
        self.assertEqual(preview["derived_files"], 0)

        changed = self._change(book["base"], replacement["source_asset_id"], preview=preview)
        self.assertEqual(changed.status_code, 200, changed.get_json())
        body = changed.get_json()
        self.assertTrue(body["unchanged"])
        self.assertTrue(body["text_unchanged"])

        status = self.client.get(book["base"] + "/generation-plan/status").get_json()
        self.assertEqual(status["selected_revision_id"], book["revision_id"])
        self.assertEqual(status["source_compatibility"], "exact")
        self.assertIsNone(status["warning"])
        self.assertTrue(status["can_generate"])
        active_item = next(
            item for item in status["items"] if item["id"] == book["revision_id"]
        )
        self.assertEqual(active_item["reusable_segment_count"], len(book["block_ids"]))
        self.assertEqual(active_item["stale_segment_count"], 0)
        segments = self.services.generation.list_segments(book["sid"])["items"]
        self.assertEqual([item["id"] for item in segments], book["block_ids"])
        self.assertTrue(all(item["audio_reuse_reason"] == "reusable" for item in segments))

    def test_repacked_identical_text_epub_keeps_plan_takes_and_workflow_reuse(self):
        from pandrator.web.source_management import preview_source_change

        chapters = [
            ("Chapter One", ["The lantern burned beside the window.", "Rain tapped on the glass."]),
            ("Chapter Two", ["The letter lay unopened on the desk."]),
        ]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=2)
        self.assertNotEqual(original, repacked)

        book = self._create_voiced_audiobook(original, "book.epub")
        replacement = self.upload(repacked, "book-repacked.epub")
        with self.services.database.session() as db:
            old_art = db.get(m.Artifact, book["uploaded"]["artifact_id"])
            new_art = db.get(m.Artifact, replacement["artifact_id"])
            self.assertNotEqual(old_art.content_hash, new_art.content_hash)

        # Direct preview_source_change (no paths) omits text_unchanged so its token differs from HTTP preview.
        with self.services.database.session() as db:
            direct_preview = preview_source_change(
                db, book["sid"], "primary", replacement["source_asset_id"]
            )
        preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertNotEqual(preview["impact_token"], direct_preview["impact_token"])
        self.assertFalse(preview["destructive"])
        self.assertTrue(preview["text_unchanged"])
        self.assertEqual(preview["counts"], {})
        self.assertEqual(preview["artifact_counts"], {})
        self.assertEqual(preview["derived_files"], 0)

        # start-new-session accepts a text_unchanged=True preview token and preserves the original.
        forked = self._post(
            book["base"],
            "/sources/start-new-session",
            {
                "role": "primary",
                "new_source_asset_id": replacement["source_asset_id"],
                "expected_revision": preview["session_revision"],
                "impact_token": preview["impact_token"],
            },
        )
        self.assertEqual(forked.status_code, 200, forked.get_json())
        self.assertTrue(forked.get_json()["original_preserved"])

        changed = self._change(book["base"], replacement["source_asset_id"], preview=preview)
        self.assertEqual(changed.status_code, 200, changed.get_json())
        body = changed.get_json()
        self.assertFalse(body["unchanged"])
        self.assertTrue(body["text_unchanged"])
        self.assertEqual(body["removed"], {})
        self.assertEqual(body["primary"]["source_asset_id"], replacement["source_asset_id"])
        self.assertEqual(body["session_revision"], preview["session_revision"] + 1)

        # Plan, block ids, and reusable takes are preserved.
        status = self.client.get(book["base"] + "/generation-plan/status").get_json()
        self.assertEqual(status["selected_revision_id"], book["revision_id"])
        self.assertEqual(status["source_compatibility"], "exact")
        self.assertIsNone(status["warning"])
        self.assertTrue(status["can_generate"])
        active_item = next(
            item for item in status["items"] if item["id"] == book["revision_id"]
        )
        self.assertEqual(active_item["reusable_segment_count"], len(book["block_ids"]))
        self.assertEqual(active_item["stale_segment_count"], 0)
        segments = self.services.generation.list_segments(book["sid"])["items"]
        self.assertEqual([item["id"] for item in segments], book["block_ids"])
        self.assertTrue(all(item["audio_reuse_reason"] == "reusable" for item in segments))

        # Lineage edge carried to clean_text/extracted_text so workflow plan reuses both stages.
        with self.services.database.session() as db:
            edge = db.get(
                m.ArtifactEdge, (replacement["artifact_id"], book["clean_artifact_id"])
            )
            self.assertIsNotNone(edge)
        plan_response = self.client.post(
            book["base"] + "/workflow-plans",
            json={"target_stage": "generate_audio", "overrides": {}},
            headers=self.headers,
        )
        self.assertEqual(plan_response.status_code, 201, plan_response.get_json())
        plan = plan_response.get_json()
        decisions = {step["stage"]: step["decision"] for step in plan["ordered_steps"]}
        self.assertEqual(decisions.get("clean_source"), "reuse_if_unchanged")
        self.assertEqual(decisions.get("prepare_text"), "reuse_if_unchanged")

    def test_repacked_epub_with_preexisting_lineage_drift_keeps_selection_without_fake_edge(self):
        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=3)
        book = self._create_voiced_audiobook(original, "book.epub")
        # Remove the edge from old primary -> clean_text to mirror a session with pre-existing drift.
        with self.services.database.immediate_session() as db:
            edge = db.get(
                m.ArtifactEdge, (book["uploaded"]["artifact_id"], book["clean_artifact_id"])
            )
            if edge is not None:
                db.delete(edge)
        replacement = self.upload(repacked, "book-repacked.epub")
        changed = self._change(book["base"], replacement["source_asset_id"])
        self.assertEqual(changed.status_code, 200, changed.get_json())
        self.assertTrue(changed.get_json()["text_unchanged"])
        with self.services.database.session() as db:
            self.assertIsNone(
                db.get(
                    m.ArtifactEdge, (replacement["artifact_id"], book["clean_artifact_id"])
                )
            )
        status = self.client.get(book["base"] + "/generation-plan/status").get_json()
        self.assertEqual(status["selected_revision_id"], book["revision_id"])
        self.assertEqual(status["current_input"]["artifact_id"], book["prepared_artifact_id"])
        self.assertEqual(status["source_compatibility"], "exact")
        self.assertIsNone(status["warning"])
        self.assertTrue(status["can_generate"])

    def test_changed_word_or_heading_epub_stays_destructive_and_resets(self):
        chapters = [
            ("Chapter One", ["The lantern burned beside the window.", "Rain tapped on the glass."]),
            ("Chapter Two", ["Nobody came up the stairs."]),
        ]
        original = self._build_epub_bytes(chapters)
        changed_word = self._build_epub_bytes(
            [
                ("Chapter One", ["The lantern flickered beside the window.", "Rain tapped on the glass."]),
                ("Chapter Two", ["Nobody came up the stairs."]),
            ]
        )
        changed_heading = self._build_epub_bytes(
            [
                ("Chapter First", ["The lantern burned beside the window.", "Rain tapped on the glass."]),
                ("Chapter Two", ["Nobody came up the stairs."]),
            ]
        )
        for label, variant in (("word", changed_word), ("heading", changed_heading)):
            with self.subTest(variant=label):
                book = self._create_voiced_audiobook(original, f"{label}-orig.epub")
                replacement = self.upload(variant, f"{label}-new.epub")
                preview = self._preview(book["base"], replacement["source_asset_id"])
                self.assertTrue(preview["destructive"])
                self.assertFalse(preview["text_unchanged"])
                self.assertGreater(preview["counts"]["generation_plans"], 0)
                changed = self._change(
                    book["base"], replacement["source_asset_id"], preview=preview
                )
                self.assertEqual(changed.status_code, 200, changed.get_json())
                body = changed.get_json()
                self.assertFalse(body["unchanged"])
                self.assertFalse(body["text_unchanged"])
                self.assertGreater(body["removed"]["generation_plans"], 0)
                with self.services.database.session() as db:
                    self.assertIsNone(
                        db.get(m.GenerationPlanRevision, book["revision_id"])
                    )

    def test_txt_bom_and_crlf_preserved_while_changed_heading_or_break_resets(self):
        base_text = "[[Chapter 1]]\n\nFirst paragraph.\n\nSecond paragraph.\n"
        bom_crlf = ("\ufeff" + base_text.replace("\n", "\r\n")).encode("utf-8")
        book = self._create_voiced_audiobook(base_text.encode("utf-8"), "story.txt")
        same_text = self.upload(bom_crlf, "story-crlf.txt")
        preview = self._preview(book["base"], same_text["source_asset_id"])
        self.assertFalse(preview["destructive"])
        self.assertTrue(preview["text_unchanged"])
        changed = self._change(book["base"], same_text["source_asset_id"], preview=preview)
        self.assertEqual(changed.status_code, 200, changed.get_json())
        self.assertTrue(changed.get_json()["text_unchanged"])
        self.assertEqual(changed.get_json()["removed"], {})
        status = self.client.get(book["base"] + "/generation-plan/status").get_json()
        self.assertEqual(status["selected_revision_id"], book["revision_id"])

        # Changing paragraph break resets.
        joined_break = "[[Chapter 1]]\n\nFirst paragraph.\nSecond paragraph.\n".encode("utf-8")
        diff_break = self.upload(joined_break, "story-joined.txt")
        break_preview = self._preview(book["base"], diff_break["source_asset_id"])
        self.assertTrue(break_preview["destructive"])
        self.assertFalse(break_preview["text_unchanged"])

        # Changing chapter heading resets.
        diff_heading_bytes = "[[Chapter One]]\n\nFirst paragraph.\n\nSecond paragraph.\n".encode("utf-8")
        diff_heading = self.upload(diff_heading_bytes, "story-heading.txt")
        heading_preview = self._preview(book["base"], diff_heading["source_asset_id"])
        self.assertTrue(heading_preview["destructive"])
        self.assertFalse(heading_preview["text_unchanged"])
        reset = self._change(
            book["base"], diff_heading["source_asset_id"], preview=heading_preview
        )
        self.assertEqual(reset.status_code, 200, reset.get_json())
        self.assertGreater(reset.get_json()["removed"]["generation_plans"], 0)

    def test_native_pdf_preserves_while_empty_scanned_pdf_resets(self):
        lines = [
            "Chapter One",
            "The lantern burned beside the window while rain tapped steadily on the glass.",
            "Nobody came up the stairs before midnight.",
        ]
        pdf_a = self._build_pdf_bytes(lines, title="Edition A")
        pdf_b = self._build_pdf_bytes(lines, title="Edition B")
        self.assertNotEqual(pdf_a, pdf_b)
        book = self._create_voiced_audiobook(pdf_a, "native-a.pdf")
        replacement = self.upload(pdf_b, "native-b.pdf")

        with patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            side_effect=AssertionError("OCR must never run during source-change comparison"),
        ):
            preview = self._preview(book["base"], replacement["source_asset_id"])
            self.assertFalse(preview["destructive"])
            self.assertTrue(preview["text_unchanged"])
            changed = self._change(
                book["base"], replacement["source_asset_id"], preview=preview
            )
        self.assertEqual(changed.status_code, 200, changed.get_json())
        self.assertTrue(changed.get_json()["text_unchanged"])
        self.assertEqual(changed.get_json()["removed"], {})

        # The cleaning stage takes out a table of contents however long it is, so an
        # edition with other page numbers there reads the same.
        for first_page in (3, 5):
            contents = [
                f"Chapter {number} The Lantern Beside The Window .......... {first_page + number}"
                for number in range(1, 25)
            ]
            edition = self._build_pdf_bytes(
                ["Contents", *contents, "\f", "Chapter One", "Nobody came up the stairs."]
            )
            asset_id = self.upload(edition, f"contents-{first_page}.pdf")["source_asset_id"]
            listed = self._preview(book["base"], asset_id)
            self.assertEqual(listed["text_unchanged"], first_page == 5)
            self._change(book["base"], asset_id, preview=listed)

        # Two different-bytes image-only / empty PDFs must NOT be treated as identical.
        empty_a = self._build_pdf_bytes([], title="Scan A")
        empty_b = self._build_pdf_bytes([], title="Scan B")
        self.assertNotEqual(empty_a, empty_b)
        scan_sid = self.client.post(
            "/api/v1/sessions",
            json={"name": "Scanned PDF", "workflow_kind": "audiobook"},
            headers=self.headers,
        ).get_json()["id"]
        scan_base = f"/api/v1/sessions/{scan_sid}"
        self.upload(empty_a, "scan-a.pdf", scan_sid)
        scan_rep = self.upload(empty_b, "scan-b.pdf")
        with patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            side_effect=AssertionError("OCR must never run during source-change comparison"),
        ):
            scan_preview = self._preview(scan_base, scan_rep["source_asset_id"])
            self.assertTrue(scan_preview["destructive"])
            self.assertFalse(scan_preview["text_unchanged"])
            scan_changed = self._change(
                scan_base, scan_rep["source_asset_id"], preview=scan_preview
            )
        self.assertEqual(scan_changed.status_code, 200, scan_changed.get_json())
        self.assertFalse(scan_changed.get_json()["text_unchanged"])

    def test_corrupt_replacement_epub_previews_destructive_and_returns_422_on_change(self):
        epub_bytes = self._build_epub_bytes([("Chapter One", ["Steady rain outside."])])
        book = self._create_voiced_audiobook(epub_bytes, "valid.epub")
        corrupt = self.upload(b"not a valid zip archive", "corrupt.epub")

        preview = self._preview(book["base"], corrupt["source_asset_id"])
        self.assertTrue(preview["destructive"])
        self.assertFalse(preview["text_unchanged"])

        changed = self._change(book["base"], corrupt["source_asset_id"], preview=preview)
        self.assertEqual(changed.status_code, 422, changed.get_json())
        self.assertIn("The replacement EPUB cannot be opened", str(changed.get_json()))

        # Original source and plan remain untouched.
        sources = self.client.get(book["base"] + "/sources/status").get_json()
        self.assertEqual(sources["primary"]["artifact_id"], book["uploaded"]["artifact_id"])
        status = self.client.get(book["base"] + "/generation-plan/status").get_json()
        self.assertEqual(status["selected_revision_id"], book["revision_id"])

    def test_source_cleaning_settings_change_invalidates_impact_token(self):
        from pandrator.web.workspace_settings import WorkspaceSettingsService

        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=4)
        book = self._create_voiced_audiobook(original, "book.epub")
        replacement = self.upload(repacked, "book-repacked.epub")

        stale_preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertFalse(stale_preview["destructive"])
        self.assertTrue(stale_preview["text_unchanged"])

        WorkspaceSettingsService(self.services.database).update(
            book["sid"], "source_cleaning", 0, {"remove_footnotes": True}
        )

        refused = self._change(
            book["base"], replacement["source_asset_id"], preview=stale_preview
        )
        self.assertEqual(refused.status_code, 409, refused.get_json())
        self.assertIn("The affected work changed", str(refused.get_json()))

        fresh_preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertNotEqual(fresh_preview["impact_token"], stale_preview["impact_token"])
        ok = self._change(
            book["base"], replacement["source_asset_id"], preview=fresh_preview
        )
        self.assertEqual(ok.status_code, 200, ok.get_json())
        self.assertTrue(ok.get_json()["text_unchanged"])

    def test_epub_default_image_and_table_modes_and_workspace_defaults_override(self):
        from pathlib import Path

        from ebooklib import epub

        from pandrator.web.projects.identity import session_project

        def _epub_with_markup(markup: str) -> bytes:
            book_obj = epub.EpubBook()
            book_obj.set_identifier("epub-modes-test")
            book_obj.set_title("EPUB Modes Fixture")
            book_obj.set_language("en")
            chapter = epub.EpubHtml(
                title="Chapter One", file_name="chapter_1.xhtml", lang="en"
            )
            chapter.content = f"<html><body><h1>Chapter One</h1>{markup}</body></html>"
            book_obj.add_item(chapter)
            book_obj.toc = [epub.Link("chapter_1.xhtml", "Chapter One", "chap-1")]
            book_obj.spine = ["nav", chapter]
            book_obj.add_item(epub.EpubNcx())
            book_obj.add_item(epub.EpubNav())
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "modes.epub"
                epub.write_epub(str(path), book_obj)
                return path.read_bytes()

        markup_a = (
            "<p>The lantern burned beside the window.</p>"
            "<figure><img src='map.png' alt='Map of northern hills'/>"
            "<figcaption>Northern hills</figcaption></figure>"
            "<table><caption>Harvest</caption><thead><tr><th>Crop</th><th>Tonnes</th></tr></thead>"
            "<tbody><tr><td>Wheat</td><td>12</td></tr></tbody></table>"
        )
        markup_b = (
            "<p>The lantern burned beside the window.</p>"
            "<figure><img src='map.png' alt='Map of southern valley'/>"
            "<figcaption>Southern valley</figcaption></figure>"
            "<table><caption>Harvest</caption><thead><tr><th>Grain</th><th>Tonnes</th></tr></thead>"
            "<tbody><tr><td>Wheat</td><td>12</td></tr></tbody></table>"
        )
        book = self._create_voiced_audiobook(_epub_with_markup(markup_a), "modes-a.epub")
        replacement = self.upload(_epub_with_markup(markup_b), "modes-b.epub")

        # Built-in defaults use headers + descriptions, so changed image description/table header resets.
        default_preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertTrue(default_preview["destructive"])
        self.assertFalse(default_preview["text_unchanged"])

        # Updating workspace defaults.source_cleaning invalidates the preview token and takes effect.
        with self.services.database.immediate_session() as db:
            workspace_id = session_project(db, book["sid"]).workspace_id
            db.add(
                m.WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="defaults.source_cleaning",
                    value_json={"epub_image_mode": "skip", "epub_table_mode": "skip"},
                    revision=1,
                )
            )

        stale = self._change(
            book["base"], replacement["source_asset_id"], preview=default_preview
        )
        self.assertEqual(stale.status_code, 409, stale.get_json())
        self.assertIn("The affected work changed", str(stale.get_json()))

        workspace_preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertNotEqual(
            workspace_preview["impact_token"], default_preview["impact_token"]
        )
        self.assertFalse(workspace_preview["destructive"])
        self.assertTrue(workspace_preview["text_unchanged"])
        preserved = self._change(
            book["base"], replacement["source_asset_id"], preview=workspace_preview
        )
        self.assertEqual(preserved.status_code, 200, preserved.get_json())
        self.assertTrue(preserved.get_json()["text_unchanged"])
        self.assertEqual(preserved.get_json()["removed"], {})

    def test_hybrid_native_and_scanned_pdf_and_forced_ocr_stay_destructive(self):
        import pymupdf as fitz

        from pandrator.web.workspace_settings import WorkspaceSettingsService

        def _hybrid_pdf(title: str) -> bytes:
            with fitz.open() as document:
                document.set_metadata({"title": title})
                cover = document.new_page(width=500, height=700)
                cover.insert_text((72, 72), "Chapter One", fontsize=12)
                cover.insert_text(
                    (72, 96),
                    "The lantern burned beside the window while rain tapped steadily on the glass.",
                    fontsize=12,
                )
                # The second page is a scan: a picture and no text of its own.
                scan = document.new_page(width=500, height=700)
                picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 50, 70), False)
                picture.clear_with(200)
                scan.insert_image(scan.rect, pixmap=picture)
                return document.tobytes()

        hybrid_a = _hybrid_pdf("Hybrid A")
        hybrid_b = _hybrid_pdf("Hybrid B")
        self.assertNotEqual(hybrid_a, hybrid_b)
        hybrid_sid = self.client.post(
            "/api/v1/sessions",
            json={
                "name": f"Hybrid PDF {uuid.uuid4().hex[:8]}",
                "workflow_kind": "audiobook",
                "source_language": "en",
            },
            headers=self.headers,
        ).get_json()["id"]
        hybrid_base = f"/api/v1/sessions/{hybrid_sid}"
        self.upload(hybrid_a, "hybrid-a.pdf", hybrid_sid)
        hybrid_rep = self.upload(hybrid_b, "hybrid-b.pdf")

        with patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            side_effect=AssertionError("OCR must never run during source-change comparison"),
        ):
            hybrid_preview = self._preview(hybrid_base, hybrid_rep["source_asset_id"])
            self.assertTrue(hybrid_preview["destructive"])
            self.assertFalse(hybrid_preview["text_unchanged"])

        # Pure native PDF with identical text still stays destructive when pdf_ocr_mode="force".
        lines = [
            "Chapter One",
            "The lantern burned beside the window while rain tapped steadily on the glass.",
            "Nobody came up the stairs before midnight.",
        ]
        native_a = self._build_pdf_bytes(lines, title="Force A")
        native_b = self._build_pdf_bytes(lines, title="Force B")
        book = self._create_voiced_audiobook(native_a, "force-a.pdf")
        force_rep = self.upload(native_b, "force-b.pdf")
        WorkspaceSettingsService(self.services.database).update(
            book["sid"], "source_cleaning", 0, {"pdf_ocr_mode": "force"}
        )

        with patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            side_effect=AssertionError("OCR must never run during source-change comparison"),
        ):
            force_preview = self._preview(book["base"], force_rep["source_asset_id"])
            self.assertTrue(force_preview["destructive"])
            self.assertFalse(force_preview["text_unchanged"])

    def test_pdf_ocr_mode_never_preserves_native_text(self):
        from pandrator.web.workspace_settings import WorkspaceSettingsService

        lines = [
            "Chapter One",
            "The lantern burned beside the window while rain tapped steadily on the glass.",
            "Nobody came up the stairs before midnight.",
        ]
        pdf_a = self._build_pdf_bytes(lines, title="Never A")
        pdf_b = self._build_pdf_bytes(lines, title="Never B")
        book = self._create_voiced_audiobook(pdf_a, "never-a.pdf")
        rep = self.upload(pdf_b, "never-b.pdf")
        WorkspaceSettingsService(self.services.database).update(
            book["sid"], "source_cleaning", 0, {"pdf_ocr_mode": "never"}
        )
        with patch(
            "pandrator.logic.source_cleaning.pdf_adapter.PaddleOCRMediumEngine.recognize",
            side_effect=AssertionError("OCR must never run during source-change comparison"),
        ):
            preview = self._preview(book["base"], rep["source_asset_id"])
            self.assertFalse(preview["destructive"])
            self.assertTrue(preview["text_unchanged"])
            changed = self._change(book["base"], rep["source_asset_id"], preview=preview)
        self.assertEqual(changed.status_code, 200, changed.get_json())
        self.assertTrue(changed.get_json()["text_unchanged"])
        self.assertEqual(changed.get_json()["removed"], {})

    def test_text_unchanged_preview_refuses_409_instead_of_resetting_if_file_or_asset_changes(self):
        from pandrator.web.source_management import (
            change_source_in_session,
            preview_source_change,
        )

        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=3)
        book = self._create_voiced_audiobook(original, "guard-orig.epub")
        replacement = self.upload(repacked, "guard-repacked.epub")

        # Case A: preview promises text_unchanged=True, then current primary file vanishes before apply -> 409, NO reset.
        preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertFalse(preview["destructive"])
        self.assertTrue(preview["text_unchanged"])
        with self.services.database.session() as db:
            old_art = db.get(m.Artifact, book["uploaded"]["artifact_id"])
            old_path = self.services.paths.managed_path(old_art.relative_path)
        backup = old_path.read_bytes()
        try:
            old_path.unlink()
            refused = self._change(
                book["base"], replacement["source_asset_id"], preview=preview
            )
            self.assertEqual(refused.status_code, 409, refused.get_json())
            with self.services.database.session() as db:
                self.assertIsNotNone(
                    db.get(m.GenerationPlanRevision, book["revision_id"])
                )
        finally:
            old_path.write_bytes(backup)

        # Case B: replacement SourceAsset metadata changes before apply -> 409, NO reset.
        preview_b = self._preview(book["base"], replacement["source_asset_id"])
        with self.services.database.immediate_session() as db:
            asset = db.get(m.SourceAsset, replacement["source_asset_id"])
            asset.display_name = "renamed-after-preview.epub"
        refused_b = self._change(
            book["base"], replacement["source_asset_id"], preview=preview_b
        )
        self.assertEqual(refused_b.status_code, 409, refused_b.get_json())
        with self.services.database.session() as db:
            self.assertIsNotNone(db.get(m.GenerationPlanRevision, book["revision_id"]))

        # Case C: direct preview_source_change (without paths) token is still accepted when text_unchanged=True.
        with self.services.database.session() as db:
            direct = preview_source_change(
                db, book["sid"], "primary", replacement["source_asset_id"]
            )
        with self.services.database.immediate_session() as db:
            applied = change_source_in_session(
                self.services,
                db,
                book["sid"],
                role="primary",
                new_source_asset_id=replacement["source_asset_id"],
                expected_revision=direct["session_revision"],
                impact_token=direct["impact_token"],
            )
        self.assertTrue(applied["text_unchanged"])
        self.assertEqual(applied["removed"], {})

    def test_text_section_footnote_and_citation_overrides_affect_comparison_and_token(self):
        from pathlib import Path

        from ebooklib import epub

        from pandrator.web.workspace_settings import WorkspaceSettingsService

        def _epub_with_footnote(note_text: str) -> bytes:
            book_obj = epub.EpubBook()
            book_obj.set_identifier("footnote-test")
            book_obj.set_title("Footnote Fixture")
            book_obj.set_language("en")
            chapter = epub.EpubHtml(
                title="Chapter One", file_name="chapter_1.xhtml", lang="en"
            )
            chapter.content = (
                "<html><body><h1>Chapter One</h1>"
                '<p>The lantern burned beside the window'
                '<a epub:type="noteref" href="footnotes.xhtml#note1">1</a>.</p>'
                "</body></html>"
            )
            notes = epub.EpubHtml(
                title="Footnotes", file_name="footnotes.xhtml", lang="en"
            )
            notes.content = (
                '<html><body><section epub:type="endnotes">'
                f'<aside id="note1" epub:type="footnote">1. {note_text}</aside>'
                "</section></body></html>"
            )
            book_obj.add_item(chapter)
            book_obj.add_item(notes)
            book_obj.toc = [
                epub.Link("chapter_1.xhtml", "Chapter One", "chap-1"),
                epub.Link("footnotes.xhtml", "Footnotes", "footnotes"),
            ]
            book_obj.spine = ["nav", chapter, notes]
            book_obj.add_item(epub.EpubNcx())
            book_obj.add_item(epub.EpubNav())
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "note.epub"
                epub.write_epub(str(path), book_obj)
                return path.read_bytes()

        book = self._create_voiced_audiobook(
            _epub_with_footnote("First detailed explanatory note."), "note-a.epub"
        )
        replacement = self.upload(
            _epub_with_footnote("Second completely different explanatory note."),
            "note-b.epub",
        )

        # Default text.remove_footnotes=False keeps footnotes -> different extracted text.
        with_notes_preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertTrue(with_notes_preview["destructive"])
        self.assertFalse(with_notes_preview["text_unchanged"])

        # Overriding text.remove_footnotes=True invalidates impact_token and yields identical text.
        with self.services.database.session() as db:
            text_rev = db.get(m.SessionSetting, (book["sid"], "text")).revision
        WorkspaceSettingsService(self.services.database).update(
            book["sid"], "text", text_rev, {"remove_footnotes": True}
        )
        stale = self._change(
            book["base"], replacement["source_asset_id"], preview=with_notes_preview
        )
        self.assertEqual(stale.status_code, 409, stale.get_json())
        without_notes_preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertNotEqual(
            without_notes_preview["impact_token"], with_notes_preview["impact_token"]
        )
        self.assertFalse(without_notes_preview["destructive"])
        self.assertTrue(without_notes_preview["text_unchanged"])

    def test_extension_mismatch_renamed_display_name_and_md_stay_destructive(self):
        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original_epub = self._build_epub_bytes(chapters, shift_days=0)
        repacked_epub = self._build_epub_bytes(chapters, shift_days=5)
        book = self._create_voiced_audiobook(original_epub, "book.epub")
        rep_epub = self.upload(repacked_epub, "book-repacked.epub")

        # Misleading display_name suffix (".txt") on managed .epub paths still compares via path suffix.
        with self.services.database.immediate_session() as db:
            db.get(m.SourceAsset, book["uploaded"]["source_asset_id"]).display_name = "disguised.txt"
            db.get(m.SourceAsset, rep_epub["source_asset_id"]).display_name = "disguised-2.txt"
        renamed_preview = self._preview(book["base"], rep_epub["source_asset_id"])
        self.assertFalse(renamed_preview["destructive"])
        self.assertTrue(renamed_preview["text_unchanged"])

        # Cross-format .epub -> .txt with identical extracted text stays destructive.
        with self.services.database.session() as db:
            clean_art = db.get(m.Artifact, book["clean_artifact_id"])
            extracted_bytes = self.services.paths.managed_path(
                clean_art.relative_path
            ).read_bytes()
        rep_txt = self.upload(extracted_bytes, "extracted.txt")
        cross_preview = self._preview(book["base"], rep_txt["source_asset_id"])
        self.assertTrue(cross_preview["destructive"])
        self.assertFalse(cross_preview["text_unchanged"])

        # .txt -> .md with identical text bytes stays destructive (different extension / .md unsupported).
        txt_bytes = b"[[Chapter 1]]\n\nFirst paragraph.\n"
        txt_book = self._create_voiced_audiobook(txt_bytes, "notes.txt")
        md_rep = self.upload(txt_bytes + b"\r\n", "notes.md")
        md_preview = self._preview(txt_book["base"], md_rep["source_asset_id"])
        self.assertTrue(md_preview["destructive"])
        self.assertFalse(md_preview["text_unchanged"])

    def test_source_change_extracts_once_outside_write_lock_and_falls_back_on_key_mismatch(self):
        from pandrator.logic import file_handler
        from pandrator.web.source_management import change_source_in_session

        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=6)
        book = self._create_voiced_audiobook(original, "precomp-orig.epub")
        replacement = self.upload(repacked, "precomp-repacked.epub")
        preview = self._preview(book["base"], replacement["source_asset_id"])

        with patch.object(
            file_handler,
            "extract_text_from_epub_with_left_out",
            wraps=file_handler.extract_text_from_epub_with_left_out,
        ) as spy:
            changed = self._change(
                book["base"], replacement["source_asset_id"], preview=preview
            )
            self.assertEqual(changed.status_code, 200, changed.get_json())
            self.assertTrue(changed.get_json()["text_unchanged"])
            # Exactly 2 extractions (current + replacement) in precompute outside the write lock, 0 inside.
            self.assertEqual(spy.call_count, 2)

        # Direct call with a mismatched precomputed key falls back cleanly to live extraction.
        repacked_2 = self._build_epub_bytes(chapters, shift_days=7)
        rep_2 = self.upload(repacked_2, "precomp-repacked-2.epub")
        preview_2 = self._preview(book["base"], rep_2["source_asset_id"])
        with self.services.database.immediate_session() as db:
            applied = change_source_in_session(
                self.services,
                db,
                book["sid"],
                role="primary",
                new_source_asset_id=rep_2["source_asset_id"],
                expected_revision=preview_2["session_revision"],
                impact_token=preview_2["impact_token"],
                _precomputed_text_match=(("mismatched-key",), False),
            )
        self.assertTrue(applied["text_unchanged"])
        self.assertEqual(applied["removed"], {})

    def test_deleted_current_primary_artifact_is_not_treated_as_unchanged(self):
        from pandrator.web.source_management import (
            _effective_source_cleaning_settings,
            _same_extracted_text,
        )
        from pandrator.web.source_resolution import resolve_primary_source

        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=2)
        book = self._create_voiced_audiobook(original, "del-orig.epub")
        replacement = self.upload(repacked, "del-repacked.epub")

        with self.services.database.immediate_session() as db:
            db.get(m.Artifact, book["uploaded"]["artifact_id"]).state = "deleted"
        with self.services.database.session() as db:
            current_primary = resolve_primary_source(db, book["sid"])
            asset = db.get(m.SourceAsset, replacement["source_asset_id"])
            cleaning, _ = _effective_source_cleaning_settings(db, book["sid"])
            self.assertFalse(
                _same_extracted_text(
                    db, self.services.paths, current_primary, asset, cleaning
                )
            )
        preview = self._preview(book["base"], replacement["source_asset_id"])
        self.assertFalse(preview["text_unchanged"])

    def test_lineage_carries_direct_prepared_text_chained_clean_text_and_round_trip(self):
        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        epub_a = self._build_epub_bytes(chapters, shift_days=0)
        epub_b = self._build_epub_bytes(chapters, shift_days=4)
        book = self._create_voiced_audiobook(epub_a, "roundtrip-a.epub")
        asset_a_id = book["uploaded"]["source_asset_id"]
        art_a_id = book["uploaded"]["artifact_id"]
        rep_b = self.upload(epub_b, "roundtrip-b.epub")
        asset_b_id = rep_b["source_asset_id"]
        art_b_id = rep_b["artifact_id"]

        # Create a chained clean_text whose intermediate parent is soft-deleted, plus a direct prepared_text child.
        with self.services.database.session() as db:
            record = db.get(m.SessionRecord, book["sid"])
            session_dir = self.services.paths.sessions / record.storage_key
            orig_prepared_bytes = self.services.paths.managed_path(
                db.get(m.Artifact, book["prepared_artifact_id"]).relative_path
            ).read_bytes()
        chained_path = session_dir / "chained-clean.txt"
        chained_path.write_text("Chapter One\n\nThe lantern burned beside the window.\n", encoding="utf-8")
        chained_clean = self.services.artifacts.register(
            chained_path,
            kind="text",
            role="clean_text",
            session_id=book["sid"],
            parent_ids=[book["clean_artifact_id"]],
        )
        direct_prep_path = session_dir / "direct-prepared.json"
        direct_prep_path.write_bytes(orig_prepared_bytes)
        direct_prep = self.services.artifacts.register(
            direct_prep_path,
            kind="json",
            role="prepared_text",
            session_id=book["sid"],
            parent_ids=[art_a_id],
        )
        with self.services.database.immediate_session() as db:
            db.get(m.Artifact, book["clean_artifact_id"]).state = "deleted"

        # A -> B carries edges to both the chained clean_text and the direct prepared_text child.
        swap_ab = self._change(book["base"], asset_b_id)
        self.assertEqual(swap_ab.status_code, 200, swap_ab.get_json())
        self.assertTrue(swap_ab.get_json()["text_unchanged"])
        with self.services.database.session() as db:
            self.assertIsNotNone(db.get(m.ArtifactEdge, (art_b_id, chained_clean.id)))
            self.assertIsNotNone(db.get(m.ArtifactEdge, (art_b_id, direct_prep.id)))
            # Restore original clean_artifact_id for round-trip workflow-plan check.
            db.get(m.Artifact, book["clean_artifact_id"]).state = "current"

        # B -> A round-trip avoids duplicate ArtifactEdge PK errors and preserves plan/takes.
        swap_ba = self._change(book["base"], asset_a_id)
        self.assertEqual(swap_ba.status_code, 200, swap_ba.get_json())
        self.assertTrue(swap_ba.get_json()["text_unchanged"])
        self.assertEqual(swap_ba.get_json()["removed"], {})
        status = self.client.get(book["base"] + "/generation-plan/status").get_json()
        self.assertEqual(status["selected_revision_id"], book["revision_id"])
        self.assertTrue(status["can_generate"])
        segments = self.services.generation.list_segments(book["sid"])["items"]
        self.assertEqual([item["id"] for item in segments], book["block_ids"])
        self.assertTrue(all(item["audio_reuse_reason"] == "reusable" for item in segments))

    def test_change_preview_and_start_new_session_extract_outside_db_sessions_and_write_lock(self):
        from contextlib import contextmanager

        from pandrator.logic import file_handler

        chapters = [("Chapter One", ["The lantern burned beside the window."])]
        original = self._build_epub_bytes(chapters, shift_days=0)
        repacked = self._build_epub_bytes(chapters, shift_days=8)
        book = self._create_voiced_audiobook(original, "lock-orig.epub")
        replacement = self.upload(repacked, "lock-repacked.epub")

        in_session = {"read": False, "snapshot": False, "write": False}
        observed_during_extract: list[tuple[bool, bool, bool]] = []
        real_session = self.services.database.session
        real_snapshot = self.services.database.snapshot_session
        real_immediate = self.services.database.immediate_session
        real_extract = file_handler.extract_text_from_epub_with_left_out

        @contextmanager
        def tracked_session():
            prev = in_session["read"]
            in_session["read"] = True
            try:
                with real_session() as db:
                    yield db
            finally:
                in_session["read"] = prev

        @contextmanager
        def tracked_snapshot():
            prev = in_session["snapshot"]
            in_session["snapshot"] = True
            try:
                with real_snapshot() as db:
                    yield db
            finally:
                in_session["snapshot"] = prev

        @contextmanager
        def tracked_immediate():
            prev = in_session["write"]
            in_session["write"] = True
            try:
                with real_immediate() as db:
                    yield db
            finally:
                in_session["write"] = prev

        def tracked_extract(*args, **kwargs):
            observed_during_extract.append(
                (in_session["read"], in_session["snapshot"], in_session["write"])
            )
            return real_extract(*args, **kwargs)

        with (
            patch.object(self.services.database, "session", side_effect=tracked_session),
            patch.object(
                self.services.database,
                "snapshot_session",
                side_effect=tracked_snapshot,
            ),
            patch.object(
                self.services.database,
                "immediate_session",
                side_effect=tracked_immediate,
            ),
            patch.object(
                file_handler,
                "extract_text_from_epub_with_left_out",
                side_effect=tracked_extract,
            ) as spy,
        ):
            preview = self._preview(book["base"], replacement["source_asset_id"])
            self.assertTrue(preview["text_unchanged"])
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(
                observed_during_extract, [(False, False, False), (False, False, False)]
            )

            spy.reset_mock()
            observed_during_extract.clear()
            started = self.client.post(
                book["base"] + "/sources/start-new-session",
                json={
                    "role": "primary",
                    "new_source_asset_id": replacement["source_asset_id"],
                    "expected_revision": preview["session_revision"],
                    "impact_token": preview["impact_token"],
                },
                headers={**self.headers, "Idempotency-Key": uuid.uuid4().hex},
            )
            self.assertEqual(started.status_code, 200, started.get_json())
            self.assertTrue(started.get_json().get("session_id"))
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(
                observed_during_extract, [(False, False, False), (False, False, False)]
            )
