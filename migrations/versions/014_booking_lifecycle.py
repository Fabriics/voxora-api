"""
Migration 014 — booking lifecycle tracking columns per features A e B.

Aggiunge:
- reminder_confirmed_at: quando il paziente risponde "1" al reminder
- feedback_score: valutazione 1-5 dal paziente
- feedback_received_at: quando il paziente ha risposto al feedback
- cancelled_at: timestamp cancellazione
- cancellation_reason: testo motivazione

Queste colonne erano solo nel codice ma non nel DB,
quindi le query update fallivano silenziosamente o crashavano.
"""

import sqlalchemy as sa
from alembic import op

revision = "014_booking_lifecycle"
down_revision = "013_meta_wamid"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Reminder confirmation tracking
    op.add_column(
        "bookings",
        sa.Column(
            "reminder_confirmed_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp quando paziente ha risposto 1 al reminder",
        ),
    )

    # Feedback score (1-5 stelle)
    op.add_column(
        "bookings",
        sa.Column(
            "feedback_score",
            sa.SmallInteger(),
            nullable=True,
            comment="Valutazione paziente 1-5 post-visita",
        ),
    )
    op.add_column(
        "bookings",
        sa.Column(
            "feedback_received_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp quando paziente ha risposto al feedback",
        ),
    )

    # Cancellation tracking
    op.add_column(
        "bookings",
        sa.Column(
            "cancelled_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp cancellazione booking",
        ),
    )
    op.add_column(
        "bookings",
        sa.Column(
            "cancellation_reason",
            sa.String(500),
            nullable=True,
            comment="Motivo cancellazione (testo libero)",
        ),
    )

    # Indice per query analytics (dashboard)
    op.create_index(
        "ix_bookings_feedback_score",
        "bookings",
        ["tenant_id", "feedback_score"],
        unique=False,
    )

    # Tenant feature flag + google_review_url
    op.add_column(
        "clients",
        sa.Column(
            "feature_feedback",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="Se true, il worker feedback_dispatch invia richieste post-visita",
        ),
    )
    op.add_column(
        "clients",
        sa.Column(
            "google_review_url",
            sa.String(500),
            nullable=True,
            comment="URL recensione Google da includere nel messaggio feedback",
        ),
    )


def downgrade() -> None:
    op.drop_column("clients", "google_review_url")
    op.drop_column("clients", "feature_feedback")
    op.drop_index("ix_bookings_feedback_score", table_name="bookings")
    op.drop_column("bookings", "cancellation_reason")
    op.drop_column("bookings", "cancelled_at")
    op.drop_column("bookings", "feedback_received_at")
    op.drop_column("bookings", "feedback_score")
    op.drop_column("bookings", "reminder_confirmed_at")
