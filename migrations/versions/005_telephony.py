"""Add twilio_whatsapp_from and sip_trunk_uri to clients.

Revision ID: 005_telephony
Revises: 004_multiservice_hours
Create Date: 2026-03-20
"""

import sqlalchemy as sa
from alembic import op

revision = "005_telephony"
down_revision = "004_multiservice_hours"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "twilio_whatsapp_from",
            sa.String(30),
            nullable=True,
            comment="WhatsApp sender number for this tenant. NULL = use platform default from env.",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "sip_trunk_uri",
            sa.String(255),
            nullable=True,
            comment="SIP URI if client uses own phone number routed via SIP to Retell.",
        ),
    )


def downgrade() -> None:
    op.drop_column("clients", "sip_trunk_uri")
    op.drop_column("clients", "twilio_whatsapp_from")
