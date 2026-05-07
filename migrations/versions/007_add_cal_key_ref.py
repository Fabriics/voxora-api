"""007_add_cal_key_ref — Add cal_key_ref to clients table.

cal_key_ref is used to look up the per-tenant Cal.com API key
from Key Vault at runtime: "cal-key-{cal_key_ref}".

Revision ID: 007_add_cal_key_ref
Revises: 006_seed_demo
"""
from alembic import op
from sqlalchemy import text
import sqlalchemy as sa

revision = "007_add_cal_key_ref"
down_revision = "006_seed_demo"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add cal_key_ref column
    op.add_column(
        "clients",
        sa.Column("cal_key_ref", sa.String(100), nullable=True)
    )

    # Set default value for demo tenant
    op.execute(text("""
        UPDATE clients
        SET cal_key_ref = 'CLIENT0'
        WHERE id = 'a0000000-0000-0000-0000-000000000001'
    """))


def downgrade() -> None:
    op.drop_column("clients", "cal_key_ref")
