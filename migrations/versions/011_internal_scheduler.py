"""Internal scheduler — replace Cal.com dependency.

Revision ID: 011_internal_scheduler
Revises: 010_greeting_template
Create Date: 2026-04-14

Adds:
  - tenant_schedules: weekly availability slots per tenant
  - blocked_slots: manual blocks + Google Calendar events
  - calendar_integrations: Google/Outlook OAuth tokens per tenant
  - services: add slot_interval_min column
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "011_internal_scheduler"
down_revision = "010_greeting_template"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── tenant_schedules ─────────────────────────────────────────────────────
    # Weekly recurring availability — one row per day-block per tenant
    op.create_table(
        "tenant_schedules",
        sa.Column("id", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("day_of_week", sa.SmallInteger(), nullable=False, comment="0=Monday … 6=Sunday"),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["clients.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_tenant_schedules_tenant", "tenant_schedules", ["tenant_id"])

    # ── blocked_slots ────────────────────────────────────────────────────────
    # One-off blocks: manual, Google Calendar events, lunch breaks, etc.
    op.create_table(
        "blocked_slots",
        sa.Column("id", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "source",
            sa.String(32),
            nullable=False,
            server_default="manual",
            comment="manual | google | outlook | ical",
        ),
        sa.Column(
            "external_id", sa.Text(), nullable=True, comment="Google event ID or iCal UID for dedup"
        ),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["clients.id"], ondelete="CASCADE"),
    )
    op.create_index(
        "ix_blocked_slots_tenant_range", "blocked_slots", ["tenant_id", "start_utc", "end_utc"]
    )

    # ── calendar_integrations ────────────────────────────────────────────────
    # OAuth tokens for Google Calendar / Outlook per tenant
    op.create_table(
        "calendar_integrations",
        sa.Column("id", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False, comment="google | outlook"),
        sa.Column("access_token", sa.Text(), nullable=True),
        sa.Column("refresh_token", sa.Text(), nullable=True),
        sa.Column("token_expiry", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "calendar_id",
            sa.Text(),
            nullable=True,
            comment="Google calendar ID or Outlook calendar ID",
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["clients.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id", "provider", name="uq_cal_integration_tenant_provider"),
    )
    op.create_index("ix_calendar_integrations_tenant", "calendar_integrations", ["tenant_id"])

    # ── services: add slot_interval_min ─────────────────────────────────────
    # Slot interval can differ from duration (e.g. 30min slots for 45min visits)
    op.add_column(
        "services",
        sa.Column(
            "slot_interval_min",
            sa.Integer(),
            nullable=True,
            comment="Slot grid interval in minutes. Defaults to duration_min if null.",
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_calendar_integrations_tenant", table_name="calendar_integrations")
    op.drop_table("calendar_integrations")
    op.drop_index("ix_blocked_slots_tenant_range", table_name="blocked_slots")
    op.drop_table("blocked_slots")
    op.drop_index("ix_tenant_schedules_tenant", table_name="tenant_schedules")
    op.drop_table("tenant_schedules")
    op.drop_column("services", "slot_interval_min")
