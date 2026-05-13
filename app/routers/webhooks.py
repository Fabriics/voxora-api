"""
Inbound webhook handlers.

Currently handles:
- Owner approval: approve/reject booking via signed link.

History:
- Cal.com webhook handlers removed (decommissioned 2026-05-04, F1).
  Internal scheduler replaced Cal.com in migration 011.
- Twilio inbound WhatsApp removed (decommissioned 2026-05-04, F1).
  Replaced by Meta WhatsApp Cloud API direct webhook in app/routers/whatsapp.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking
from app.workers.registry import enqueue_job

logger = get_logger(__name__)
router = APIRouter(prefix="/webhook", tags=["webhooks"])


# ── Owner approval ────────────────────────────────────────────────────────────


@router.get("/owner-approval", summary="Owner booking approval link")
async def owner_approval(
    token: str,
    action: str,
    tid: str = "",
    reason: str = "",
) -> dict[str, str]:
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be 'approve' or 'reject'")

    # Fix C0: validate tid (tenant id) format if provided. The link generator
    # always passes tid; rejecting malformed values early surfaces tampering
    # as 400 rather than letting them flow through to a 500.
    if tid:
        try:
            uuid.UUID(tid)
        except (ValueError, AttributeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid tid format") from exc

    async with get_session() as session:
        result = await session.execute(select(Booking).where(Booking.owner_approval_token == token))
        booking = result.scalar_one_or_none()
        if not booking:
            raise HTTPException(status_code=404, detail="Approval link not found or already used")

        now = datetime.now(UTC)
        if booking.owner_approval_expires_at_utc and now > booking.owner_approval_expires_at_utc:
            raise HTTPException(status_code=410, detail="Approval link expired.")

        if action == "approve":
            booking.status = "confirmed"
            booking.owner_approval_status = "approved"
            await enqueue_job("send_booking_confirmation", booking_id=str(booking.id))
        else:
            booking.status = "cancelled"
            booking.owner_approval_status = "rejected"
            booking.rejection_reason = reason or "Rifiutato dal titolare"
            await enqueue_job(
                "send_booking_rejection",
                booking_id=str(booking.id),
                reason=booking.rejection_reason,
            )

        booking.owner_approval_token = None

    message = "Prenotazione confermata." if action == "approve" else "Prenotazione rifiutata."
    return {"ok": "true", "message": message}
