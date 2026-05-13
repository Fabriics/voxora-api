"""Add per-channel schedule, number config, and automation fields.

Sostituisce il modello voice_after_hours_only con un sistema per-canale
con finestre orarie arbitrarie (incluso cross-midnight) e configurazione
del numero per ogni canale.

Revision ID: 009_channels_schedule
Revises: 008_admin_intakes
Create Date: 2026-04-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "009_channels_schedule"
down_revision = "008_admin_intakes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── Canale VOCE ────────────────────────────────────────────────────────
    # Master switch
    op.add_column(
        "clients",
        sa.Column(
            "sofia_voice_enabled",
            sa.Boolean,
            server_default="true",
            comment="True se Sofia gestisce le chiamate in entrata",
        ),
    )

    # Finestra oraria in cui Sofia è attiva per la voce
    # Formato HH:MM. Cross-midnight supportato: start>end (es. 18:00-09:00)
    # 00:00 / 23:59 = sempre attiva
    op.add_column(
        "clients",
        sa.Column(
            "sofia_voice_start",
            sa.String(5),
            server_default="00:00",
            comment="Ora inizio attività Sofia per voce (HH:MM)",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "sofia_voice_end",
            sa.String(5),
            server_default="23:59",
            comment="Ora fine attività Sofia per voce (HH:MM, può superare mezzanotte)",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "sofia_voice_days",
            sa.String(20),
            server_default="everyday",
            comment="Giorni attività: everyday | mon-fri | mon-sat | weekends",
        ),
    )

    # Tipo di numero vocale
    # client_forwarding: il cliente ha il suo numero e imposta inoltro condizionale
    #                    verso un numero Retell al di fuori dell'orario umano
    # retell_owned: Retell acquista un numero nuovo da dare al cliente
    op.add_column(
        "clients",
        sa.Column(
            "voice_number_type",
            sa.String(30),
            server_default="client_forwarding",
            comment="client_forwarding | retell_owned",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "retell_phone_number",
            sa.String(20),
            comment="Numero E.164 su Retell (sia cliente-forward che retell-owned)",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "retell_agent_id",
            sa.String(100),
            comment="Agent ID su Retell — creato automaticamente all'onboarding",
        ),
    )

    # ── Canale WHATSAPP ────────────────────────────────────────────────────
    op.add_column(
        "clients",
        sa.Column(
            "sofia_whatsapp_enabled",
            sa.Boolean,
            server_default="false",
            comment="True se Sofia gestisce i messaggi WhatsApp",
        ),
    )
    op.add_column(
        "clients", sa.Column("sofia_whatsapp_start", sa.String(5), server_default="00:00")
    )
    op.add_column("clients", sa.Column("sofia_whatsapp_end", sa.String(5), server_default="23:59"))
    op.add_column(
        "clients", sa.Column("sofia_whatsapp_days", sa.String(20), server_default="everyday")
    )

    # Numero WA effettivo su cui arrivano i messaggi (= To nel webhook Twilio)
    # Identifica il tenant nei messaggi in entrata
    op.add_column(
        "clients",
        sa.Column(
            "whatsapp_number", sa.String(20), comment="E.164 del numero WA usato (cliente o Voxora)"
        ),
    )

    # client_wa_business: cliente porta il suo WA Business (richiede Meta approval)
    # voxora_dedicated:   Voxora acquista un numero Twilio dedicato per questo cliente
    op.add_column(
        "clients",
        sa.Column(
            "whatsapp_number_type",
            sa.String(30),
            server_default="voxora_dedicated",
            comment="client_wa_business | voxora_dedicated",
        ),
    )

    # ── Voiceflow (conversazioni WA libere) ────────────────────────────────
    # key_ref punta al nome del secret in KV: vf-api-key (globale, non per-tenant)
    op.add_column(
        "clients",
        sa.Column(
            "voiceflow_key_ref",
            sa.String(100),
            comment="Nome secret KV per Voiceflow Dialog Manager API key",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "voiceflow_project_id",
            sa.String(100),
            comment="Voiceflow project ID per le chiamate Runtime API",
        ),
    )

    # ── Indici ─────────────────────────────────────────────────────────────
    op.create_index("ix_clients_whatsapp_number", "clients", ["whatsapp_number"])
    op.create_index("ix_clients_retell_phone", "clients", ["retell_phone_number"])


def downgrade() -> None:
    op.drop_index("ix_clients_whatsapp_number", "clients")
    op.drop_index("ix_clients_retell_phone", "clients")
    for col in [
        "sofia_voice_enabled",
        "sofia_voice_start",
        "sofia_voice_end",
        "sofia_voice_days",
        "voice_number_type",
        "retell_phone_number",
        "retell_agent_id",
        "sofia_whatsapp_enabled",
        "sofia_whatsapp_start",
        "sofia_whatsapp_end",
        "sofia_whatsapp_days",
        "whatsapp_number",
        "whatsapp_number_type",
        "voiceflow_key_ref",
        "voiceflow_project_id",
    ]:
        op.drop_column("clients", col)
