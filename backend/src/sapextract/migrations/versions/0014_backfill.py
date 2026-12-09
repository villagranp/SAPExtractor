"""Carga inicial por tramos (ADR 0008): tablas ``backfill`` y ``backfill_slice``.

Modos de run ``DELTA_INIT_NO_DATA`` y ``BACKFILL``, disparador ``backfill`` y excepción a
«un run vivo por pipeline» para los tramos.

Revision ID: 0014_backfill
Revises: 0013_pipeline_dependency
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_backfill"
down_revision: str | None = "0013_pipeline_dependency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sx"

MODES_BEFORE = "mode IN ('FULL', 'DELTA_INIT', 'DELTA', 'WATERMARK')"
MODES_AFTER = (
    "mode IN ('FULL', 'DELTA_INIT', 'DELTA', 'WATERMARK', 'DELTA_INIT_NO_DATA', 'BACKFILL')"
)
TRIGGERS_BEFORE = "trigger IN ('schedule', 'manual', 'api', 'dependency')"
TRIGGERS_AFTER = "trigger IN ('schedule', 'manual', 'api', 'dependency', 'backfill')"
LIVE = "status IN ('queued', 'running')"
OPEN_BACKFILL = "status IN ('planned', 'opening', 'loading', 'paused', 'failed')"


def _run_checks(modes: str, triggers: str) -> None:
    op.drop_constraint("ck_run_mode", "run", schema=SCHEMA, type_="check")
    op.drop_constraint("ck_run_trigger", "run", schema=SCHEMA, type_="check")
    op.create_check_constraint("ck_run_mode", "run", modes, schema=SCHEMA)
    op.create_check_constraint("ck_run_trigger", "run", triggers, schema=SCHEMA)


def _live_index(where: str) -> None:
    op.drop_index("uq_run_pipeline_live", table_name="run", schema=SCHEMA)
    op.create_index(
        "uq_run_pipeline_live",
        "run",
        ["pipeline_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text(where),
    )


def upgrade() -> None:
    op.create_table(
        "backfill",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "pipeline_id",
            sa.Uuid(),
            sa.ForeignKey(f"{SCHEMA}.pipeline.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("generation", sa.Integer()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("partition_spec", postgresql.JSONB(), nullable=False),
        sa.Column("parallel", sa.Integer(), nullable=False),
        sa.Column("load_strategy", sa.String(10), nullable=False),
        sa.Column(
            "anchor_run_id", sa.Uuid(), sa.ForeignKey(f"{SCHEMA}.run.id", ondelete="SET NULL")
        ),
        sa.Column("slices_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("slices_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("slices_failed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rows_loaded", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_by", sa.String(100)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('planned', 'opening', 'loading', 'paused', 'completed', 'failed', "
            "'cancelled')",
            name="ck_backfill_status",
        ),
        sa.CheckConstraint("parallel BETWEEN 1 AND 16", name="ck_backfill_parallel"),
        sa.CheckConstraint("load_strategy IN ('upsert', 'append')", name="ck_backfill_strategy"),
        schema=SCHEMA,
    )
    # Un pipeline tiene como máximo una carga por tramos abierta.
    op.create_index(
        "uq_backfill_pipeline_open",
        "backfill",
        ["pipeline_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text(OPEN_BACKFILL),
    )
    op.create_index(
        "ix_backfill_active",
        "backfill",
        ["status"],
        schema=SCHEMA,
        postgresql_where=sa.text("status IN ('opening', 'loading', 'paused')"),
    )
    op.create_table(
        "backfill_slice",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "backfill_id",
            sa.Uuid(),
            sa.ForeignKey(f"{SCHEMA}.backfill.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(200), nullable=False),
        sa.Column("filters", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey(f"{SCHEMA}.run.id", ondelete="SET NULL")),
        sa.Column("rows_loaded", sa.BigInteger()),
        sa.Column("error_code", sa.String(60)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("backfill_id", "seq", name="uq_backfill_slice_seq"),
        sa.CheckConstraint(
            "status IN ('pending', 'queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name="ck_backfill_slice_status",
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_backfill_slice_status", "backfill_slice", ["backfill_id", "status"], schema=SCHEMA
    )
    op.add_column("run", sa.Column("backfill_slice_id", sa.Uuid()), schema=SCHEMA)
    op.create_foreign_key(
        "fk_run_backfill_slice_id_backfill_slice",
        "run",
        "backfill_slice",
        ["backfill_slice_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="SET NULL",
    )
    op.create_index("ix_run_backfill_slice_id", "run", ["backfill_slice_id"], schema=SCHEMA)
    _run_checks(MODES_AFTER, TRIGGERS_AFTER)
    # Los tramos de un backfill corren en paralelo: quedan fuera de «un run vivo por pipeline».
    _live_index(f"{LIVE} AND mode <> 'BACKFILL'")


def downgrade() -> None:
    op.execute(f"DELETE FROM {SCHEMA}.run WHERE mode IN ('BACKFILL', 'DELTA_INIT_NO_DATA')")
    _live_index(LIVE)
    _run_checks(MODES_BEFORE, TRIGGERS_BEFORE)
    op.drop_index("ix_run_backfill_slice_id", table_name="run", schema=SCHEMA)
    op.drop_constraint(
        "fk_run_backfill_slice_id_backfill_slice", "run", schema=SCHEMA, type_="foreignkey"
    )
    op.drop_column("run", "backfill_slice_id", schema=SCHEMA)
    op.drop_index("ix_backfill_slice_status", table_name="backfill_slice", schema=SCHEMA)
    op.drop_table("backfill_slice", schema=SCHEMA)
    op.drop_index("ix_backfill_active", table_name="backfill", schema=SCHEMA)
    op.drop_index("uq_backfill_pipeline_open", table_name="backfill", schema=SCHEMA)
    op.drop_table("backfill", schema=SCHEMA)
