"""Add greeting_template to clients.

Revision ID: 010_greeting_template
Revises: 009_channels_schedule
"""

import sqlalchemy as sa
from alembic import op

revision = "010_greeting_template"
down_revision = "009_channels_schedule"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "clients",
        sa.Column(
            "greeting_template",
            sa.Text,
            nullable=True,
            comment="Testo saluto custom. Usa {saluto} per buongiorno/sera e {nome} per il nome studio.",
        ),
    )


def downgrade():
    op.drop_column("clients", "greeting_template")
