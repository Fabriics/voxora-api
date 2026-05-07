"""
Reminder worker — replaces Make scenarios E and F.

Scenario E: finds bookings due for a reminder and sends WhatsApp/SMS.
Scenario F: processes patient reply to reminder (confirm / cancel).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking, Client
from app.services import meta_whatsapp as wa_service

logger = get_logger(__name__)


async def run_reminder_dispatch() -> None:
    """
    Find all bookings that are due for a 24h reminder and haven't been sent yet.
    Runs every 5 minutes via CRON.

    A booking is due for a reminder if:
    - status = 'confirmed'
    - reminder_sent_at IS NULL
    - start_iso_utc is between now+23h and now+25h (2h window to avoid double-sending)
    - tenant has feature_reminders = true
    """
    now = datetime.now(timezone.utc)
    window_start = now + timedelta(hours=23)
    window_end = now + timedelta(hours=25)

    async with get_session() as session:
        stmt = (
            select(Booking, Client)
            .join(Client, Booking.tenant_id == Client.id)
            .where(Booking.status == "confirmed")
            .where(Booking.reminder_sent_at.is_(None))
            .where(Booking.start_iso_utc >= window_start)
            .where(Booking.start_iso_utc <= window_end)
            .where(Client.feature_reminders.is_(True))
        )
        results = await session.execute(stmt)
        rows = results.all()

    logger.info("reminder_dispatch_found", count=len(rows))

    for booking, tenant in rows:
        await _send_reminder(booking, tenant)


async def _send_reminder(booking: Booking, tenant: Client) -> None:
    """Send a reminder message to the patient for a specific booking."""
    if not booking.patient_phone:
        logger.warning("reminder_no_phone", booking_id=str(booking.id))
        return

    # Load service name
    from sqlalchemy import select as sel
    from app.models.tenant import Service
    async with get_session(tenant_id=tenant.id) as session:
        svc_result = await session.execute(
            sel(Service).where(Service.id == booking.service_id)
        )
        service = svc_result.scalar_one_or_none()

    service_name = service.name if service else "appuntamento"
    message = wa_service.render_reminder(
        patient_name=booking.patient_name or "Paziente",
        tenant_name=tenant.name,
        service_name=service_name,
        start_dt=booking.start_iso_utc,
        hours_before=24,
        timezone=tenant.timezone,
    )

    result = await wa_service.send_whatsapp(
        booking.patient_phone, message,
        tenant_slug=getattr(tenant, "slug", "")
    )

    if result.success:
        async with get_session(tenant_id=tenant.id) as session:
            await session.execute(
                update(Booking)
                .where(Booking.id == booking.id)
                .values(reminder_sent_at=datetime.now(timezone.utc))
            )
        logger.info("reminder_sent", booking_id=str(booking.id))
    else:
        logger.error("reminder_send_failed", booking_id=str(booking.id), error=result.error)


async def _send_confirmation(booking_id: str) -> None:
    """Send booking confirmation message after owner approval or direct confirm."""
    from uuid import UUID
    async with get_session() as session:
        stmt = (
            select(Booking, Client)
            .join(Client, Booking.tenant_id == Client.id)
            .where(Booking.id == UUID(booking_id))
        )
        result = await session.execute(stmt)
        row = result.first()

    if not row:
        logger.error("confirmation_booking_not_found", booking_id=booking_id)
        return

    booking, tenant = row
    if not booking.patient_phone or not booking.start_iso_utc:
        return

    from app.models.tenant import Service
    async with get_session(tenant_id=tenant.id) as session:
        svc_result = await session.execute(
            select(Service).where(Service.id == booking.service_id)
        )
        service = svc_result.scalar_one_or_none()

    service_name = service.name if service else "appuntamento"
    short_ref = booking.external_booking_uid[:8].upper() if booking.external_booking_uid else "N/A"

    message = wa_service.render_booking_confirmation(
        patient_name=booking.patient_name or "Paziente",
        tenant_name=tenant.name,
        service_name=service_name,
        start_dt=booking.start_iso_utc,
        booking_ref=short_ref,
        timezone=tenant.timezone,
    )

    await wa_service.send_whatsapp(booking.patient_phone, message)
    logger.info("confirmation_sent", booking_id=booking_id)


async def _send_rejection(booking_id: str, reason: str) -> None:
    """Notify patient their booking was rejected by the owner."""
    from uuid import UUID
    async with get_session() as session:
        stmt = (
            select(Booking, Client)
            .join(Client, Booking.tenant_id == Client.id)
            .where(Booking.id == UUID(booking_id))
        )
        result = await session.execute(stmt)
        row = result.first()

    if not row or not row[0].patient_phone:
        return

    booking, tenant = row
    from app.models.tenant import Service
    async with get_session(tenant_id=tenant.id) as session:
        svc_result = await session.execute(
            select(Service).where(Service.id == booking.service_id)
        )
        service = svc_result.scalar_one_or_none()

    message = wa_service.render_cancellation_notice(
        patient_name=booking.patient_name or "Paziente",
        tenant_name=tenant.name,
        service_name=service.name if service else "appuntamento",
        start_dt=booking.start_iso_utc,
        reason=reason,
        timezone=tenant.timezone,
    )

    await wa_service.send_whatsapp(booking.patient_phone, message)
    logger.info("rejection_sent", booking_id=booking_id)


async def _send_owner_approval(booking_id: str, approve_url: str, reject_url: str) -> None:
    """Send WhatsApp approval request to tenant owner with approve/reject links."""
    from uuid import UUID
    async with get_session() as session:
        stmt = (
            select(Booking, Client)
            .join(Client, Booking.tenant_id == Client.id)
            .where(Booking.id == UUID(booking_id))
        )
        result = await session.execute(stmt)
        row = result.first()

    if not row:
        logger.error("owner_approval_booking_not_found", booking_id=booking_id)
        return

    booking, tenant = row

    if not tenant.owner_phone:
        logger.error("owner_approval_no_owner_phone", tenant_id=str(tenant.id))
        return

    from app.models.tenant import Service
    async with get_session(tenant_id=tenant.id) as session:
        svc_result = await session.execute(
            select(Service).where(Service.id == booking.service_id)
        )
        service = svc_result.scalar_one_or_none()

    service_name = service.name if service else "appuntamento"
    message = wa_service.render_owner_approval_request(
        patient_name=booking.patient_name or "Paziente",
        service_name=service_name,
        start_dt=booking.start_iso_utc,
        approve_url=approve_url,
        reject_url=reject_url,
        timeout_hours=tenant.owner_approval_timeout_hours or 2,
        timezone=tenant.timezone,
    )

    # Add patient phone to message if available
    if booking.patient_phone:
        message += f"\n📞 Tel. paziente: {booking.patient_phone}"

    result = await wa_service.send_whatsapp(
        tenant.owner_phone, message,
        tenant_slug=getattr(tenant, "slug", "")
    )
    if result.success:
        async with get_session(tenant_id=tenant.id) as session:
            await session.execute(
                update(Booking)
                .where(Booking.id == UUID(booking_id))
                .values(owner_notified_at_utc=datetime.now(timezone.utc))
            )
        logger.info("owner_approval_sent", booking_id=booking_id)
    else:
        logger.error("owner_approval_send_failed", booking_id=booking_id, error=result.error)


async def _process_reply(
    from_number: str,
    action: str,
    tenant_id: "uuid.UUID | None" = None,
) -> None:
    """
    Process patient reply to reminder ('confirm' or 'cancel').
    Finds the most recent upcoming confirmed booking for this number.

    action='confirm' → segna reminder_confirmed_at, invia conferma
    action='cancel'  → cambia status a 'cancelled', libera slot, notifica owner

    Fix C2: tenant_id is now required for safe multi-tenant isolation. The same
    patient_phone may exist in multiple tenants; without the filter, the reply
    "1" from the patient of tenant A could confirm a booking in tenant B.
    The argument is kept Optional for backward-compat with old callers, but
    callers without tenant context emit a warning and return early.

    Post scheduler interno, non usa più Cal.com.
    """
    from app.models.tenant import Client
    from sqlalchemy import select as _sel
    import uuid

    if tenant_id is None:
        logger.error(
            "reply_missing_tenant_id",
            from_redacted="[REDACTED]",
            policy="multi_tenant_safety",
        )
        return

    if isinstance(tenant_id, str):
        tenant_id = uuid.UUID(tenant_id)

    now = datetime.now(timezone.utc)

    # Fix C2: scope to tenant_id (RLS + explicit filter for defence-in-depth).
    async with get_session(tenant_id=tenant_id) as session:
        stmt = (
            select(Booking)
            .where(Booking.tenant_id == tenant_id)
            .where(Booking.patient_phone == from_number)
            .where(Booking.status == "confirmed")
            .where(Booking.start_iso_utc > now)
            .order_by(Booking.start_iso_utc.asc())
            .limit(1)
        )
        result = await session.execute(stmt)
        booking = result.scalar_one_or_none()

    if not booking:
        logger.warning(
            "reply_no_booking_found",
            from_redacted="[REDACTED]",
            tenant_id=str(tenant_id),
        )
        return

    # Carica tenant per accesso al nome studio e owner_phone
    async with get_session(tenant_id=tenant_id) as session:
        tenant_result = await session.execute(
            _sel(Client).where(Client.id == booking.tenant_id)
        )
        tenant = tenant_result.scalar_one_or_none()

    if not tenant:
        logger.error("reply_tenant_not_found", booking_id=str(booking.id))
        return

    if action == "confirm":
        # Marca confermato, ringraziamento
        async with get_session(tenant_id=tenant.id) as session:
            await session.execute(
                update(Booking)
                .where(Booking.id == booking.id)
                .values(reminder_confirmed_at=now)
            )
        thanks = (
            f"Perfetto {(booking.patient_name or '').split()[0] if booking.patient_name else ''}! "
            f"Confermiamo il suo appuntamento. A presto."
        )
        await wa_service.send_whatsapp(
            from_number, thanks,
            tenant_slug=getattr(tenant, "slug", "")
        )
        logger.info("reminder_reply_confirmed", booking_id=str(booking.id))
        return

    if action == "cancel":
        # Cancella internamente — libera lo slot
        async with get_session(tenant_id=tenant.id) as session:
            await session.execute(
                update(Booking)
                .where(Booking.id == booking.id)
                .values(status="cancelled",
                        cancelled_at=now,
                        cancellation_reason="Cancellazione tramite risposta promemoria")
            )
        # Conferma al paziente
        name = (booking.patient_name or "").split()[0] if booking.patient_name else ""
        msg = (
            f"{'Gentile ' + name + ', ' if name else ''}abbiamo annullato il suo appuntamento. "
            f"Se desidera prenotarne un altro, ci contatti pure. Buona giornata."
        )
        await wa_service.send_whatsapp(
            from_number, msg,
            tenant_slug=getattr(tenant, "slug", "")
        )
        # Notifica owner se configurato
        owner_phone = getattr(tenant, "owner_phone", None)
        if owner_phone:
            import pytz
            tz = pytz.timezone(tenant.timezone or "Europe/Rome")
            local = booking.start_iso_utc.astimezone(tz)
            date_str = local.strftime("%d/%m/%Y alle %H:%M")
            owner_msg = (
                f"⚠️ Cancellazione appuntamento\n\n"
                f"Paziente: {booking.patient_name or '—'}\n"
                f"Data: {date_str}\n"
                f"Motivo: risposta al promemoria"
            )
            try:
                await wa_service.send_whatsapp(
                    owner_phone, owner_msg,
                    tenant_slug=getattr(tenant, "slug", "")
                )
            except Exception as exc:
                logger.error("owner_cancel_notify_failed", error=repr(exc))

        logger.info("reminder_reply_cancelled", booking_id=str(booking.id))
        # TODO: trigger waitlist_check per offrire lo slot al prossimo in lista
        return

    logger.warning("reply_unknown_action", action=action)
