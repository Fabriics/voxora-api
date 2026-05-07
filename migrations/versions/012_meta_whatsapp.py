"""
Migration 012 — Meta WhatsApp Cloud API fields.

Aggiunge ai tenant i campi necessari per Meta Cloud API:
  - meta_phone_number_id: Phone Number ID Meta (identifica il numero nel webhook inbound)
  - meta_waba_id: WhatsApp Business Account ID
  
I token (access_token) NON vengono salvati in DB — vanno in Azure Key Vault
con key: wa-token-{slug}

Rimuove:
  - twilio_whatsapp_from (non più necessario)
"""

from alembic import op
import sqlalchemy as sa

revision = "012_meta_whatsapp"
down_revision = "011_internal_scheduler"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Aggiungi campi Meta
    op.add_column("clients", sa.Column(
        "meta_phone_number_id", sa.String(50), nullable=True
    ))
    op.add_column("clients", sa.Column(
        "meta_waba_id", sa.String(50), nullable=True
    ))
    # Indice per lookup veloce nel webhook inbound
    op.create_index(
        "ix_clients_meta_phone_number_id",
        "clients",
        ["meta_phone_number_id"],
        unique=False,
    )
    # Rimuovi campo Twilio
    op.drop_column("clients", "twilio_whatsapp_from")


def downgrade() -> None:
    op.drop_index("ix_clients_meta_phone_number_id", table_name="clients")
    op.drop_column("clients", "meta_phone_number_id")
    op.drop_column("clients", "meta_waba_id")
    op.add_column("clients", sa.Column(
        "twilio_whatsapp_from", sa.String(30), nullable=True
    ))
