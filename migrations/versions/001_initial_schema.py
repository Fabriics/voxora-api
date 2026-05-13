"""Initial schema — clients, services, reservations, bookings.

Revision ID: 001_initial
Revises: —
Create Date: 2026-03-17
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── Create application roles ──────────────────────────────────────────────
    # voxora_app  — used by the API (RLS enforced)
    # voxora_admin — used by migrations (bypasses RLS)
    #
    # Fix C4: passwords are no longer hardcoded. They MUST be supplied via
    # environment variables when applying this migration. This avoids leaking
    # credentials through source control and forces operators to set the
    # password explicitly at provisioning time.
    import os

    voxora_app_pwd = os.getenv("VOXORA_APP_DB_PASSWORD", "")
    voxora_admin_pwd = os.getenv("VOXORA_ADMIN_DB_PASSWORD", "")
    if not voxora_app_pwd or not voxora_admin_pwd:
        raise RuntimeError(
            "Migration 001 requires VOXORA_APP_DB_PASSWORD and "
            "VOXORA_ADMIN_DB_PASSWORD environment variables to be set. "
            "These are used as the LOGIN PASSWORD for the voxora_app and "
            "voxora_admin Postgres roles. Refusing to proceed with default "
            "credentials."
        )

    # Postgres role passwords are configured with literal values; they cannot
    # be parameterised. We verify the values came from env (trusted source)
    # and use dollar-quoted string literals to neutralise any quote characters.
    # Defence-in-depth: reject passwords containing dollar signs which would
    # break the dollar-quoted form.
    for label, pwd in (
        ("VOXORA_APP_DB_PASSWORD", voxora_app_pwd),
        ("VOXORA_ADMIN_DB_PASSWORD", voxora_admin_pwd),
    ):
        if "$" in pwd or "\x00" in pwd:
            raise RuntimeError(
                f"{label} contains an unsupported character ('$' or NUL). "
                "Choose a password without these characters."
            )

    op.execute(f"""
        DO $body$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'voxora_app') THEN
                CREATE ROLE voxora_app LOGIN PASSWORD $pwd${voxora_app_pwd}$pwd$;
            END IF;
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'voxora_admin') THEN
                CREATE ROLE voxora_admin LOGIN PASSWORD $pwd${voxora_admin_pwd}$pwd$;
            END IF;
        END $body$;
    """)

    # ── Extensions ────────────────────────────────────────────────────────────
    op.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")  # fuzzy text search

    # ── clients ───────────────────────────────────────────────────────────────
    op.create_table(
        "clients",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("to_number", sa.String(20), nullable=False),
        sa.Column("timezone", sa.String(50), nullable=False, server_default="Europe/Rome"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("owner_phone", sa.String(20)),
        # Feature flags
        sa.Column("feature_waitlist", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("feature_owner_approval", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("feature_reminders", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("owner_approval_timeout_hours", sa.Integer, nullable=False, server_default="2"),
        # Timestamps
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_unique_constraint("uq_clients_slug", "clients", ["slug"])
    op.create_unique_constraint("uq_clients_to_number", "clients", ["to_number"])
    op.create_index("ix_clients_to_number", "clients", ["to_number"])
    op.create_index("ix_clients_is_active", "clients", ["is_active"])

    # ── services ──────────────────────────────────────────────────────────────
    op.create_table(
        "services",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("cal_event_type_id", sa.Integer, nullable=False),
        sa.Column("duration_min", sa.Integer, nullable=False, server_default="30"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_services_tenant_id", "services", ["tenant_id"])
    op.create_index("ix_services_slug", "services", ["tenant_id", "slug"])

    # RLS for services
    op.execute("ALTER TABLE services ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE services FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON services
        USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON services TO voxora_app")
    op.execute("GRANT ALL ON services TO voxora_admin")

    # ── reservations ──────────────────────────────────────────────────────────
    op.create_table(
        "reservations",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("service_id", UUID(as_uuid=True), sa.ForeignKey("services.id"), nullable=False),
        sa.Column("reservation_uid", sa.String(255), nullable=False),
        sa.Column("start_iso_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_iso_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.String(255)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(50), nullable=False, server_default="active"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_unique_constraint("uq_reservations_uid", "reservations", ["reservation_uid"])
    op.create_index("ix_reservations_tenant_id", "reservations", ["tenant_id"])
    op.create_index("ix_reservations_session_id", "reservations", ["session_id"])
    op.create_index("ix_reservations_status", "reservations", ["status", "expires_at"])

    op.execute("ALTER TABLE reservations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE reservations FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON reservations
        USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON reservations TO voxora_app")
    op.execute("GRANT ALL ON reservations TO voxora_admin")

    # ── bookings ──────────────────────────────────────────────────────────────
    op.create_table(
        "bookings",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("service_id", UUID(as_uuid=True), sa.ForeignKey("services.id"), nullable=False),
        sa.Column("status", sa.String(50), nullable=False, server_default="confirmed"),
        sa.Column("external_booking_uid", sa.String(255)),
        sa.Column("idempotency_key", sa.String(255)),
        sa.Column("start_iso_utc", sa.DateTime(timezone=True)),
        sa.Column("end_iso_utc", sa.DateTime(timezone=True)),
        # Patient (minimal PII)
        sa.Column("patient_name", sa.String(255)),
        sa.Column("patient_phone", sa.String(20)),
        sa.Column("patient_notes", sa.Text),
        # Channel
        sa.Column("channel", sa.String(50), nullable=False, server_default="retell"),
        sa.Column("session_id", sa.String(255)),
        # Owner approval
        sa.Column("owner_approval_status", sa.String(50)),
        sa.Column("owner_approval_token", sa.String(255)),
        sa.Column("owner_approval_expires_at_utc", sa.DateTime(timezone=True)),
        sa.Column("owner_notified_at_utc", sa.DateTime(timezone=True)),
        sa.Column("rejection_reason", sa.Text),
        # Notifications
        sa.Column("reminder_sent_at", sa.DateTime(timezone=True)),
        sa.Column("feedback_sent_at", sa.DateTime(timezone=True)),
        # Timestamps
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_unique_constraint("uq_bookings_external_uid", "bookings", ["external_booking_uid"])
    op.create_unique_constraint("uq_bookings_idempotency", "bookings", ["idempotency_key"])
    op.create_index("ix_bookings_tenant_id", "bookings", ["tenant_id"])
    op.create_index("ix_bookings_status", "bookings", ["tenant_id", "status"])
    op.create_index("ix_bookings_start", "bookings", ["tenant_id", "start_iso_utc"])
    op.create_index(
        "ix_bookings_reminder", "bookings", ["reminder_sent_at", "status", "start_iso_utc"]
    )
    op.create_index("ix_bookings_approval_token", "bookings", ["owner_approval_token"])

    op.execute("ALTER TABLE bookings ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE bookings FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON bookings
        USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON bookings TO voxora_app")
    op.execute("GRANT ALL ON bookings TO voxora_admin")

    # clients has no RLS (used for tenant resolution, pre-auth)
    op.execute("GRANT SELECT ON clients TO voxora_app")
    op.execute("GRANT ALL ON clients TO voxora_admin")

    # ── updated_at trigger ────────────────────────────────────────────────────
    op.execute("""
        CREATE OR REPLACE FUNCTION update_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    for table in ("clients", "services", "reservations", "bookings"):
        op.execute(f"""
            CREATE TRIGGER trg_{table}_updated_at
            BEFORE UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION update_updated_at();
        """)


def downgrade() -> None:
    for table in ("bookings", "reservations", "services", "clients"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_updated_at ON {table}")
    op.execute("DROP FUNCTION IF EXISTS update_updated_at()")
    op.drop_table("bookings")
    op.drop_table("reservations")
    op.drop_table("services")
    op.drop_table("clients")
    op.execute("DROP EXTENSION IF EXISTS pg_trgm")
    op.execute("DROP EXTENSION IF EXISTS pgcrypto")
    op.execute('DROP EXTENSION IF EXISTS "uuid-ossp"')
