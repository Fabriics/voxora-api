"""006_seed_demo — Insert demo tenant and service (idempotent).

Only inserts if the record does not already exist.
Safe to run multiple times.

Revision ID: 006_seed_demo
Revises: 005_telephony
"""

from alembic import op
from sqlalchemy import text

revision = "006_seed_demo"
down_revision = "005_telephony"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Insert demo tenant — only fields that exist in the schema (001-005)
    op.execute(
        text("""
        INSERT INTO clients (
            id, name, slug, to_number, timezone, is_active,
            owner_phone, business_type, feature_reminders,
            feature_waitlist, feature_owner_approval,
            created_at, updated_at
        ) VALUES (
            'a0000000-0000-0000-0000-000000000001',
            'Demo Cliente',
            'demo-cliente',
            '+393383085837',
            'Europe/Rome',
            true,
            '+393383085837',
            'generico',
            true,
            true,
            true,
            NOW(),
            NOW()
        ) ON CONFLICT (id) DO NOTHING
    """)
    )

    op.execute(
        text("""
        INSERT INTO services (
            id, tenant_id, name, slug,
            cal_event_type_id, duration_min,
            is_active, created_at, updated_at
        ) VALUES (
            'b0000000-0000-0000-0000-000000000001',
            'a0000000-0000-0000-0000-000000000001',
            'Visita Demo',
            'visita-demo',
            4753202,
            35,
            true,
            NOW(),
            NOW()
        ) ON CONFLICT (id) DO NOTHING
    """)
    )


def downgrade() -> None:
    op.execute(text("DELETE FROM services WHERE id = 'b0000000-0000-0000-0000-000000000001'"))
    op.execute(text("DELETE FROM clients WHERE id = 'a0000000-0000-0000-0000-000000000001'"))
