"""Add promoted GenerationRun summary columns and generation read indexes.

1. Partial expression index ``ix_generation_segments_plan_boundary_flags`` on
   ``generation_segments`` lets ``boundary_flag_count`` and ``boundary_flags``
   filters avoid full-revision JSON scans.
2. Covering index ``ix_generation_revision_blocks_rev_removed_ordinal`` on
   ``generation_revision_blocks`` serves active-ordinal successor lookups.
3. Seven lightweight columns on ``generation_runs`` (plus
   ``ix_generation_runs_interrupted_generation_run_id``) let time estimates,
   scheduling, comparison exports, narrow segment reads, take publication, and
   assembly invalidation avoid decoding multi-megabyte snapshot and
   audio-version JSON blobs.

Revision ID: 0096_generation_read_summary_columns
Revises: 0095_foreign_key_indexes
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

from pandrator.web.generation_run_summary import extract_generation_run_summary

revision = "0096_generation_read_summary_columns"
down_revision = "0095_foreign_key_indexes"
branch_labels = None
depends_on = None

_CHUNK = 500
_log = logging.getLogger(__name__)

_BOUNDARY_FLAGS_INDEX = "ix_generation_segments_plan_boundary_flags"
_BOUNDARY_FLAGS_DDL = (
    f"CREATE INDEX {_BOUNDARY_FLAGS_INDEX} "
    "ON generation_segments (plan_id, id) "
    "WHERE json_type(speech_block_provenance_json, '$.risk_flags') = 'array' "
    "AND json_array_length(speech_block_provenance_json, '$.risk_flags') > 0"
)
_REV_REMOVED_ORDINAL_INDEX = "ix_generation_revision_blocks_rev_removed_ordinal"
_INTERRUPTED_RUN_INDEX = "ix_generation_runs_interrupted_generation_run_id"
_JSON_WHITESPACE = " \t\r\n"

_RUN_COLUMN_NAMES: tuple[str, ...] = (
    "estimate_service",
    "estimate_model",
    "estimate_concurrency",
    "interrupted_generation_run_id",
    "settings_snapshot_hash",
    "has_audio_version",
    "run_summary_json",
)


def _make_run_columns() -> tuple[tuple[str, sa.Column], ...]:
    return (
        ("estimate_service", sa.Column("estimate_service", sa.String(length=128), nullable=True)),
        ("estimate_model", sa.Column("estimate_model", sa.String(length=255), nullable=True)),
        ("estimate_concurrency", sa.Column("estimate_concurrency", sa.Integer(), nullable=True)),
        (
            "interrupted_generation_run_id",
            sa.Column("interrupted_generation_run_id", sa.String(length=64), nullable=True),
        ),
        (
            "settings_snapshot_hash",
            sa.Column("settings_snapshot_hash", sa.String(length=64), nullable=True),
        ),
        (
            "has_audio_version",
            sa.Column(
                "has_audio_version",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            ),
        ),
        ("run_summary_json", sa.Column("run_summary_json", sa.JSON(), nullable=True)),
    )


def _runs_table() -> sa.TableClause:
    return sa.table(
        "generation_runs",
        sa.column("id", sa.String(length=36)),
        sa.column("settings_snapshot_json", sa.JSON()),
        sa.column("audio_version_json", sa.JSON()),
        sa.column("estimate_service", sa.String(length=128)),
        sa.column("estimate_model", sa.String(length=255)),
        sa.column("estimate_concurrency", sa.Integer()),
        sa.column("interrupted_generation_run_id", sa.String(length=64)),
        sa.column("settings_snapshot_hash", sa.String(length=64)),
        sa.column("has_audio_version", sa.Boolean()),
        sa.column("run_summary_json", sa.JSON()),
    )


def _ensure_index(
    inspector: sa.Inspector,
    index_name: str,
    table_name: str,
    columns: list[str],
) -> None:
    existing = {
        index["name"]: index
        for index in inspector.get_indexes(table_name)
        if index.get("name")
    }.get(index_name)
    if existing is not None:
        if existing["column_names"] != columns or bool(existing.get("unique")):
            raise RuntimeError(
                f"Existing {index_name} index on {table_name} does not match the migration schema."
            )
        return
    op.create_index(index_name, table_name, columns)


def _normalize_sqlite_ddl(sql: str) -> str:
    return " ".join(sql.replace('"', "").replace("`", "").split()).lower()


def _ensure_boundary_flags_index(bind: sa.Connection) -> None:
    existing_sql = bind.execute(
        sa.text(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :name"
        ),
        {"name": _BOUNDARY_FLAGS_INDEX},
    ).scalar_one_or_none()
    if existing_sql is not None:
        if _normalize_sqlite_ddl(str(existing_sql)) != _normalize_sqlite_ddl(
            _BOUNDARY_FLAGS_DDL
        ):
            raise RuntimeError(
                f"Existing {_BOUNDARY_FLAGS_INDEX} index on generation_segments "
                "does not match the migration schema."
            )
        return
    op.execute(sa.text(_BOUNDARY_FLAGS_DDL))


def _backfill_generation_runs() -> int:
    """Populate promoted summary columns for existing generation runs in chunks."""

    runs = _runs_table()
    bind = op.get_bind()
    audio_version_non_null = runs.c.audio_version_json.is_not(None) & (
        sa.func.trim(sa.cast(runs.c.audio_version_json, sa.Text()), _JSON_WHITESPACE)
        != "null"
    )
    summary_missing = runs.c.run_summary_json.is_(None) | (
        sa.func.trim(sa.cast(runs.c.run_summary_json, sa.Text()), _JSON_WHITESPACE)
        == "null"
    )
    filled = 0
    last_id: str | None = None
    while True:
        # Check non-null (and not JSON text 'null') in SQL so large recast blobs
        # are never transferred and legacy SQLAlchemy JSON NULLs stay False.
        stmt = sa.select(
            runs.c.id,
            runs.c.settings_snapshot_json,
            audio_version_non_null.label("audio_version_present"),
            runs.c.has_audio_version,
        ).where(
            runs.c.settings_snapshot_hash.is_(None)
            | summary_missing
            | (audio_version_non_null & runs.c.has_audio_version.is_(False))
        )
        if last_id is not None:
            stmt = stmt.where(runs.c.id > last_id)
        result = bind.execute(stmt.order_by(runs.c.id).limit(_CHUNK))
        updates: list[dict[str, object]] = []
        chunk_last_id = ""
        for row in result:
            run_id, snapshot, audio_version_present, existing_has_av = row
            chunk_last_id = str(run_id)
            summary = extract_generation_run_summary(
                snapshot,
                audio_version=True if audio_version_present else None,
                existing_has_audio_version=bool(existing_has_av),
            )
            updates.append(
                {
                    "b_run_id": chunk_last_id,
                    "b_estimate_service": summary["estimate_service"],
                    "b_estimate_model": summary["estimate_model"],
                    "b_estimate_concurrency": summary["estimate_concurrency"],
                    "b_interrupted_generation_run_id": summary["interrupted_generation_run_id"],
                    "b_settings_snapshot_hash": summary["settings_snapshot_hash"],
                    "b_has_audio_version": summary["has_audio_version"],
                    "b_run_summary_json": summary["run_summary_json"],
                }
            )
        if not updates:
            break
        last_id = chunk_last_id
        bind.execute(
            sa.update(runs)
            .where(runs.c.id == sa.bindparam("b_run_id"))
            .values(
                estimate_service=sa.bindparam("b_estimate_service"),
                estimate_model=sa.bindparam("b_estimate_model"),
                estimate_concurrency=sa.bindparam("b_estimate_concurrency"),
                interrupted_generation_run_id=sa.bindparam("b_interrupted_generation_run_id"),
                settings_snapshot_hash=sa.bindparam("b_settings_snapshot_hash"),
                has_audio_version=sa.bindparam("b_has_audio_version"),
                run_summary_json=sa.bindparam("b_run_summary_json"),
            ),
            updates,
        )
        filled += len(updates)
        if filled >= _CHUNK and filled % _CHUNK == 0:
            _log.info("Backfilled summary metadata for %d generation runs.", filled)
    return filled


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_columns = {col["name"] for col in inspector.get_columns("generation_runs")}
    for col_name, col_def in _make_run_columns():
        if col_name not in existing_columns:
            op.add_column("generation_runs", col_def)

    inspector = sa.inspect(bind)
    _ensure_index(
        inspector,
        _INTERRUPTED_RUN_INDEX,
        "generation_runs",
        ["interrupted_generation_run_id"],
    )
    _ensure_index(
        inspector,
        _REV_REMOVED_ORDINAL_INDEX,
        "generation_revision_blocks",
        ["revision_id", "removed", "ordinal"],
    )
    if bind.dialect.name == "sqlite":
        _ensure_boundary_flags_index(bind)
    _backfill_generation_runs()


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(sa.text(f"DROP INDEX IF EXISTS {_BOUNDARY_FLAGS_INDEX}"))

    inspector = sa.inspect(bind)
    grb_indexes = {
        idx["name"] for idx in inspector.get_indexes("generation_revision_blocks") if idx.get("name")
    }
    if _REV_REMOVED_ORDINAL_INDEX in grb_indexes:
        op.drop_index(_REV_REMOVED_ORDINAL_INDEX, table_name="generation_revision_blocks")

    run_indexes = {
        idx["name"] for idx in inspector.get_indexes("generation_runs") if idx.get("name")
    }
    if _INTERRUPTED_RUN_INDEX in run_indexes:
        op.drop_index(_INTERRUPTED_RUN_INDEX, table_name="generation_runs")

    existing_columns = {col["name"] for col in inspector.get_columns("generation_runs")}
    for col_name in reversed(_RUN_COLUMN_NAMES):
        if col_name in existing_columns:
            op.drop_column("generation_runs", col_name)
