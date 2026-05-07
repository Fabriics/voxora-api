"""
Feedback dispatch worker — invia ringraziamento post-visita con link recensione.

Approccio semplificato (opzione 1):
- Nessun sondaggio 1-5 interno
- Solo link diretto alla piattaforma di recensione del tenant
- Il cliente decide dove raccogliere le recensioni (Google, Trustpilot, sito)

Il campo `google_review_url` (nome storico) ora ospita qualsiasi URL di recensione.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking, Client, Service
from app.services import meta_whatsapp as wa_service

logger = get_logger(__name__)


async def run_feedback_dispatch() -> None:
    """
    Trova appuntamenti completati e invia ringraziamento + link recensione.
    Esecuzione ogni 10 minuti via CRON arq.

    Un booking è pronto per il feedback se:
    - status = confirmed
    - end_iso_utc < now - 2h (appuntamento finito da almeno 2h)
    - end_iso_utc > now - 48h (non troppo vecchio)
    - feedback_sent_at IS NULL
    - patient_phone non nullo
    - feature_feedback attiva per il tenant
    - review_url configurato (altrimenti il messaggio non avrebbe valore)
    """
    now = datetime.now(timezone.utc)
    cutoff_recent = now - timedelta(hours=2)
    cutoff_old = now - timedelta(hours=48)

    async with get_session() as session:
        stmt = (
            select(Booking, Client, Service)
            .join(Client, Booking.tenant_id == Client.id)
            .join(Service, Booking.service_id == Service.id)
            .where(Booking.status == "confirmed")
            .where(Booking.end_iso_utc <= cutoff_recent)
            .where(Booking.end_iso_utc >= cutoff_old)
            .where(Booking.feedback_sent_at.is_(None))
            .where(Booking.patient_phone.isnot(None))
            .where(Client.feature_feedback.is_(True))
        )
        rows = (await session.execute(stmt)).all()

    logger.info("feedback_dispatch_found", count=len(rows))

    for booking, tenant, service in rows:
        if not booking.patient_phone:
            continue

        # Link recensione (richiesto per inviare)
        review_url = (getattr(tenant, "google_review_url", "") or "").strip()
        if not review_url:
            logger.info("feedback_skipped_no_url",
                       booking_id=str(booking.id), tenant=tenant.slug)
            # Marca come inviato comunque per non riprovare ogni 10 min
            async with get_session(tenant_id=tenant.id) as session:
                await session.execute(
                    update(Booking)
                    .where(Booking.id == booking.id)
                    .values(feedback_sent_at=now)
                )
            continue

        first_name = (booking.patient_name or "").split()[0] if booking.patient_name else ""
        greeting = f"Grazie {first_name}" if first_name else "Grazie"

        message = (
            f"{greeting} per essere stato da {tenant.name}!\n\n"
            f"Se si è trovato bene, ci farebbe molto piacere "
            f"una sua recensione:\n{review_url}\n\n"
            f"A presto!"
        )

        result = await wa_service.send_whatsapp(
            booking.patient_phone, message,
            tenant_slug=getattr(tenant, "slug", ""),
        )
        if result.success:
            async with get_session(tenant_id=tenant.id) as session:
                await session.execute(
                    update(Booking)
                    .where(Booking.id == booking.id)
                    .values(feedback_sent_at=now)
                )
            logger.info("feedback_sent", booking_id=str(booking.id))
        else:
            logger.error("feedback_send_failed",
                        booking_id=str(booking.id), error=result.error)
