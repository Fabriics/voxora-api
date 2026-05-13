"""
Migration 016 — WhatsApp multi-mode + Sofia schedule avanzato.

Aggiunge a `clients`:
  - whatsapp_enabled          master switch (BYO attivato o Voxora-owned attivato)
  - whatsapp_mode             'coexistence' | 'owned_by_voxora'
  - whatsapp_owned_by         'client' | 'voxora'
  - whatsapp_display_name     nome visualizzato su WhatsApp
  - sofia_whatsapp_active     toggle Sofia ON/OFF (manuale)
  - sofia_whatsapp_active_hours  schedule JSONB per giorno/finestra
  - sofia_whatsapp_off_message   auto-reply per modalità owned_by_voxora
  - sofia_whatsapp_snooze_until  snooze temporaneo fino a timestamp

Aggiunge indice UNIQUE su meta_phone_number_id (previene doppia registrazione).

Compatibilità: i vecchi campi sofia_whatsapp_enabled/start/end/days e
whatsapp_number_type restano invariati (non vengono rimossi in questa migration).
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "016_whatsapp_multi_mode"
down_revision = "015_context_rules"
branch_labels = None
depends_on = None

_DEFAULT_OFF_MESSAGE = (
    "Buongiorno! La nostra assistente è momentaneamente non disponibile. "
    "Le rispondiamo appena possibile."
)


def upgrade() -> None:
    # ── WhatsApp channel master config ────────────────────────────────────────
    op.add_column(
        "clients",
        sa.Column(
            "whatsapp_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="Master switch: WhatsApp Cloud API attivato per questo tenant",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "whatsapp_mode",
            sa.String(20),
            nullable=True,
            comment="'coexistence' | 'owned_by_voxora'",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "whatsapp_owned_by",
            sa.String(20),
            nullable=True,
            comment="'client' (BYO Coexistence) | 'voxora' (numero Voxora)",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "whatsapp_display_name",
            sa.String(100),
            nullable=True,
            comment="Nome visualizzato nell'header WhatsApp Business",
        ),
    )

    # CHECK constraints
    op.create_check_constraint(
        "ck_clients_whatsapp_mode",
        "clients",
        "whatsapp_mode IN ('coexistence', 'owned_by_voxora') OR whatsapp_mode IS NULL",
    )
    op.create_check_constraint(
        "ck_clients_whatsapp_owned_by",
        "clients",
        "whatsapp_owned_by IN ('client', 'voxora') OR whatsapp_owned_by IS NULL",
    )

    # ── Sofia toggle + schedule avanzato ─────────────────────────────────────
    op.add_column(
        "clients",
        sa.Column(
            "sofia_whatsapp_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment="Toggle manuale: Sofia risponde su WhatsApp (default ON)",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "sofia_whatsapp_active_hours",
            JSONB(),
            nullable=True,
            comment=(
                "Schedule JSONB per giorno: "
                '{"monday": [{"start": "18:00", "end": "12:00", "next_day": true}], ...}'
            ),
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "sofia_whatsapp_off_message",
            sa.Text(),
            nullable=True,
            server_default=sa.text(f"'{_DEFAULT_OFF_MESSAGE}'"),
            comment="Auto-reply per modalità owned_by_voxora quando Sofia è OFF",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "sofia_whatsapp_snooze_until",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Snooze temporaneo: Sofia OFF fino a questo timestamp UTC",
        ),
    )

    # ── Indice UNIQUE su meta_phone_number_id ─────────────────────────────────
    # Previene doppia registrazione dello stesso numero Meta su tenant diversi.
    # Parziale: esclude NULL (tenant senza WhatsApp non si scontrano).
    op.create_index(
        "ix_clients_meta_phone_number_id_unique",
        "clients",
        ["meta_phone_number_id"],
        unique=True,
        postgresql_where=sa.text("meta_phone_number_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_clients_meta_phone_number_id_unique", table_name="clients")

    op.drop_column("clients", "sofia_whatsapp_snooze_until")
    op.drop_column("clients", "sofia_whatsapp_off_message")
    op.drop_column("clients", "sofia_whatsapp_active_hours")
    op.drop_column("clients", "sofia_whatsapp_active")

    op.drop_constraint("ck_clients_whatsapp_owned_by", "clients", type_="check")
    op.drop_constraint("ck_clients_whatsapp_mode", "clients", type_="check")

    op.drop_column("clients", "whatsapp_display_name")
    op.drop_column("clients", "whatsapp_owned_by")
    op.drop_column("clients", "whatsapp_mode")
    op.drop_column("clients", "whatsapp_enabled")
