"""
Patient history lookup — riconoscimento pazienti ricorrenti.

Quando un paziente chiama/scrive, cerchiamo nel DB se ha già prenotazioni
passate con lo stesso numero di telefono. Se sì, Sofia lo saluta per nome
e tiene conto della storia (ultimo servizio, frequenza, ecc.).

Privacy: usato solo all interno dello stesso tenant (RLS applicato).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, func, and_, desc

from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking, Service

logger = get_logger(__name__)


@dataclass
class PatientHistory:
    """Informazioni aggregate sul paziente derivate dalle prenotazioni passate."""
    is_returning: bool
    patient_name: str | None       # ultimo nome usato
    total_bookings: int            # numero booking confermati/completati
    last_booking_date: datetime | None
    last_service_name: str | None
    last_service_slug: str | None
    has_upcoming: bool             # ha un booking futuro confermato
    upcoming_date: datetime | None
    upcoming_service: str | None
    avg_feedback: float | None     # media feedback_score (se presenti)
    no_show_count: int             # cancellazioni last-minute (<24h)


async def lookup_patient_by_phone(
    tenant_id: uuid.UUID,
    phone: str,
) -> Optional[PatientHistory]:
    """
    Restituisce la storia prenotazioni del paziente nel tenant.
    None se il numero non ha mai prenotato (nuovo paziente).
    """
    if not phone or not tenant_id:
        return None

    # Normalizza telefono (rimuove spazi, aggiunge + se manca)
    clean = phone.strip().replace(" ", "")
    variants = {clean}
    if clean.startswith("+"):
        variants.add(clean[1:])
    else:
        variants.add("+" + clean)
    # Numero italiano senza prefisso
    if clean.startswith("3") and len(clean) in (10, 9):
        variants.add("+39" + clean)
    variants = list(variants)

    now = datetime.now(timezone.utc)

    async with get_session(tenant_id=tenant_id) as session:
        # Tutti i booking del paziente, ordine cronologico inverso
        stmt = (
            select(Booking, Service)
            .outerjoin(Service, Booking.service_id == Service.id)
            .where(Booking.tenant_id == tenant_id)
            .where(Booking.patient_phone.in_(variants))
            .order_by(desc(Booking.start_iso_utc))
            .limit(20)
        )
        rows = (await session.execute(stmt)).all()

    if not rows:
        return None

    confirmed = [
        (b, s) for b, s in rows
        if b.status in ("confirmed", "completed")
    ]
    if not confirmed:
        # Solo booking cancellati/rifiutati — lo consideriamo non ricorrente
        return None

    # Booking futuro
    upcoming = next(
        ((b, s) for b, s in confirmed if b.start_iso_utc > now),
        None,
    )
    # Ultimo passato
    past = [(b, s) for b, s in confirmed if b.start_iso_utc <= now]
    last_past = past[0] if past else None

    # Nome paziente — prendi l ultimo non vuoto
    patient_name = None
    for b, _ in rows:
        if b.patient_name:
            patient_name = b.patient_name
            break

    # Media feedback
    feedback_scores = [
        b.feedback_score for b, _ in rows
        if getattr(b, "feedback_score", None) is not None
    ]
    avg_feedback = sum(feedback_scores) / len(feedback_scores) if feedback_scores else None

    # Conta no-show (cancellazioni <24h)
    no_show = 0
    for b, _ in rows:
        if b.status == "cancelled" and getattr(b, "cancelled_at", None) and b.start_iso_utc:
            delta = b.start_iso_utc - b.cancelled_at
            if timedelta(0) <= delta < timedelta(hours=24):
                no_show += 1

    history = PatientHistory(
        is_returning=True,
        patient_name=patient_name,
        total_bookings=len(confirmed),
        last_booking_date=last_past[0].start_iso_utc if last_past else None,
        last_service_name=last_past[1].name if last_past and last_past[1] else None,
        last_service_slug=last_past[1].slug if last_past and last_past[1] else None,
        has_upcoming=upcoming is not None,
        upcoming_date=upcoming[0].start_iso_utc if upcoming else None,
        upcoming_service=upcoming[1].name if upcoming and upcoming[1] else None,
        avg_feedback=avg_feedback,
        no_show_count=no_show,
    )
    logger.info(
        "patient_history_found",
        tenant_id=str(tenant_id),
        bookings=history.total_bookings,
        has_upcoming=history.has_upcoming,
    )
    return history


def render_patient_context_block(history: PatientHistory, timezone_str: str = "Europe/Rome") -> str:
    """
    Rende la PatientHistory in un blocco testuale da iniettare nel system prompt.
    Istruisce Sofia a salutare il paziente per nome e tener conto della storia.
    """
    import pytz
    tz = pytz.timezone(timezone_str)

    lines = ["\nPAZIENTE CONOSCIUTO:"]

    if history.patient_name:
        first = history.patient_name.split()[0]
        lines.append(f"- Nome: {history.patient_name} (usa {first} per salutarlo)")

    lines.append(f"- Prenotazioni passate: {history.total_bookings}")

    if history.has_upcoming and history.upcoming_date:
        local = history.upcoming_date.astimezone(tz)
        when = local.strftime("%A %d/%m alle %H:%M")
        svc = history.upcoming_service or "appuntamento"
        lines.append(
            f"- ATTENZIONE: ha già un appuntamento futuro per {svc} il {when}. "
            f"Se chiama per prenotare, chiedi prima se vuole un altro appuntamento "
            f"o se sta confermando/cancellando quello esistente."
        )

    if history.last_service_name and not history.has_upcoming:
        if history.last_booking_date:
            local = history.last_booking_date.astimezone(tz)
            when = local.strftime("%d/%m/%Y")
            lines.append(
                f"- Ultimo servizio: {history.last_service_name} ({when}). "
                f"Se chiama per lo stesso servizio, prenotalo direttamente."
            )
        else:
            lines.append(f"- Ultimo servizio: {history.last_service_name}")

    if history.no_show_count >= 2:
        lines.append(
            f"- NOTA: ha {history.no_show_count} cancellazioni last-minute. "
            f"Insisti gentilmente sulla conferma del reminder."
        )

    if history.avg_feedback is not None and history.avg_feedback < 3:
        lines.append(
            f"- Feedback medio basso ({history.avg_feedback:.1f}/5). "
            f"Sii particolarmente attenta e cortese."
        )

    lines.append(
        "- Saluta per nome con naturalezza (es. Bentornato/a {first_name}!). "
        "Non elencare mai apertamente al paziente questa storia."
    )

    return "\n".join(lines)
