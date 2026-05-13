"""Add waitlist_entries table.

Revision ID: 003_waitlist
Revises: 002_business_context
Create Date: 2026-03-20
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "003_waitlist"
down_revision = "002_business_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "waitlist_entries",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("service_id", UUID(as_uuid=True), sa.ForeignKey("services.id"), nullable=False),
        # Patient contact
        sa.Column("patient_name", sa.String(255), nullable=False),
        sa.Column("patient_phone", sa.String(20), nullable=True),
        # Requested period
        sa.Column(
            "requested_date_from",
            sa.Date,
            nullable=False,
            comment="Earliest date the patient wants",
        ),
        sa.Column(
            "requested_date_to",
            sa.Date,
            nullable=True,
            comment="Latest acceptable date (NULL = any date after from)",
        ),
        # Status
        sa.Column(
            "status",
            sa.String(50),
            nullable=False,
            server_default="waiting",
            comment="waiting | notified | confirmed | expired | cancelled",
        ),
        # Notification tracking
        sa.Column(
            "notified_at_utc",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When we sent the WhatsApp offer",
        ),
        sa.Column(
            "offer_slot_start",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="The slot we offered",
        ),
        sa.Column(
            "offer_expires_at_utc",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Offer expires if patient doesn't confirm",
        ),
        sa.Column(
            "confirmation_token",
            sa.String(255),
            nullable=True,
            comment="One-time token for confirming via WhatsApp reply",
        ),
        # Linked booking (set when confirmed)
        sa.Column("booking_id", UUID(as_uuid=True), sa.ForeignKey("bookings.id"), nullable=True),
        # Timestamps
        sa.Column(
            "session_id",
            sa.String(255),
            nullable=True,
            comment="Retell call_id that created this entry",
        ),
        sa.Column(
            "expires_at",
            sa.Date,
            nullable=False,
            comment="Auto-expire after this date if still waiting",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_waitlist_tenant_id", "waitlist_entries", ["tenant_id"])
    op.create_index("ix_waitlist_status", "waitlist_entries", ["tenant_id", "status"])
    op.create_index(
        "ix_waitlist_service_date",
        "waitlist_entries",
        ["service_id", "requested_date_from", "status"],
    )
    op.create_index("ix_waitlist_token", "waitlist_entries", ["confirmation_token"])

    # RLS
    op.execute("ALTER TABLE waitlist_entries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE waitlist_entries FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON waitlist_entries
        USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON waitlist_entries TO voxora_app")
    op.execute("GRANT ALL ON waitlist_entries TO voxora_admin")

    # updated_at trigger
    op.execute("""
        CREATE TRIGGER trg_waitlist_entries_updated_at
        BEFORE UPDATE ON waitlist_entries
        FOR EACH ROW EXECUTE FUNCTION update_updated_at();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_waitlist_entries_updated_at ON waitlist_entries")
    op.drop_table("waitlist_entries")
