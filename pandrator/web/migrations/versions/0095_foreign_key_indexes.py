"""Add missing indexes on foreign-key columns across the web schema.

With PRAGMA foreign_keys = ON, deleting parent rows (such as thousands of
artifacts during run deletion) forces SQLite to full-scan every unindexed child
foreign-key column. Indexing all remaining unindexed foreign keys eliminates
those per-row scans.

Revision ID: 0095_foreign_key_indexes
Revises: 0094_generation_run_takes
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0095_foreign_key_indexes"
down_revision = "0094_generation_run_takes"
branch_labels = None
depends_on = None


INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_agent_runs_job_id", "agent_runs", ["job_id"]),
    ("ix_agent_runs_result_artifact_id", "agent_runs", ["result_artifact_id"]),
    ("ix_agent_runs_source_artifact_id", "agent_runs", ["source_artifact_id"]),
    (
        "ix_document_revisions_parent_revision_id",
        "document_revisions",
        ["parent_revision_id"],
    ),
    ("ix_exports_artifact_id", "exports", ["artifact_id"]),
    ("ix_exports_job_id", "exports", ["job_id"]),
    ("ix_generation_run_takes_block_id", "generation_run_takes", ["block_id"]),
    ("ix_jobs_workflow_run_id", "jobs", ["workflow_run_id"]),
    ("ix_output_assemblies_artifact_id", "output_assemblies", ["artifact_id"]),
    (
        "ix_password_reset_grants_created_by_user_id",
        "password_reset_grants",
        ["created_by_user_id"],
    ),
    ("ix_performance_plan_entries_block_id", "performance_plan_entries", ["block_id"]),
    (
        "ix_project_folder_memberships_project_id",
        "project_folder_memberships",
        ["project_id"],
    ),
    ("ix_project_links_issuer_user_id", "project_links", ["issuer_user_id"]),
    (
        "ix_project_memberships_granted_by_user_id",
        "project_memberships",
        ["granted_by_user_id"],
    ),
    ("ix_project_memberships_user_id", "project_memberships", ["user_id"]),
    ("ix_project_sound_cues_variant_id", "project_sound_cues", ["variant_id"]),
    (
        "ix_project_sound_plans_speech_plan_revision_id",
        "project_sound_plans",
        ["speech_plan_revision_id"],
    ),
    ("ix_projects_created_by_user_id", "projects", ["created_by_user_id"]),
    ("ix_sound_items_preferred_variant_id", "sound_items", ["preferred_variant_id"]),
    ("ix_sound_variants_artifact_id", "sound_variants", ["artifact_id"]),
    ("ix_sound_variants_job_id", "sound_variants", ["job_id"]),
    ("ix_sources_artifact_id", "sources", ["artifact_id"]),
    ("ix_sources_session_id", "sources", ["session_id"]),
    ("ix_stage_runs_artifact_id", "stage_runs", ["artifact_id"]),
    ("ix_training_runs_output_artifact_id", "training_runs", ["output_artifact_id"]),
    ("ix_training_runs_source_artifact_id", "training_runs", ["source_artifact_id"]),
    (
        "ix_training_runs_source_text_artifact_id",
        "training_runs",
        ["source_text_artifact_id"],
    ),
    (
        "ix_translation_project_branches_source_checkpoint_artifact_id",
        "translation_project_branches",
        ["source_checkpoint_artifact_id"],
    ),
    (
        "ix_translation_projects_checkpoint_artifact_id",
        "translation_projects",
        ["checkpoint_artifact_id"],
    ),
    ("ix_usage_events_workflow_run_id", "usage_events", ["workflow_run_id"]),
    (
        "ix_voice_collection_members_managed_voice_id",
        "voice_collection_members",
        ["managed_voice_id"],
    ),
    ("ix_voice_samples_artifact_id", "voice_samples", ["artifact_id"]),
    ("ix_workflow_runs_session_id", "workflow_runs", ["session_id"]),
    (
        "ix_workspace_invitations_invited_by_user_id",
        "workspace_invitations",
        ["invited_by_user_id"],
    ),
    ("ix_workspace_memberships_user_id", "workspace_memberships", ["user_id"]),
)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    tables = sorted({table_name for _index_name, table_name, _columns in INDEXES})
    existing_by_table = {
        table_name: {
            index["name"]: index
            for index in inspector.get_indexes(table_name)
            if index.get("name")
        }
        for table_name in tables
    }
    for index_name, table_name, columns in INDEXES:
        existing = existing_by_table[table_name].get(index_name)
        if existing is not None:
            if existing["column_names"] != columns or bool(existing.get("unique")):
                raise RuntimeError(
                    f"Existing {index_name} index on {table_name} does not match the migration schema."
                )
            continue
        op.create_index(index_name, table_name, columns)


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    tables = sorted({table_name for _index_name, table_name, _columns in INDEXES})
    existing_by_table = {
        table_name: {
            index["name"]
            for index in inspector.get_indexes(table_name)
            if index.get("name")
        }
        for table_name in tables
    }
    for index_name, table_name, _columns in reversed(INDEXES):
        if index_name in existing_by_table[table_name]:
            op.drop_index(index_name, table_name=table_name)
