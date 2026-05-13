"""Add opening_hours to clients; multiservice already supported via services table.

Revision ID: 004_multiservice_hours
Revises: 003_waitlist
Create Date: 2026-03-20
"""

import sqlalchemy as sa
from alembic import op

revision = "004_multiservice_hours"
down_revision = "003_waitlist"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # opening_hours: JSON string per day-of-week
    # Format: {"mon":"09:00-18:00","tue":"09:00-18:00",...,"sat":"09:00-13:00","sun":"closed"}
    op.add_column(
        "clients",
        sa.Column(
            "opening_hours",
            sa.Text,
            nullable=True,
            comment='JSON: {"mon":"09:00-18:00","tue":"closed",...} — used to inform the agent only',
        ),
    )
    # outbound_messages queue table for scenario L
    op.create_table(
        "outbound_messages",
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True) if False else sa.Text,
            primary_key=True,
            server_default=sa.text("gen_random_uuid()::text"),
        ),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("to_phone", sa.String(20), nullable=False),
        sa.Column(
            "message_type",
            sa.String(50),
            nullable=False,
            comment="confirmation|reminder|rejection|owner_approval|waitlist_offer|feedback",
        ),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            server_default="queued",
            comment="queued|sent|failed",
        ),
        sa.Column("twilio_sid", sa.String(50), nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("send_after_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_outbound_status", "outbound_messages", ["status", "send_after_utc"])
    op.create_index("ix_outbound_tenant", "outbound_messages", ["tenant_id"])


def downgrade() -> None:
    op.drop_table("outbound_messages")
    op.drop_column("clients", "opening_hours")
