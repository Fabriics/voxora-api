"""
Migration 017 — whatsapp_messages: log conversazionale per il pannello admin.

Tabella separata da outbound_messages (che serve alla coda reminder/feedback).
Questa tabella persiste TUTTI i messaggi WhatsApp (inbound + outbound) per
ogni tenant, per consentire la cronologia completa nel pannello admin.

Colonne:
  direction       — 'inbound' | 'outbound'
  sent_by         — 'patient' | 'sofia' | 'human' (coexistence: risposta umana)
  meta_message_id — wamid Meta; UNIQUE parziale per dedup (nullable: outbound
                    non ha sempre un wamid restituito)
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "017_whatsapp_messages_log"
down_revision = "016_whatsapp_multi_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_messages",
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
        sa.Column("direction", sa.String(10), nullable=False, comment="'inbound' | 'outbound'"),
        sa.Column("from_number", sa.String(30), nullable=False),
        sa.Column("to_number", sa.String(30), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column(
            "sent_by", sa.String(20), nullable=False, comment="'patient' | 'sofia' | 'human'"
        ),
        sa.Column(
            "meta_message_id",
            sa.String(100),
            nullable=True,
            comment="Meta wamid — nullable for outbound where wamid may be absent",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "direction IN ('inbound', 'outbound')",
            name="ck_whatsapp_messages_direction",
        ),
        sa.CheckConstraint(
            "sent_by IN ('patient', 'sofia', 'human')",
            name="ck_whatsapp_messages_sent_by",
        ),
    )

    # Composite index: tenant conversations ordered by time (DESC for pagination)
    op.create_index(
        "ix_whatsapp_messages_tenant_created",
        "whatsapp_messages",
        ["tenant_id", sa.text("created_at DESC")],
    )

    # Unique partial index on meta_message_id for dedup
    op.create_index(
        "ix_whatsapp_messages_meta_id_unique",
        "whatsapp_messages",
        ["meta_message_id"],
        unique=True,
        postgresql_where=sa.text("meta_message_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_whatsapp_messages_meta_id_unique", table_name="whatsapp_messages")
    op.drop_index("ix_whatsapp_messages_tenant_created", table_name="whatsapp_messages")
    op.drop_table("whatsapp_messages")
