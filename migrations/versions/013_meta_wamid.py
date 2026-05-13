"""
Migration 013 — outbound_messages: aggiunge meta_wamid (Meta WhatsApp ID).

Sostituisce la colonna twilio_sid con meta_wamid per tracciare
i messaggi inviati via Meta Cloud API.

Strategia:
1. Aggiungi meta_wamid come nullable
2. Copia i dati da twilio_sid (se presenti) — per sicurezza, ma è OK se vuoti
3. Drop della colonna twilio_sid

In questo modo il codice che scrive meta_wamid funziona subito,
e non perdi dati storici nel passaggio.
"""

import sqlalchemy as sa
from alembic import op

revision = "013_meta_wamid"
down_revision = "012_meta_whatsapp"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Aggiungi colonna meta_wamid (WhatsApp Message ID da Meta Graph API)
    op.add_column(
        "outbound_messages",
        sa.Column(
            "meta_wamid",
            sa.String(255),
            nullable=True,
            comment="WhatsApp Message ID ritornato da Meta (wamid.xxx)",
        ),
    )

    # 2. Copia eventuali valori storici da twilio_sid a meta_wamid
    #    (non sono veri wamid ma conservano la traccia del messaggio)
    op.execute("""
        UPDATE outbound_messages
        SET meta_wamid = twilio_sid
        WHERE twilio_sid IS NOT NULL AND meta_wamid IS NULL
    """)

    # 3. Rimuovi colonna twilio_sid (legacy)
    op.drop_column("outbound_messages", "twilio_sid")

    # 4. Indice per lookup veloce per status webhooks Meta
    op.create_index(
        "ix_outbound_messages_meta_wamid",
        "outbound_messages",
        ["meta_wamid"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_outbound_messages_meta_wamid", table_name="outbound_messages")
    op.add_column(
        "outbound_messages",
        sa.Column("twilio_sid", sa.String(255), nullable=True),
    )
    # Ripristina i dati
    op.execute("""
        UPDATE outbound_messages
        SET twilio_sid = meta_wamid
        WHERE meta_wamid IS NOT NULL
    """)
    op.drop_column("outbound_messages", "meta_wamid")
