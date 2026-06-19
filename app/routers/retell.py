"""
Retell AI tool call handler.

Handles all inbound tool calls from Retell AI agents.
Replaces Make.com scenarios: A, B, C, D, G.

ARCHITECTURE:
- This router owns all database operations (create Reservation, create Booking, update status).
- app/services/cal.py is a pure Cal.com API client with no DB access.
- All tool handlers return 200 with an Italian string — even on error.
  Retell reads this string aloud to the patient.

FLOW:
  reserve_slot  → Cal.com reserve → CREATE Reservation in DB
  create_booking → lookup Reservation by session_id → Cal.com book → CREATE Booking in DB
  cancel_booking → Cal.com cancel → UPDATE Booking status in DB

Reference: https://docs.retellai.com/features/custom-tool
"""

from __future__ import annotations

import hmac
import time
from datetime import UTC, datetime, timedelta
from typing import Any

# ── Module-level imports (cached, not re-imported per function call) ──────
import pytz as _pytz
from dateutil import parser as _dtparser
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update

from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import get_raw_body
from app.db import get_session
from app.models.tenant import Booking, Reservation
from app.services import scheduler as _scheduler
from app.services.tenant import TenantNotFoundError, TenantWithServices, get_tenant

logger = get_logger(__name__)
router = APIRouter(tags=["retell"])


# ── Models ────────────────────────────────────────────────────────────────────


class RetellCall(BaseModel):
    call_id: str
    to_number: str | None = None  # present for phone calls, absent for web_call
    from_number: str | None = None
    agent_id: str | None = None
    retell_llm_dynamic_variables: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def dynamic_variables(self) -> dict[str, Any]:
        return self.retell_llm_dynamic_variables


class RetellToolRequest(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)  # Retell sends "args" not "arguments"
    call: RetellCall

    @property
    def arguments(self) -> dict[str, Any]:
        """Alias for backward compat with internal handlers."""
        return self.args


class RetellToolResponse(BaseModel):
    result: str


# ── Auth dependency ───────────────────────────────────────────────────────────


