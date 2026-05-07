"""
Auto-cancel worker — replaces Make scenario H.

Finds bookings pending owner approval that have exceeded the timeout
and either auto-confirms or auto-cancels them based on tenant config.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, update

from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking, Client

logger = get_logger(__name__)


async def run_auto_cancel() -> None:
    """
    Process expired owner approval requests.
    Runs every 15 minutes via CRON.

    Default behavior: auto-confirm if owner doesn't respond within timeout_hours.
    This can be configured per-tenant in a future version.
    """
    now = datetime.now(timezone.utc)

    async with get_session() as session:
        stmt = (
            select(Booking, Client)
            .join(Client, Booking.tenant_id == Client.id)
            .where(Booking.owner_approval_status == "pending")
            .where(Booking.owner_approval_expires_at_utc <= now)
            .where(Client.feature_owner_approval.is_(True))
        )
        results = await session.execute(stmt)
        rows = results.all()

    logger.info("auto_cancel_check", expired_count=len(rows))

    for booking, tenant in rows:
        # Policy: auto-cancel on timeout (safer default for medical practices).
        # Rationale: if the owner doesn't respond, we should NOT silently confirm
        # a medical appointment. The patient will be notified to call back.
        async with get_session(tenant_id=tenant.id) as session:
            await session.execute(
                update(Booking)
                .where(Booking.id == booking.id)
                .values(
                    status="cancelled",
                    owner_approval_status="auto_cancelled",
                    owner_approval_token=None,
                    rejection_reason="Nessuna risposta dal titolare entro il tempo limite",
                )
            )
        logger.info(
            "booking_auto_cancelled",
            booking_id=str(booking.id),
            tenant_id=str(tenant.id),
        )

        # Notify patient that booking was not confirmed
        from app.workers.registry import enqueue_job
        await enqueue_job(
            "send_booking_rejection",
            booking_id=str(booking.id),
            reason="Lo studio non ha potuto confermare l'appuntamento entro i tempi previsti. La preghiamo di richiamare per fissare un nuovo appuntamento."
        )
