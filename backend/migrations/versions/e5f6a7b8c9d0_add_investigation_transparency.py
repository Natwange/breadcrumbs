"""add investigation transparency columns

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-20 11:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column(
        "investigation_runs",
        sa.Column("diagnostic_outcome", sa.String(length=50), nullable=True),
    )
    op.create_index(
        op.f("ix_investigation_runs_diagnostic_outcome"),
        "investigation_runs",
        ["diagnostic_outcome"],
        unique=False,
    )
    op.add_column(
        "investigation_runs",
        sa.Column("missing_evidence", _JSON, nullable=True),
    )
    op.add_column("collector_runs", sa.Column("step_order", sa.Integer(), nullable=True))
    op.add_column("collector_runs", sa.Column("action", sa.String(length=100), nullable=True))
    op.add_column(
        "collector_runs", sa.Column("target_service", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "collector_runs", sa.Column("evidence_retrieved", sa.Integer(), nullable=True)
    )
    op.add_column(
        "collector_runs", sa.Column("evidence_accepted", sa.Integer(), nullable=True)
    )
    op.add_column("collector_runs", sa.Column("status_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("collector_runs", "status_reason")
    op.drop_column("collector_runs", "evidence_accepted")
    op.drop_column("collector_runs", "evidence_retrieved")
    op.drop_column("collector_runs", "target_service")
    op.drop_column("collector_runs", "action")
    op.drop_column("collector_runs", "step_order")
    op.drop_column("investigation_runs", "missing_evidence")
    op.drop_index(
        op.f("ix_investigation_runs_diagnostic_outcome"),
        table_name="investigation_runs",
    )
    op.drop_column("investigation_runs", "diagnostic_outcome")