async def verify_retell_webhook(
    request: Request,
    raw_body: bytes = Depends(get_raw_body),
    x_retell_signature: str = Header(default="", alias="X-Retell-Signature"),
    x_chat_secret: str = Header(default="", alias="X-Voxora-Chat-Secret"),
) -> None:
    """Verify webhook signature.

    Supports two auth methods:
    - Retell voice: X-Retell-Signature HMAC
    - Voiceflow chat: X-Voxora-Chat-Secret simple string match

    Fix C1: in production, missing secrets fail-closed (503). In dev/staging,
    they fail-open with a warning to keep local setup ergonomic.

    Reference: https://docs.retellai.com/features/secure-webhook
    """
    from app.core.security import require_secret_or_warn

    # Voiceflow chat request — verify chat secret
    if x_chat_secret:
        expected = getattr(settings, "voxora_chat_secret", "") or ""
        if require_secret_or_warn(expected, "VOXORA_CHAT_SECRET"):
            if not hmac.compare_digest(x_chat_secret, expected):
                raise HTTPException(status_code=401, detail="Invalid chat secret")
        return  # chat auth resolved (verified in prod, bypassed in dev)

    # Retell voice request — verify HMAC signature
    if not require_secret_or_warn(settings.retell_webhook_secret, "RETELL_WEBHOOK_SECRET"):
        return  # dev/staging bypass
    if not x_retell_signature:
        raise HTTPException(status_code=401, detail="Missing X-Retell-Signature header")
    try:
        from retell import Retell

        client = Retell(api_key=settings.retell_webhook_secret)
        valid = client.verify(
            raw_body.decode("utf-8"),
            api_key=settings.retell_webhook_secret,
            signature=x_retell_signature,
        )
        if not valid:
            raise HTTPException(status_code=401, detail="Invalid Retell signature")
    except ImportError:
        # Fallback: manual HMAC if SDK not installed
        import hashlib
        import hmac as _hmac

        expected = _hmac.new(
            settings.retell_webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        if not _hmac.compare_digest(expected, x_retell_signature.lower()):
            raise HTTPException(status_code=401, detail="Invalid Retell signature")


# ── Main endpoint ─────────────────────────────────────────────────────────────


@router.post(
    "/retell/tool",
    response_model=RetellToolResponse,
    summary="Handle Retell AI tool calls",
    description="Single endpoint for all Retell tool calls. Replaces Make scenarios A, B, C, D, G.",
)
async def handle_tool_call(
    req: RetellToolRequest,
    _auth: None = Depends(verify_retell_webhook),
) -> RetellToolResponse:
    start_ts = time.perf_counter()

    # 1. Resolve tenant from to_number
    # Web test calls from Retell dashboard don't have to_number — use TEST_TO_NUMBER from .env.
    # Production guard: TEST_TO_NUMBER must NEVER be used as a fallback in production
    # (it would route web-test traffic to a real tenant).
    if not req.call.to_number and settings.is_production:
        logger.error(
            "retell_missing_to_number_in_production",
            tool=req.name,
            call_id=getattr(req.call, "call_id", None),
        )
        raise HTTPException(
            status_code=503,
            detail="Voice call missing to_number; TEST_TO_NUMBER fallback is disabled in production.",
        )
    to_number = req.call.to_number or settings.test_to_number
    if not to_number:
        logger.warning(
            "tenant_not_found",
            tool=req.name,
            reason="no to_number and no TEST_TO_NUMBER configured",
        )
        return RetellToolResponse(
            result=(
                "Configurazione mancante: numero di telefono non disponibile. "
                "Impostare TEST_TO_NUMBER nel file .env per i test via web."
            )
        )

    # Per-call circuit breaker: cap total tool invocations for a single Retell
    # call_id at 20 within a 10-minute window. A runaway agent looping on tool
    # calls would otherwise drain LLM budget and pin DB connections.
    call_id = getattr(req.call, "call_id", None) or "unknown"
    from app.core.redis_client import rate_limit_check as _rl

    allowed, count = await _rl(
        key=f"retell:call:{call_id}",
        max_requests=20,
        window_seconds=600,
    )
    if not allowed:
        logger.error(
            "retell_call_tool_limit_exceeded",
            call_id=call_id,
            tool=req.name,
            count=count,
        )
        return RetellToolResponse(
            result=(
                "Mi dispiace, troppe richieste in questa chiamata. "
                "La prego di richiamare tra qualche minuto."
            )
        )
    try:
        tenant = await get_tenant(to_number=to_number)
    except TenantNotFoundError:
        logger.warning("tenant_not_found", tool=req.name, to_number=to_number)
        return RetellToolResponse(
            result=(
                "Mi dispiace, questo numero non risulta configurato. "
                "Per assistenza contatti direttamente l'ufficio."
            )
        )

    logger.info("tool_call_started", tool=req.name, tenant_id=str(tenant.id))

    # 2. Dispatch — always catch exceptions and return a friendly Italian message
    try:
        result = await _dispatch(req, tenant)
    except Exception as exc:
        logger.error(
            "tool_call_unhandled", tool=req.name, tenant_id=str(tenant.id), error=repr(exc)
        )
        result = RetellToolResponse(
            result=(
                "Mi dispiace, si è verificato un problema tecnico. "
                "Può riprovare tra un momento o contattarci direttamente."
            )
        )

    duration_ms = round((time.perf_counter() - start_ts) * 1000, 1)
    logger.info("tool_call_done", tool=req.name, tenant_id=str(tenant.id), duration_ms=duration_ms)
    return result


async def _dispatch(req: RetellToolRequest, tenant: TenantWithServices) -> RetellToolResponse:
    match req.name:
        case "get_greeting":
            return await _handle_get_greeting(req, tenant)
        case "get_patient_context":
            return await _handle_get_patient_context(req, tenant)
        case "get_client_config":
            return await _handle_get_client_config(tenant)
        case "get_availability":
            return await _handle_get_availability(req, tenant)
        case "reserve_slot":
            return await _handle_reserve_slot(req, tenant)
        case "create_booking":
            return await _handle_create_booking(req, tenant)
        case "cancel_booking":
            return await _handle_cancel_booking(req, tenant)
        case "join_waitlist":
            return await _handle_join_waitlist(req, tenant)
        case _:
            logger.warning("unknown_tool", name=req.name, tenant_id=str(tenant.id))
            return RetellToolResponse(result=f"Funzione '{req.name}' non riconosciuta.")


# ── Tool handlers ─────────────────────────────────────────────────────────────


async def _handle_get_greeting(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """
    Returns ONLY the greeting string — no parsing required by Sofia.
    Called as the very first node in the Retell conversation flow.
    Sofia reads the result verbatim via node instruction.

    Supports greeting_template with {saluto} and {nome} placeholders.
    """
    tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
    hour = datetime.now(tz).hour
    saluto = "Buongiorno" if 6 <= hour < 18 else "Buonasera"

    template = getattr(tenant, "greeting_template", None)
    if template and template.strip():
        greeting = template.replace("{saluto}", saluto).replace("{nome}", tenant.name)
    else:
        greeting = (
            f"{saluto}, sono Sofia, l'assistente virtuale di {tenant.name}. Come posso aiutarla?"
        )

    return RetellToolResponse(result=greeting)


async def _handle_get_patient_context(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """
    Lookup paziente ricorrente via caller_id (from_number).
    Chiamato tipicamente dopo get_greeting, prima di procedere con il flusso.
    Il workflow Retell usa il result per adattare i prompt successivi.

    Formato di output (compatto per il workflow):
    - "nuovo:" se paziente nuovo
    - "ricorrente:nome=Mario Rossi;ultimo_servizio=visita-fisio;upcoming=lunedi_10_alle_15"
    """
    if not getattr(tenant, "feature_patient_recognition", True):
        return RetellToolResponse(result="nuovo:")

    phone = req.call.from_number or ""
    if not phone or phone.startswith("anonymous") or phone == "private":
        return RetellToolResponse(result="nuovo:")

    try:
        from app.services.patient_history import lookup_patient_by_phone

        history = await lookup_patient_by_phone(tenant.id, phone)
    except Exception as exc:
        logger.error("patient_context_lookup_failed", error=repr(exc))
        return RetellToolResponse(result="nuovo:")

    if not history:
        return RetellToolResponse(result="nuovo:")

    # Formato compatto, senza virgole o spazi nel valore (il workflow le parsa)
    parts = ["ricorrente"]
    first = (history.patient_name or "").split()[0] if history.patient_name else ""
    if first:
        parts.append(f"nome={first}")
    if history.last_service_name:
        parts.append(f"ultimo_servizio={history.last_service_name}")
    if history.has_upcoming and history.upcoming_date:
        import pytz

        tz = pytz.timezone(tenant.timezone or "Europe/Rome")
        local = history.upcoming_date.astimezone(tz)
        giorni = ["lunedi", "martedi", "mercoledi", "giovedi", "venerdi", "sabato", "domenica"]
        when = f"{giorni[local.weekday()]}_{local.day}_alle_{local.strftime('%H%M')}"
        parts.append(f"upcoming={when}")

    return RetellToolResponse(result=":".join(parts) + ":")


async def _handle_get_client_config(tenant: TenantWithServices) -> RetellToolResponse:
    """Replaces Make scenario A — returns tenant config, services, date/time in tenant timezone.

    Key responsibilities:
    1. Date/time in TENANT timezone (not UTC) — critical for relative dates like "domani"
    2. All active services listed so LLM can ask which one the patient wants
    3. Opening hours — LLM warns if patient tries to book outside working hours
    4. Business-type tone and custom instructions
    """
    import json as _json
    from datetime import timedelta

    tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
    now_local = datetime.now(tz)
    today = now_local.date()
    tomorrow = today + timedelta(days=1)
    giorni = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
    mesi = [
        "",
        "gennaio",
        "febbraio",
        "marzo",
        "aprile",
        "maggio",
        "giugno",
        "luglio",
        "agosto",
        "settembre",
        "ottobre",
        "novembre",
        "dicembre",
    ]
    today_iso = today.isoformat()
    tomorrow_iso = tomorrow.isoformat()
    today_it = f"{giorni[today.weekday()]} {today.day} {mesi[today.month]} {today.year}"
    tomorrow_it = (
        f"{giorni[tomorrow.weekday()]} {tomorrow.day} {mesi[tomorrow.month]} {tomorrow.year}"
    )
    current_time_it = now_local.strftime("%H:%M")

    # Multi-service: list all active services with slug for LLM tool calls
    active_services = [s for s in tenant.services if s.is_active]
    names = [s.name for s in active_services]
    services_text = ", ".join(names) if names else "servizio generico"
    # Detailed list for multi-service selection
    if len(active_services) > 1:
        services_detail = "; ".join(
            f"{s.name} (slug: {s.slug}, durata: {s.duration_min} min)" for s in active_services
        )
    else:
        services_detail = services_text
    # Business type tone
    business_context = {
        "medico": "Tono professionale e rassicurante. Chiama 'paziente'. Usa 'visita', 'studio medico'.",
        "dentista": "Tono professionale. Chiama 'paziente'. Usa 'visita', 'studio dentistico'.",
        "estetista": "Tono cordiale e caldo. Chiama 'cliente'. Usa 'trattamento', 'centro estetico'.",
        "parrucchiere": "Tono amichevole. Chiama 'cliente'. Usa 'appuntamento', 'salone'.",
        "terme": "Tono elegante e rilassante. Chiama 'ospite'. Usa 'trattamento', 'benessere'.",
        "ristorante": "Tono elegante e accogliente. Chiama 'ospite'. Usa 'tavolo', 'cena'.",
        "avvocato": "Tono formale. Chiama 'cliente'. Usa 'consulenza', 'studio legale'.",
        "generico": "Tono professionale e cordiale. Chiama 'cliente'.",
    }
    tone = business_context.get(tenant.business_type, business_context["generico"])
    custom = (
        f" ISTRUZIONI SPECIFICHE: {tenant.agent_instructions}" if tenant.agent_instructions else ""
    )

    # Opening hours
    hours_info = ""
    if tenant.opening_hours:
        try:
            hours = _json.loads(tenant.opening_hours)
            day_keys = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
            day_names_it = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
            hours_list = [
                f"{day_names_it[i]}: {hours.get(day_keys[i], 'chiuso')}" for i in range(7)
            ]
            hours_info = (
                f" ORARI DI APERTURA: {', '.join(hours_list)}. "
                f"Se il paziente chiede uno slot fuori dagli orari di apertura, "
                f"avvisalo gentilmente che lo studio non è aperto in quel momento "
                f"ma puoi comunque cercare disponibilità nel calendario. "
                f"Le chiamate sono attive 24/7."
            )
        except Exception:
            pass

    # Multi-service instruction
    multiservice_info = ""
    if len(active_services) > 1:
        multiservice_info = (
            f" SERVIZI DISPONIBILI (dettaglio): {services_detail}. "
            f"Se il paziente non specifica il servizio, chiedi quale preferisce "
            f"prima di cercare disponibilità. Usa lo slug corretto nella funzione get_availability."
        )

    # ── Calcola stato apertura e numero trasferimento ────────────────────
    try:
        from app.services.schedule import is_channel_active

        voice_start = getattr(tenant, "sofia_voice_start", None) or "09:00"
        voice_end = getattr(tenant, "sofia_voice_end", None) or "18:00"
        voice_days = getattr(tenant, "sofia_voice_days", None) or "mon-fri"
        is_open = is_channel_active(
            start=voice_start,
            end=voice_end,
            days=voice_days,
            timezone_str=tenant.timezone or "Europe/Rome",
        )
        days_it_map = {
            "mon-fri": "dal lunedì al venerdì",
            "mon-sat": "dal lunedì al sabato",
            "weekends": "sabato e domenica",
            "everyday": "tutti i giorni",
        }
        days_label = days_it_map.get(voice_days.lower(), "nei giorni previsti")
        transfer_number = (
            getattr(tenant, "owner_phone", "") or getattr(tenant, "to_number", "") or ""
        )
        closed_msg = (
            (
                f" STUDIO CHIUSO: Se il paziente chiede di parlare con qualcuno o vuole un operatore, "
                f"di' esattamente: 'Mi dispiace, lo studio è chiuso in questo momento. "
                f"Può richiamare {days_label} dalle {voice_start} alle {voice_end}.' "
                f"Non tentare il trasferimento."
            )
            if not is_open
            else (
                f" TRASFERIMENTO: Se il paziente vuole assolutamente parlare con un operatore, "
                f"usa il numero {transfer_number}."
            )
        )
    except Exception:
        is_open = True
        transfer_number = getattr(tenant, "owner_phone", "") or ""
        closed_msg = ""

    return RetellToolResponse(
        result=(
            f"Configurazione caricata. "
            f"Attività: {tenant.name} ({tenant.business_type}). "
            f"Servizi: {services_text}.{multiservice_info} "
            f"TONO: {tone}{custom}"
            f"{hours_info} "
            f"SALUTO: 'Sono Sofia, assistente virtuale di {tenant.name}'. "
            f"DATA/ORA LOCALE ({tenant.timezone}): {today_it} ore {current_time_it}. "
            f"Domani: {tomorrow_it} ({tomorrow_iso}). "
            f"Oggi: {today_iso}. "
            f"Usa SEMPRE il formato YYYY-MM-DD per le date nelle funzioni."
            f"{closed_msg}"
        )
    )


async def _handle_get_availability(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """Replaces Make scenario B — fetches Cal.com slots and formats them for voice."""
    start_date: str = req.arguments.get("start_date", "")
    end_date: str = req.arguments.get("end_date", start_date)
    service_slug: str = req.arguments.get("service_slug", "")

    if not start_date:
        return RetellToolResponse(
            result="Per cercare la disponibilità ho bisogno di una data. Quando preferisce?"
        )

    # Validate date format — must be strictly YYYY-MM-DD
    # Note: dateutil.parse is intentionally NOT used here because it accepts
    # any format (e.g. "31/03/2026"), which would pass validation but then
    # fail when sent to Cal.com which requires YYYY-MM-DD.
    import re as _re

    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", start_date):
        return RetellToolResponse(
            result="Non ho capito la data. Può ripetere nel formato giorno/mese/anno? Ad esempio: 31 marzo 2026."
        )
    try:
        from datetime import date as _date

        _date.fromisoformat(start_date)
    except ValueError:
        return RetellToolResponse(
            result="La data indicata non è valida. Può ripetere? Ad esempio: 31 marzo 2026."
        )

    service = _find_service(tenant, service_slug)
    if not service:
        if service_slug:
            return RetellToolResponse(
                result=f"Non ho trovato il servizio '{service_slug}'. Quali servizi desidera? "
                f"Servizi disponibili: {', '.join(s.name for s in tenant.services if s.is_active)}."
            )
        return RetellToolResponse(
            result="Non ci sono servizi disponibili al momento. Può riprovare più tardi?"
        )

    # Internal scheduler — no Cal.com
    from datetime import date as _date

    try:
        date_from = _date.fromisoformat(start_date)
        date_to = _date.fromisoformat(end_date) if end_date else date_from
    except ValueError:
        return RetellToolResponse(result="La data indicata non è valida. Può ripetere?")

    slots = await _scheduler.get_available_slots(
        tenant_id=tenant.id,
        service_id=service.id,
        service_duration_min=service.duration_min or 30,
        slot_interval_min=getattr(service, "slot_interval_min", None),
        timezone_str=tenant.timezone or "Europe/Rome",
        date_from=date_from,
        date_to=date_to,
    )
    if not slots:
        return RetellToolResponse(
            result=f"Non ci sono disponibilità per {service.name} nel periodo selezionato. Vuole che cerchi in un altro periodo?"
        )

    formatted = _format_slots_for_voice(slots[:5])
    return RetellToolResponse(
        result=f"Ho trovato questi appuntamenti disponibili per {service.name}: {formatted}."
    )


async def _handle_reserve_slot(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """
    Replaces Make scenario C.
    1. Calls Cal.com to create a temporary slot hold.
    2. Persists a Reservation record in our DB so create_booking can find it.
    """
    slot_start: str = req.arguments.get("slot_start", "")
    service_slug: str = req.arguments.get("service_slug", "")
    session_id: str = req.call.call_id

    if not slot_start:
        return RetellToolResponse(result="Quale orario desidera prenotare?")

    # Validate slot_start format — must be a parseable datetime
    try:
        from dateutil import parser as dtparser

        dtparser.parse(slot_start)
    except Exception:
        return RetellToolResponse(
            result="Non ho capito l'orario. Può ripetere indicando data e ora? Ad esempio: 31 marzo alle 9."
        )

    service = _find_service(tenant, service_slug)
    if not service:
        if service_slug:
            return RetellToolResponse(
                result=f"Non ho trovato il servizio '{service_slug}'. "
                f"Servizi disponibili: {', '.join(s.name for s in tenant.services if s.is_active)}."
            )
        return RetellToolResponse(result="Nessun servizio disponibile. Può riprovare più tardi?")

    # Internal scheduler — no Cal.com
    # 1. Parse and validate slot_start
    try:
        start_dt = _dtparser.parse(slot_start)
        if start_dt.tzinfo is None:
            tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
            start_dt = tz.localize(start_dt)
        start_dt_utc = start_dt.astimezone(UTC)
    except Exception:
        return RetellToolResponse(
            result="Non ho capito l'orario. Può ripetere indicando data e ora? Ad esempio: 31 marzo alle 9."
        )

    duration = service.duration_min or 30
    end_dt_utc = start_dt_utc + timedelta(minutes=duration)

    # 2. Verify slot is within configured schedule AND free from conflicts
    is_in_schedule = await _scheduler.check_slot_in_schedule(
        tenant_id=tenant.id,
        slot_start=start_dt_utc,
        slot_end=end_dt_utc,
        timezone_str=tenant.timezone or "Europe/Rome",
    )
    if not is_in_schedule:
        return RetellToolResponse(
            result=(
                f"Mi dispiace, quello orario non è disponibile per {service.name}. "
                "Vuole che cerchi gli orari disponibili?"
            )
        )

    # Fast-path conflict check (UX shortcut). Authoritative check below
    # runs under the advisory lock.
    is_free = await _scheduler.check_slot_available(
        tenant_id=tenant.id,
        slot_start=start_dt_utc,
        slot_end=end_dt_utc,
        exclude_session_id=session_id,
    )
    if not is_free:
        return RetellToolResponse(
            result="Mi dispiace, quello slot non è più disponibile. Vuole che cerchi un altro orario?"
        )

    # 3. Persist Reservation in DB — Fix C3: TOCTOU-safe via pg_advisory_xact_lock.
    import hashlib as _hashlib
    import uuid as _uuid_mod

    from sqlalchemy import and_ as _and_
    from sqlalchemy import text as _text

    _lock_key = int.from_bytes(
        _hashlib.sha256(f"{tenant.id}:{start_dt_utc.isoformat()}".encode()).digest()[:8],
        "big",
        signed=True,
    )

    async with get_session(tenant_id=tenant.id) as session:
        await session.execute(_text("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key})

        # Authoritative re-check inside the lock.
        _now_utc = datetime.now(UTC)
        _booking_conflict = (
            await session.execute(
                select(Booking.id)
                .where(
                    _and_(
                        Booking.tenant_id == tenant.id,
                        Booking.status.in_(["confirmed", "reserved", "pending_approval"]),
                        Booking.start_iso_utc < end_dt_utc,
                        Booking.end_iso_utc > start_dt_utc,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if _booking_conflict is not None:
            return RetellToolResponse(
                result="Mi dispiace, quello slot non è più disponibile. Vuole che cerchi un altro orario?"
            )

        _resv_conflict = (
            await session.execute(
                select(Reservation.id)
                .where(
                    _and_(
                        Reservation.tenant_id == tenant.id,
                        Reservation.status == "active",
                        Reservation.expires_at > _now_utc,
                        Reservation.session_id != session_id,
                        Reservation.start_iso_utc < end_dt_utc,
                        Reservation.end_iso_utc > start_dt_utc,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if _resv_conflict is not None:
            return RetellToolResponse(
                result="Mi dispiace, quello slot non è più disponibile. Vuole che cerchi un altro orario?"
            )

        db_res = Reservation(
            tenant_id=tenant.id,
            service_id=service.id,
            reservation_uid=str(_uuid_mod.uuid4()),
            start_iso_utc=start_dt_utc,
            end_iso_utc=end_dt_utc,
            session_id=session_id,
            expires_at=_now_utc + timedelta(minutes=15),
            status="active",
        )
        session.add(db_res)

    time_display = _format_slot_for_voice(start_dt_utc.isoformat(), tenant.timezone)
    return RetellToolResponse(
        result=(
            f"Ho riservato lo slot {time_display}. "
            "Per confermare ho bisogno del suo nome e cognome. Come si chiama?"
        )
    )


async def _handle_create_booking(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """
    Replaces Make scenarios D and N.

    If tenant.feature_owner_approval is True:
      - Booking is created with status="pending_approval"
      - Owner gets a WhatsApp with approve/reject links
      - Patient is told to wait for confirmation
      - Auto-confirm/cancel handled by CRON worker (scenario H)

    If feature_owner_approval is False:
      - Booking is confirmed immediately
      - Patient gets WhatsApp confirmation
    """
    import secrets
    from datetime import timedelta

    patient_name: str = req.arguments.get("patient_name", "")
    patient_phone: str = req.arguments.get("patient_phone", "") or req.call.from_number or ""
    patient_notes: str = req.arguments.get("notes", "")
    session_id: str = req.call.call_id

    if not patient_name:
        return RetellToolResponse(result="Come si chiama il paziente?")

    # 1. Look up active Reservation for this call
    async with get_session(tenant_id=tenant.id) as session:
        stmt = (
            select(Reservation)
            .where(
                Reservation.session_id == session_id,
                Reservation.tenant_id == tenant.id,
                Reservation.status == "active",
            )
            .order_by(Reservation.created_at.desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        db_reservation = result.scalar_one_or_none()

    if not db_reservation:
        return RetellToolResponse(
            result="Non trovo la prenotazione da confermare. Vuole che ricominci con la scelta dello slot?"
        )

    # 2. Find the service
    service = next((s for s in tenant.services if s.id == db_reservation.service_id), None)
    if not service:
        logger.error("create_booking_service_not_found", service_id=str(db_reservation.service_id))
        return RetellToolResponse(result="Mi dispiace, errore di configurazione. Riprovo.")

    # 3. Internal booking — no Cal.com needed
    # Generate internal booking reference
    import uuid as _uuid_mod

    ext_uid = f"VX-{str(_uuid_mod.uuid4())[:8].upper()}"

    # 4. Determine initial status based on feature flag
    needs_approval = tenant.feature_owner_approval and bool(tenant.owner_phone)
    initial_status = "pending_approval" if needs_approval else "confirmed"
    timeout_hours = tenant.owner_approval_timeout_hours or 2

    # Generate approval token and URLs if needed
    approval_token = secrets.token_urlsafe(32) if needs_approval else None
    approval_expires = (
        datetime.now(UTC) + timedelta(hours=timeout_hours) if needs_approval else None
    )
    base_url = settings.api_base_url.rstrip("/")
    approve_url = (
        f"{base_url}/v1/webhook/owner-approval"
        f"?token={approval_token}&action=approve&tid={tenant.id}"
        if needs_approval
        else None
    )
    reject_url = (
        f"{base_url}/v1/webhook/owner-approval"
        f"?token={approval_token}&action=reject&tid={tenant.id}"
        if needs_approval
        else None
    )

    # 5. Save Booking record + mark Reservation as used.
    # Fix C6: idempotency_key derived from (session_id, reservation_id).
    # Same Retell call_id retried for the same reservation → idempotent
    # success (recover existing booking). New reservation (after a slot
    # change) yields a different key, so it does not collide.
    from sqlalchemy.exc import IntegrityError as _IntegrityError

    idempotency_key = f"booking:{session_id}:{db_reservation.id}"
    saved_booking = None
    try:
        async with get_session(tenant_id=tenant.id) as session:
            booking = Booking(
                tenant_id=tenant.id,
                service_id=db_reservation.service_id,
                status=initial_status,
                external_booking_uid=ext_uid,
                idempotency_key=idempotency_key,
                start_iso_utc=db_reservation.start_iso_utc,
                end_iso_utc=db_reservation.end_iso_utc,
                patient_name=patient_name,
                patient_phone=patient_phone,
                patient_notes=patient_notes,
                channel="retell",
                session_id=session_id,
                owner_approval_status="pending" if needs_approval else None,
                owner_approval_token=approval_token,
                owner_approval_expires_at_utc=approval_expires,
            )
            session.add(booking)
            await session.execute(
                update(Reservation).where(Reservation.id == db_reservation.id).values(status="used")
            )
    except _IntegrityError as exc:
        logger.info(
            "create_booking_idempotent_retry",
            session_id=session_id,
            reservation_id=str(db_reservation.id),
            tenant_id=str(tenant.id),
            error=type(exc).__name__,
        )
        async with get_session(tenant_id=tenant.id) as session:
            result = await session.execute(
                select(Booking).where(Booking.idempotency_key == idempotency_key)
            )
            saved_booking = result.scalar_one_or_none()
        if saved_booking is None:
            raise

    # 6. Fire notifications (fire-and-forget — never block the voice call)
    try:
        from app.workers.registry import enqueue_job

        if saved_booking is None:
            async with get_session(tenant_id=tenant.id) as session:
                result = await session.execute(
                    select(Booking).where(Booking.idempotency_key == idempotency_key)
                )
                saved_booking = result.scalar_one_or_none()

        if saved_booking:
            if needs_approval:
                # Notify owner via WhatsApp with approve/reject links
                await enqueue_job(
                    "send_owner_approval_request",
                    booking_id=str(saved_booking.id),
                    approve_url=approve_url,
                    reject_url=reject_url,
                )
            elif patient_phone:
                # Confirm immediately to patient
                await enqueue_job("send_booking_confirmation", booking_id=str(saved_booking.id))
    except Exception as exc:
        logger.error("notification_enqueue_failed", error=str(exc))

    # 7. Calendar sync (fire-and-forget) — Google + Microsoft
    if saved_booking:
        try:
            await _scheduler.write_booking_to_google_calendar(tenant.id, saved_booking.id)
        except Exception as exc:
            logger.warning("google_write_booking_failed", error=str(exc))
        try:
            await _scheduler.write_booking_to_microsoft_calendar(tenant.id, saved_booking.id)
        except Exception as exc:
            logger.warning("microsoft_write_booking_failed", error=str(exc))

    # 8. Build voice response
    if needs_approval:
        time_display = _format_slot_for_voice(
            db_reservation.start_iso_utc.isoformat(), tenant.timezone
        )
        return RetellToolResponse(
            result=(
                f"Grazie {patient_name}, la sua richiesta per {time_display} è stata registrata. "
                f"Lo studio la contatterà entro {timeout_hours} ore per confermare l'appuntamento. "
                f"{'Riceverà un messaggio WhatsApp di conferma o disdetta. ' if patient_phone else ''}"
                "C'è altro in cui posso aiutarla?"
            )
        )

    short_ref = ext_uid[:8].upper()
    return RetellToolResponse(
        result=(
            f"Perfetto, {patient_name}! Prenotazione confermata per "
            f"{_format_slot_for_voice(db_reservation.start_iso_utc.isoformat(), tenant.timezone)}. "
            f"Riferimento: {short_ref}. "
            f"{'Le invieremo un messaggio WhatsApp di conferma. ' if patient_phone else ''}"
            "C'è altro in cui posso aiutarla?"
        )
    )


async def _handle_join_waitlist(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """
    Scenario J — adds patient to waitlist when no slots available.

    Parameters from LLM:
    - patient_name: required
    - patient_phone: optional (fallback to from_number)
    - requested_date_from: YYYY-MM-DD — earliest acceptable date
    - requested_date_to: YYYY-MM-DD — latest acceptable date (optional)
    """
    from datetime import timedelta

    from app.models.tenant import WaitlistEntry

    patient_name: str = req.arguments.get("patient_name", "").strip()
    patient_phone: str = req.arguments.get("patient_phone", "") or req.call.from_number or ""
    date_from_str: str = req.arguments.get("requested_date_from", "")
    date_to_str: str = req.arguments.get("requested_date_to", "")
    service_slug: str = req.arguments.get("service_slug", "")
    session_id: str = req.call.call_id

    if not tenant.feature_waitlist:
        return RetellToolResponse(
            result="Mi dispiace, la lista d'attesa non è attiva per questo studio."
        )

    if not patient_name:
        return RetellToolResponse(
            result="Per la lista d'attesa ho bisogno del suo nome. Come si chiama?"
        )

    if not date_from_str:
        return RetellToolResponse(result="Da quando è disponibile? Mi indichi la prima data utile.")

    try:
        date_from = _dtparser.parse(date_from_str).date()
    except Exception:
        return RetellToolResponse(
            result="Non ho capito la data. Può ripetere nel formato giorno/mese/anno?"
        )

    date_to = None
    if date_to_str:
        try:
            date_to = _dtparser.parse(date_to_str).date()
        except Exception:
            date_to = None

    service = _find_service(tenant, service_slug)
    if not service:
        return RetellToolResponse(
            result="Servizio non trovato. Può specificare quale servizio desidera?"
        )

    # Entry expires after 30 days by default
    expires_at = date_from + timedelta(days=30)

    async with get_session(tenant_id=tenant.id) as session:
        entry = WaitlistEntry(
            tenant_id=tenant.id,
            service_id=service.id,
            patient_name=patient_name,
            patient_phone=patient_phone,
            requested_date_from=date_from,
            requested_date_to=date_to,
            status="waiting",
            session_id=session_id,
            expires_at=expires_at,
        )
        session.add(entry)

    logger.info(
        "waitlist_entry_created",
        tenant_id=str(tenant.id),
        patient_name=patient_name,
        date_from=str(date_from),
    )

    return RetellToolResponse(
        result=(
            f"Perfetto, {patient_name}. L'ho aggiunta alla lista d'attesa per {service.name} "
            f"a partire dal {date_from.strftime('%d/%m/%Y')}. "
            f"La contatteremo via WhatsApp non appena si libera uno slot. "
            "C'è altro in cui posso aiutarla?"
        )
    )


async def _handle_cancel_booking(
    req: RetellToolRequest, tenant: TenantWithServices
) -> RetellToolResponse:
    """
    Replaces Make scenario G.

    Users never know the Cal.com UID. We look up the booking in our DB
    by patient_name and/or appointment_date, then use external_booking_uid
    to cancel on Cal.com.

    Parameters from LLM:
    - patient_name: name of the patient (required)
    - appointment_date: YYYY-MM-DD of the appointment (optional but helps narrow)
    - reason: cancellation reason (optional)
    """
    from sqlalchemy import Date as SADate
    from sqlalchemy import and_, cast

    patient_name: str = req.arguments.get("patient_name", "").strip()
    appointment_date: str = req.arguments.get("appointment_date", "").strip()

    if not patient_name:
        return RetellToolResponse(
            result="Per cancellare ho bisogno del nome del paziente. Come si chiama?"
        )

    # 1. Look up booking in our DB by patient name (case-insensitive)
    async with get_session(tenant_id=tenant.id) as session:
        filters = [
            Booking.tenant_id == tenant.id,
            Booking.status.in_(["confirmed", "pending_approval"]),
            Booking.patient_name.ilike(f"%{patient_name}%"),
        ]
        if appointment_date:
            try:
                target_date = _dtparser.parse(appointment_date).date()
                filters.append(cast(Booking.start_iso_utc, SADate) == target_date)
            except Exception:
                pass  # ignore unparseable date, search by name only

        result = await session.execute(
            select(Booking).where(and_(*filters)).order_by(Booking.start_iso_utc.desc()).limit(1)
        )
        booking = result.scalar_one_or_none()

    if not booking:
        return RetellToolResponse(
            result=(
                f"Non ho trovato prenotazioni confermate per {patient_name}. "
                "Può verificare il nome o la data e riprovare?"
            )
        )

    # 2. Internal cancel — update DB only (+ Google Calendar if integrated)
    google_uid = (
        booking.external_booking_uid
        if (
            booking.external_booking_uid and booking.external_booking_uid.startswith("VX-") is False
        )
        else None
    )

    # 3. Update our DB
    async with get_session(tenant_id=tenant.id) as session:
        await session.execute(
            update(Booking).where(Booking.id == booking.id).values(status="cancelled")
        )

    # Calendar: delete event from whichever provider wrote it
    if google_uid:
        try:
            await _scheduler.delete_booking_from_google_calendar(tenant.id, google_uid)
        except Exception as exc:
            logger.warning("google_cancel_failed", error=str(exc))
        try:
            await _scheduler.delete_booking_from_microsoft_calendar(tenant.id, google_uid)
        except Exception as exc:
            logger.warning("microsoft_cancel_failed", error=str(exc))

    # Format date for confirmation
    date_it = (
        _format_slot_for_voice(booking.start_iso_utc.isoformat()) if booking.start_iso_utc else ""
    )
    # Trigger K1 — check waitlist for the freed slot
    if tenant.feature_waitlist and booking.start_iso_utc:
        try:
            from app.workers.registry import enqueue_job

            await enqueue_job(
                "waitlist_check",
                tenant_id=str(tenant.id),
                service_id=str(booking.service_id),
                freed_slot_start=booking.start_iso_utc.isoformat(),
            )
        except Exception as exc:
            logger.error("waitlist_trigger_failed", error=str(exc))

    return RetellToolResponse(
        result=(
            f"Fatto! La prenotazione di {patient_name}"
            f"{' per ' + date_it if date_it else ''} è stata cancellata. "
            "Desidera prenotare per un'altra data?"
        )
    )


# ── Helpers ───────────────────────────────────────────────────────────────────


def _find_service(tenant: TenantWithServices, slug: str) -> Any | None:
    """Find active service by slug.

    - If slug is provided: return matching service or None (no fallback).
    - If slug is empty: return first active service as fallback.
    This prevents silently using the wrong service when slug is wrong or missing.
    """
    active = [s for s in tenant.services if s.is_active]
    if not active:
        return None
    if slug:
        return next((s for s in active if s.slug == slug), None)
    # No slug provided — use first active service
    return active[0]


def _format_slots_for_voice(slots: list[dict[str, Any]]) -> str:
    """Convert Cal.com slot list to natural Italian speech."""
    rome = _pytz.timezone("Europe/Rome")
    days_it = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
    months_it = [
        "",
        "Gennaio",
        "Febbraio",
        "Marzo",
        "Aprile",
        "Maggio",
        "Giugno",
        "Luglio",
        "Agosto",
        "Settembre",
        "Ottobre",
        "Novembre",
        "Dicembre",
    ]

    formatted = []
    for slot in slots:
        try:
            # Cal.com v2 uses "start" key, not "time"
            dt = _dtparser.parse(slot.get("start") or slot.get("time", "")).astimezone(rome)
            formatted.append(
                f"{days_it[dt.weekday()]} {dt.day} {months_it[dt.month]} alle {dt.strftime('%H:%M')}"
            )
        except Exception:  # noqa: S112 — malformed slot must not abort the loop
            continue
    if len(formatted) == 1:
        return formatted[0]
    return ", ".join(formatted[:-1]) + " e " + formatted[-1]


def _format_slot_for_voice(slot_iso: str, tz: str = "Europe/Rome") -> str:
    """Format a single ISO datetime for spoken Italian."""
    try:
        rome = _pytz.timezone(tz)
        dt = _dtparser.parse(slot_iso).astimezone(rome)
        days = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
        months = [
            "",
            "gennaio",
            "febbraio",
            "marzo",
            "aprile",
            "maggio",
            "giugno",
            "luglio",
            "agosto",
            "settembre",
            "ottobre",
            "novembre",
            "dicembre",
        ]
        return f"{days[dt.weekday()]} {dt.day} {months[dt.month]} alle {dt.strftime('%H:%M')}"
    except Exception:
        return slot_iso
