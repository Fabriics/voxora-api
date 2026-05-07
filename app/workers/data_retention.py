"""
Data retention worker — GDPR Art. 5(1)(e) compliance.

Policy:
- Bookings older than 2 years: patient PII anonymised (name → hash, phone → hash)
- Reservations older than 7 days: deleted (they are temporary slot holds)
- Waitlist entries older than 1 year: deleted
- Idempotency keys: handled by cleanup_idempotency (existing Z scenario)

This worker runs daily at 03:00 Europe/Rome (low traffic window).

GDPR references:
- Art. 5(1)(e): storage limitation — kept no longer than necessary
- Art. 25: data protection by design — anonymisation preferred over deletion
  for bookings (audit trail needed) but patient identity stripped

Design:
- Anonymisation instead of deletion for bookings: preserves business
  analytics (slot usage, booking rates) while removing PII
- Hash format: SHA-256 first 12 chars prefixed — e.g. "anon_a3f8b2c1d9e4"
  Irreversible but consistent (same input → same hash, for deduplication)
- All operations are idempotent — safe to re-run if interrupted
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session

logger = get_logger(__name__)

# ── Retention thresholds ──────────────────────────────────────────────────────
BOOKING_PII_ANONYMISE_AFTER_DAYS = 730   # 2 years — anonymise patient PII
RESERVATION_DELETE_AFTER_DAYS = 7        # 7 days — temp slot holds
WAITLIST_DELETE_AFTER_DAYS = 365         # 1 year — waitlist entries


def _anonymise(value: str, prefix: str = "anon") -> str:
    """
    One-way irreversible anonymisation.
    Consistent: same input always produces same output (for dedup).
    Format: "anon_<first 12 hex chars of SHA-256>"
    """
    if not value or value.startswith("anon_"):
        return value  # Already anonymised — idempotent
    digest = hashlib.sha256(value.encode()).hexdigest()[:12]
    return f"{prefix}_{digest}"


async def run_data_retention() -> None:
    """
    Main retention job. Called by arq CRON daily at 03:00.
    Processes all tenants in a single pass.
    """
    now = datetime.now(timezone.utc)
    stats = {
        "bookings_anonymised": 0,
        "reservations_deleted": 0,
        "waitlist_deleted": 0,
    }

    logger.info("data_retention_started", run_at=now.isoformat())

    try:
        # ── 1. Anonymise PII in old bookings ─────────────────────────────────
        cutoff_bookings = now - timedelta(days=BOOKING_PII_ANONYMISE_AFTER_DAYS)

        async with get_session() as session:
            from app.models.tenant import Booking

            result = await session.execute(
                select(Booking).where(
                    Booking.created_at < cutoff_bookings,
                    # Only process if not already anonymised
                    ~Booking.patient_name.startswith("anon_"),
                )
            )
            old_bookings = result.scalars().all()

            for booking in old_bookings:
                booking.patient_name = _anonymise(booking.patient_name or "")
                booking.patient_phone = _anonymise(booking.patient_phone or "")
                # Notes may contain PII — clear entirely
                booking.patient_notes = None
                booking.updated_at = now
                stats["bookings_anonymised"] += 1

        logger.info(
            "data_retention_bookings_anonymised",
            count=stats["bookings_anonymised"],
            cutoff=cutoff_bookings.isoformat(),
        )

        # ── 2. Delete old reservations ────────────────────────────────────────
        cutoff_reservations = now - timedelta(days=RESERVATION_DELETE_AFTER_DAYS)

        async with get_session() as session:
            from app.models.tenant import Reservation

            result = await session.execute(
                delete(Reservation).where(
                    Reservation.created_at < cutoff_reservations
                ).returning(Reservation.id)
            )
            stats["reservations_deleted"] = len(result.all())

        logger.info(
            "data_retention_reservations_deleted",
            count=stats["reservations_deleted"],
            cutoff=cutoff_reservations.isoformat(),
        )

        # ── 3. Delete old waitlist entries ────────────────────────────────────
        cutoff_waitlist = now - timedelta(days=WAITLIST_DELETE_AFTER_DAYS)

        async with get_session() as session:
            from app.models.tenant import WaitlistEntry

            result = await session.execute(
                delete(WaitlistEntry).where(
                    WaitlistEntry.created_at < cutoff_waitlist
                ).returning(WaitlistEntry.id)
            )
            stats["waitlist_deleted"] = len(result.all())

        logger.info(
            "data_retention_waitlist_deleted",
            count=stats["waitlist_deleted"],
            cutoff=cutoff_waitlist.isoformat(),
        )

    except Exception as exc:
        logger.error("data_retention_failed", error=repr(exc))
        raise

    logger.info(
        "data_retention_completed",
        bookings_anonymised=stats["bookings_anonymised"],
        reservations_deleted=stats["reservations_deleted"],
        waitlist_deleted=stats["waitlist_deleted"],
    )
