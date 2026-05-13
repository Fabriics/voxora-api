"""Add admin_intakes table for client intake form submissions.

Revision ID: 008_admin_intakes
Revises: 007_demo_seed
Create Date: 2026-04-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "008_admin_intakes"
down_revision = "007_add_cal_key_ref"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_intakes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("data", sa.Text, nullable=False),
        sa.Column("status", sa.String(50), nullable=False, server_default="pending"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_admin_intakes_status", "admin_intakes", ["status"])


def downgrade() -> None:
    op.drop_table("admin_intakes")
