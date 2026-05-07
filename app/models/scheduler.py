from __future__ import annotations
import sqlalchemy as sa
"""
SQLAlchemy models for the internal scheduler.

Mirrors migration 011_internal_scheduler.
"""

import uuid
from datetime import datetime, time, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, SmallInteger, String, Text, Time, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.tenant import Base


class TenantSchedule(Base):
    """Weekly recurring availability for a tenant.

    One row = one time window on one day of week.
    Multiple rows can exist for the same day (e.g. morning + afternoon).
    """
    __tablename__ = "tenant_schedules"
    __table_args__ = (
        # Allow multiple windows per day (e.g. morning + afternoon) but prevent exact duplicates
        sa.UniqueConstraint("tenant_id", "day_of_week", "start_time", "end_time",
                           name="uq_tenant_schedule_slot"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    day_of_week: Mapped[int] = mapped_column(
        SmallInteger(), nullable=False,
        comment="0=Monday … 6=Sunday"
    )
    start_time: Mapped[time] = mapped_column(Time(), nullable=False)
    end_time:   Mapped[time] = mapped_column(Time(), nullable=False)
    is_active:  Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class BlockedSlot(Base):
    """One-off blocked time: manual override, Google Calendar event, lunch, etc."""
    __tablename__ = "blocked_slots"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    start_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_utc:   Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="manual",
        comment="manual | google | outlook | ical"
    )
    external_id: Mapped[str | None] = mapped_column(
        Text(), nullable=True,
        comment="Google event ID or iCal UID for dedup"
    )
    title: Mapped[str | None] = mapped_column(Text(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class CalendarIntegration(Base):
    """OAuth credentials for Google Calendar / Outlook per tenant."""
    __tablename__ = "calendar_integrations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "provider", name="uq_cal_integration_tenant_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False,
        comment="google | microsoft"
    )
    access_token:  Mapped[str | None] = mapped_column(Text(), nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(Text(), nullable=True)
    token_expiry:  Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    calendar_id:   Mapped[str | None] = mapped_column(
        Text(), nullable=True,
        comment="Google calendar ID or Outlook calendar ID"
    )
    is_active:    Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at:   Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
