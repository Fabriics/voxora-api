"""
SQLAlchemy 2.0 ORM models.

All tenant-scoped tables have Row-Level Security enabled in PostgreSQL.
The `tenant_id` column is present on every table and enforced at DB level.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, func, text, SmallInteger
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


# ── Mixins ────────────────────────────────────────────────────────────────────

class TimestampMixin:
    """Adds created_at and updated_at to any model."""
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ── Tenant models ─────────────────────────────────────────────────────────────

class Client(TimestampMixin, Base):
    """
    Tenant record. One row per customer (clinic, salon, etc.).
    `to_number` is the primary tenant key — the E.164 number patients call.
    """
    __tablename__ = "clients"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    to_number: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    timezone: Mapped[str] = mapped_column(String(50), nullable=False, default="Europe/Rome")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Owner contact for approval notifications
    owner_phone: Mapped[str | None] = mapped_column(String(20))

    # Telephony / voice
    sip_trunk_uri: Mapped[str | None] = mapped_column(String(255), nullable=True)
    voice_number_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    retell_phone_number: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # Meta WhatsApp Cloud API
    meta_phone_number_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    meta_waba_id: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # WhatsApp channel config — legacy fields (pre-016)
    whatsapp_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    whatsapp_number_type: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # WhatsApp multi-mode (migration 016)
    whatsapp_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    whatsapp_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    whatsapp_owned_by: Mapped[str | None] = mapped_column(String(20), nullable=True)
    whatsapp_display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # Business context
    business_type: Mapped[str] = mapped_column(String(100), default="generico", nullable=False)
    opening_hours: Mapped[str | None] = mapped_column(Text, nullable=True)
    agent_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_rules: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    feature_patient_recognition: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    greeting_template: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Feature flags
    feature_waitlist: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    feature_owner_approval: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    feature_reminders: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    feature_feedback: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    google_review_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    owner_approval_timeout_hours: Mapped[int] = mapped_column(Integer, default=2, nullable=False)

    # Sofia schedule — voice channel
    sofia_voice_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sofia_voice_start: Mapped[str | None] = mapped_column(String(5), nullable=True)
    sofia_voice_end: Mapped[str | None] = mapped_column(String(5), nullable=True)
    sofia_voice_days: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Sofia schedule — WhatsApp channel (legacy semplice, pre-016)
    sofia_whatsapp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sofia_whatsapp_start: Mapped[str | None] = mapped_column(String(5), nullable=True)
    sofia_whatsapp_end: Mapped[str | None] = mapped_column(String(5), nullable=True)
    sofia_whatsapp_days: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Sofia WhatsApp multi-mode toggle + schedule avanzato (migration 016)
    sofia_whatsapp_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    sofia_whatsapp_active_hours: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    sofia_whatsapp_off_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    sofia_whatsapp_snooze_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    services: Mapped[list[Service]] = relationship(
        "Service", back_populates="tenant", lazy="select"
    )


class Service(TimestampMixin, Base):
    """
    A bookable service offered by a tenant (e.g. "Visita Generica", "ECG").

    History: originally mapped 1:1 to a Cal.com event type. After F1 (2026-05-04)
    Cal.com was decommissioned in favour of the internal scheduler. The
    cal_event_type_id column is preserved with a default of 0 to avoid a
    breaking migration; a future migration will drop it.
    """
    __tablename__ = "services"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    # F1: legacy column kept NOT NULL until a future migration drops it. New
    # rows default to 0 because Cal.com is no longer used.
    cal_event_type_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_min: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Relationships
    tenant: Mapped[Client] = relationship("Client", back_populates="services")


# ── Booking models ────────────────────────────────────────────────────────────

class Reservation(TimestampMixin, Base):
    """
    Temporary slot hold, created during scenario C (reserve_slot).
    Expires after ~15 minutes. Upgraded to a Booking after confirm.
    """
    __tablename__ = "reservations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False, index=True
    )
    service_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("services.id"), nullable=False
    )
    reservation_uid: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    start_iso_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_iso_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(255))     # Retell call_id
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active")
    # status values: active | used | expired


class Booking(TimestampMixin, Base):
    """
    Confirmed booking. Created during scenario D (create_booking).
    RLS enabled: tenant_id = current_setting('app.tenant_id')
    """
    __tablename__ = "bookings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False, index=True
    )
    service_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("services.id"), nullable=False
    )

    # Booking state
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="confirmed")
    # status values: reserved | confirmed | cancelled | no_show | completed

    # External references
    external_booking_uid: Mapped[str | None] = mapped_column(String(255), unique=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), unique=True)

    # Slot
    start_iso_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_iso_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Patient (minimal PII — GDPR minimization principle)
    patient_name: Mapped[str | None] = mapped_column(String(255))
    patient_phone: Mapped[str | None] = mapped_column(String(20))   # E.164, never logged
    patient_notes: Mapped[str | None] = mapped_column(Text)

    # Channel tracking
    channel: Mapped[str] = mapped_column(String(50), nullable=False, default="retell")
    # channel values: retell | voiceflow | whatsapp | manual
    session_id: Mapped[str | None] = mapped_column(String(255))

    # Owner approval (feature-gated)
    owner_approval_status: Mapped[str | None] = mapped_column(String(50))
    owner_approval_token: Mapped[str | None] = mapped_column(String(255))
    owner_approval_expires_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_notified_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason: Mapped[str | None] = mapped_column(Text)

    # Notification tracking
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    feedback_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Bidirectional reminder — patient replied to reminder
    reminder_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Feedback score (1-5) and when patient replied
    feedback_score: Mapped[int | None] = mapped_column(SmallInteger)
    feedback_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Cancellation tracking
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(String(500))

class WaitlistEntry(Base):
    """Patient waiting for a slot to become available."""
    __tablename__ = "waitlist_entries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                           server_default=text("gen_random_uuid()"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),
                                                  ForeignKey("clients.id"), nullable=False)
    service_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),
                                                   ForeignKey("services.id"), nullable=False)
    patient_name: Mapped[str] = mapped_column(String(255), nullable=False)
    patient_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    requested_date_from: Mapped[date] = mapped_column(Date, nullable=False)
    requested_date_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default="waiting")
    notified_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    offer_slot_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    offer_expires_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmation_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    booking_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True),
                                                          ForeignKey("bookings.id"), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    expires_at: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                  server_default=text("now()"), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                  server_default=text("now()"), nullable=False)


# ── WhatsApp conversation log (migration 017) ─────────────────────────────────

class WhatsAppMessage(Base):
    """
    Persistent log of all WhatsApp messages (inbound + outbound) per tenant.
    Used by the admin panel to display conversation history.

    Distinct from outbound_messages (which is the scheduled delivery queue for
    reminders and feedback messages).
    """
    __tablename__ = "whatsapp_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    from_number: Mapped[str] = mapped_column(String(30), nullable=False)
    to_number: Mapped[str] = mapped_column(String(30), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    sent_by: Mapped[str] = mapped_column(String(20), nullable=False)
    meta_message_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


# ── Admin operational tasks (migration 018) ───────────────────────────────────

class AdminTask(Base):
    """
    Operational TODO items created by the system for the admin team.

    Created automatically on intake approval when the client chose a
    WhatsApp channel:
      - wa_send_signup    → BYO: send Embedded Signup link to client
      - wa_acquire_number → Owned: purchase MessageNet number + Meta registration

    status lifecycle: pending → in_progress → done | cancelled
    """
    __tablename__ = "admin_tasks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False
    )
    task_type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="pending"
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    assigned_to: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
