"""
Migration 018 — admin_tasks: coda TODO operativi post-intake.

Creata quando viene approvato un intake con canali WhatsApp:
  - 'wa_send_signup'    → BYO: inviare link Embedded Signup al cliente
  - 'wa_acquire_number' → Owned: acquistare numero MessageNet + registrare su Meta

Utilizzata anche per future task operative (es. revisione account, scadenze).
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "018_admin_tasks"
down_revision = "017_whatsapp_messages_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_tasks",
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_type",
            sa.String(50),
            nullable=False,
            comment="'wa_acquire_number' | 'wa_send_signup' | ...",
        ),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            server_default="pending",
            comment="'pending' | 'in_progress' | 'done' | 'cancelled'",
        ),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("assigned_to", sa.String(50), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending','in_progress','done','cancelled')",
            name="ck_admin_tasks_status",
        ),
    )

    # Composite index: tenant task list (most common query)
    op.create_index(
        "ix_admin_tasks_tenant_status",
        "admin_tasks",
        ["tenant_id", "status"],
    )

    # Index for global pending queue ordered by creation time
    op.create_index(
        "ix_admin_tasks_status_created",
        "admin_tasks",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_admin_tasks_status_created", table_name="admin_tasks")
    op.drop_index("ix_admin_tasks_tenant_status", table_name="admin_tasks")
    op.drop_table("admin_tasks")
