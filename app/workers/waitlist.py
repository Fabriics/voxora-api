"""
Waitlist worker — replaces Make scenarios K1 and K3.

K1: run_waitlist_check_after_cancellation
    Triggered when a booking is cancelled (from retell cancel_booking or Cal webhook).
    Finds the first patient waiting for that service + slot period
    and sends a WhatsApp offer with a confirmation token.

K3: run_waitlist_expiry
    CRON every 15 minutes.
    Expires offered slots that timed out (patient didn't respond).
    Also removes waiting entries older than their expires_at date.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, update

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import WaitlistEntry, Booking, Client, Service
from app.services import meta_whatsapp as wa_service

logger = get_logger(__name__)

OFFER_TIMEOUT_HOURS = 2  # patient has 2h to accept the offered slot


# ── K1: Offer freed slot ──────────────────────────────────────────────────────

async def run_waitlist_check_after_cancellation(
    tenant_id: str,
    service_id: str,
    freed_slot_start: str,
) -> None:
    """
    Called when a slot is freed (cancellation).
    Finds the first 'waiting' patient for this service and offers them the slot.
    """
    from dateutil import parser as dtparser

    try:
        slot_dt = dtparser.parse(freed_slot_start)
    except Exception:
        logger.error("waitlist_check_invalid_slot", slot=freed_slot_start)
        return

    tenant_uuid = UUID(tenant_id)
    service_uuid = UUID(service_id)

    # Find the first waiting patient for this tenant + service
    # whose requested period includes the freed slot date
    async with get_session(tenant_id=tenant_uuid) as session:
        stmt = (
            select(WaitlistEntry)
            .where(WaitlistEntry.tenant_id == tenant_uuid)
            .where(WaitlistEntry.service_id == service_uuid)
            .where(WaitlistEntry.status == "waiting")
            .where(WaitlistEntry.requested_date_from <= slot_dt.date())
            .where(
                (WaitlistEntry.requested_date_to == None) |  # noqa: E711
                (WaitlistEntry.requested_date_to >= slot_dt.date())
            )
            .order_by(WaitlistEntry.created_at.asc())  # FIFO
            .limit(1)
        )
        result = await session.execute(stmt)
        entry = result.scalar_one_or_none()

    if not entry:
        logger.info("waitlist_check_no_candidates", tenant_id=tenant_id, service_id=service_id)
        return

    await _offer_slot_to_patient(entry, slot_dt)


async def _offer_slot_to_patient(entry: WaitlistEntry, slot_start: datetime) -> bool:
    """
    Send a WhatsApp offer to the waitlist patient.
    Returns True if the offer was sent successfully.
    """
    # Guard: don't offer if already offered or confirmed
    if entry.status not in ("waiting",):
        return False

    # Load tenant info for message formatting
    async with get_session() as session:
        tenant_result = await session.execute(
            select(Client).where(Client.id == entry.tenant_id)
        )
        tenant = tenant_result.scalar_one_or_none()

        svc_result = await session.execute(
            select(Service).where(Service.id == entry.service_id)
        )
        service = svc_result.scalar_one_or_none()

    if not tenant or not service:
        logger.error("waitlist_offer_missing_tenant_or_service", entry_id=str(entry.id))
        return False

    if not entry.patient_phone:
        logger.warning("waitlist_offer_no_phone", entry_id=str(entry.id))
        return False

    # Generate confirmation token
    token = secrets.token_urlsafe(16).upper()[:12]
    offer_expires = datetime.now(timezone.utc) + timedelta(hours=OFFER_TIMEOUT_HOURS)

    # Format the slot for the message
    import pytz
    tz = pytz.timezone(tenant.timezone or "Europe/Rome")
    slot_local = slot_start.astimezone(tz)
    days_it = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
    months_it = ["", "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
                 "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"]
    date_str = (
        f"{days_it[slot_local.weekday()]} {slot_local.day} "
        f"{months_it[slot_local.month]} alle {slot_local.strftime('%H:%M')}"
    )

    message = (
        f"🗓 {tenant.name} — Slot disponibile!\n\n"
        f"Salve {entry.patient_name}, si è liberato uno slot per:\n"
        f"📋 {service.name}\n"
        f"📅 {date_str}\n\n"
        f"Per confermare la prenotazione rispondi con:\n"
        f"CONFERMA {token}\n\n"
        f"⏱ Offerta valida per {OFFER_TIMEOUT_HOURS} ore."
    )

    # F1: routed via Meta WhatsApp Cloud API (Twilio decommissioned 2026-05-04).
    # Credentials are loaded from Key Vault by tenant_slug.
    result = await wa_service.send_whatsapp(
        entry.patient_phone, message, tenant_slug=getattr(tenant, "slug", "")
    )

    if not result.success:
        logger.error("waitlist_offer_send_failed", entry_id=str(entry.id), error=result.error)
        return False

    # Update entry with offer details
    async with get_session(tenant_id=entry.tenant_id) as session:
        await session.execute(
            update(WaitlistEntry)
            .where(WaitlistEntry.id == entry.id)
            .values(
                status="offered",
                confirmation_token=token,
                offer_slot_start=slot_start,
                offer_expires_at_utc=offer_expires,
                notified_at_utc=datetime.now(timezone.utc),
            )
        )

    logger.info(
        "waitlist_offer_sent",
        entry_id=str(entry.id),
        tenant_id=str(entry.tenant_id),
        token=token,
    )
    return True


# ── K3: Expiry ────────────────────────────────────────────────────────────────

async def run_waitlist_expiry() -> None:
    """
    CRON every 15 minutes.
    1. Expire 'offered' entries where offer_expires_at_utc has passed.
    2. Remove 'waiting' entries past their expires_at date.
    """
    now = datetime.now(timezone.utc)
    today = now.date()

    expired_offers = 0
    expired_entries = 0

    async with get_session() as session:
        # 1. Expire timed-out offers → back to 'waiting' so next cancellation can re-offer
        result = await session.execute(
            update(WaitlistEntry)
            .where(WaitlistEntry.status == "offered")
            .where(WaitlistEntry.offer_expires_at_utc <= now)
            .values(
                status="waiting",
                confirmation_token=None,
                offer_slot_start=None,
                offer_expires_at_utc=None,
            )
            .returning(WaitlistEntry.id)
        )
        expired_offers = len(result.fetchall())

        # 2. Expire old waiting entries (past requested period)
        result2 = await session.execute(
            update(WaitlistEntry)
            .where(WaitlistEntry.status == "waiting")
            .where(WaitlistEntry.expires_at < today)
            .values(status="expired")
            .returning(WaitlistEntry.id)
        )
        expired_entries = len(result2.fetchall())

    logger.info(
        "waitlist_expiry_done",
        expired_offers=expired_offers,
        expired_entries=expired_entries,
    )


async def _expire_one_offer(entry: WaitlistEntry) -> bool:
    """Expire a single offered entry. Returns True if it was expired."""
    if entry.status != "offered":
        return False

    now = datetime.now(timezone.utc)
    if entry.offer_expires_at_utc and entry.offer_expires_at_utc > now:
        return False  # not yet expired

    async with get_session(tenant_id=entry.tenant_id) as session:
        await session.execute(
            update(WaitlistEntry)
            .where(WaitlistEntry.id == entry.id)
            .values(status="waiting", confirmation_token=None)
        )
    return True


# ── Waitlist confirmation (called from webhook handler) ───────────────────────

async def confirm_waitlist_booking(token: str, tenant_id: str) -> bool:
    """
    Patient confirms a waitlist offer via WhatsApp reply 'CONFERMA XXXXX'
    or via the confirmation link.
    Creates a booking from the offered slot.
    """
    tenant_uuid = UUID(tenant_id)

    async with get_session(tenant_id=tenant_uuid) as session:
        result = await session.execute(
            select(WaitlistEntry)
            .where(WaitlistEntry.confirmation_token == token)
            .where(WaitlistEntry.status == "offered")
            .where(WaitlistEntry.tenant_id == tenant_uuid)
        )
        entry = result.scalar_one_or_none()

    if not entry:
        logger.warning("waitlist_confirm_token_not_found", token=token[:8])
        return False

    # Check expiry
    if entry.offer_expires_at_utc and entry.offer_expires_at_utc < datetime.now(timezone.utc):
        logger.info("waitlist_confirm_expired", entry_id=str(entry.id))
        return False

    if not entry.offer_slot_start:
        logger.error("waitlist_confirm_no_slot", entry_id=str(entry.id))
        return False

    # Mark as confirmed — actual booking creation is handled by the calling webhook
    async with get_session(tenant_id=tenant_uuid) as session:
        await session.execute(
            update(WaitlistEntry)
            .where(WaitlistEntry.id == entry.id)
            .values(status="confirmed")
        )

    logger.info("waitlist_confirmed", entry_id=str(entry.id), tenant_id=tenant_id)
    return True
