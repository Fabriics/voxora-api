"""
Migration 015 — context_rules strutturati per tenant.

Aggiunge clients.context_rules: JSONB con regole operative strutturate.

Struttura attesa:
{
  "vincoli_servizio": [
    {"servizio": "tatuaggio-grande", "regola": "richiede appuntamento di prova"}
  ],
  "note_operative": [
    "Il dottor Rossi il giovedi non visita",
    "Per i pazienti nuovi chiedi sempre se hanno impegnativa SSN"
  ],
  "faq": [
    {"domanda": "Accettate pagamenti con bancomat?", "risposta": "Si, POS disponibile"},
    {"domanda": "Dove parcheggiare?", "risposta": "Parcheggio libero in via Roma 12"}
  ]
}

Distinto da agent_instructions (testo libero): context_rules e strutturato
e permette all admin panel di editare singole voci.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "015_context_rules"
down_revision = "014_booking_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "context_rules",
            JSONB(),
            nullable=True,
            comment="Regole operative strutturate del tenant (vincoli, note, FAQ)",
        ),
    )
    # Feature flag per attivare il lookup paziente ricorrente
    op.add_column(
        "clients",
        sa.Column(
            "feature_patient_recognition",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment="Riconoscimento pazienti ricorrenti via telefono",
        ),
    )


def downgrade() -> None:
    op.drop_column("clients", "feature_patient_recognition")
    op.drop_column("clients", "context_rules")
