"""Add business_type and agent_instructions to clients.

Revision ID: 002_business_context
Revises: 001_initial
Create Date: 2026-03-20
"""

import sqlalchemy as sa
from alembic import op

revision = "002_business_context"
down_revision = "001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "business_type",
            sa.String(100),
            nullable=False,
            server_default="generico",
            comment="Es: parrucchiere, estetista, medico, ristorante, terme, negozio",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "agent_instructions",
            sa.Text,
            nullable=True,
            comment="Istruzioni specifiche per il receptionist virtuale di questo cliente",
        ),
    )


def downgrade() -> None:
    op.drop_column("clients", "agent_instructions")
    op.drop_column("clients", "business_type")
