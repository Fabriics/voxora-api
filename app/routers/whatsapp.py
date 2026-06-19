"""
WhatsApp Inbound Adapter — Architettura A.

Riceve messaggi in entrata da Meta Cloud API, mantiene la sessione conversazionale
in Redis, chiama lo stesso engine Claude di chat.py, risponde via Meta Graph API.

FLUSSO:
  Paziente → WhatsApp → Meta Cloud API → POST /v1/whatsapp/webhook
    → carica sessione Redis → Claude + tool calls → risposta testuale
    → Twilio API → WhatsApp → Paziente

IDENTIFICAZIONE TENANT:
  Il campo "To" del webhook Twilio contiene il numero WhatsApp dello studio
  (es. whatsapp:+39...). Viene usato per risolvere il tenant via to_number.

SESSION STORAGE (Redis):
  key: wa:session:{to_number}:{from_number}
  TTL: 30 minuti dall'ultimo messaggio
  value: JSON con history, session_id, last_active

PARITÀ FEATURE con chat.py:
  ✅ get_availability → lista slot numerata (1-5)
  ✅ reserve_slot → con check orari apertura + conflitti
  ✅ create_booking → owner approval, WhatsApp conferma, Google Calendar
  ✅ cancel_booking → Google Calendar delete, waitlist trigger
  ✅ join_waitlist → feature-gated
  ✅ Rate limiting per sessione
  ✅ Signature HMAC Twilio
  ✅ Stesso system prompt Sofia adattato per testo
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytz as _pytz
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking, WhatsAppMessage
from app.services import meta_whatsapp as wa_service
from app.services.sofia_schedule import is_sofia_active_now
from app.services.tenant import TenantWithServices, get_tenant

logger = get_logger(__name__)
router = APIRouter(tags=["whatsapp"])

# ── Constants ─────────────────────────────────────────────────────────────────
SESSION_TTL_SECONDS = 1800  # 30 minuti di inattività resetta la sessione
MAX_HISTORY = 20  # messaggi massimi nella history
MAX_TOKENS = 2048
CHAT_MODEL = "claude-sonnet-4-5"
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"

# Max msg/ora per numero — anti-spam
RATE_LIMIT_PER_HOUR = 60

# Auto-reply per modalità owned_by_voxora quando Sofia è OFF
DEFAULT_OFF_MESSAGE = (
    "Buongiorno! La nostra assistente automatica è momentaneamente non disponibile. "
    "Le risponderemo appena possibile."
)

# Cache in-process per lookup phone_number_id → TenantWithServices (TTL 60s)
_wa_phone_cache: dict[str, tuple[float, TenantWithServices | None]] = {}
_WA_PHONE_CACHE_TTL = 60.0


# ══════════════════════════════════════════════════════════════════════════════
#  WHATSAPP MESSAGE LOGGER
# ══════════════════════════════════════════════════════════════════════════════


async def _log_wa_message(
    *,
    tenant_id: uuid.UUID,
    direction: str,  # 'inbound' | 'outbound'
    from_number: str,
    to_number: str,
    body: str,
    sent_by: str,  # 'patient' | 'sofia' | 'human'
    meta_message_id: str | None = None,
) -> None:
    """
    Persist a WhatsApp message to the whatsapp_messages log table.

    Fire-and-forget: errors are logged but never propagate to the caller.
    Duplicate wamid (meta_message_id) is silently ignored via ON CONFLICT DO NOTHING.
    """
    try:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        async with get_session(tenant_id=tenant_id) as session:
            stmt = pg_insert(WhatsAppMessage).values(
                tenant_id=tenant_id,
                direction=direction,
                from_number=from_number,
                to_number=to_number,
                body=body,
                sent_by=sent_by,
                meta_message_id=meta_message_id,
            )
            # Dedup: if wamid already logged, skip silently
            if meta_message_id:
                stmt = stmt.on_conflict_do_nothing(index_elements=["meta_message_id"])
            await session.execute(stmt)
            await session.commit()
    except Exception as exc:
        logger.error("wa_log_failed", direction=direction, error=repr(exc))


# ══════════════════════════════════════════════════════════════════════════════
#  TENANT LOOKUP BY META PHONE NUMBER ID
# ══════════════════════════════════════════════════════════════════════════════


async def _lookup_tenant_by_wa_phone_id(phone_number_id: str) -> TenantWithServices | None:
    """
    Resolve tenant from Meta phone_number_id with 60-second in-process cache.

    Checks clients.meta_phone_number_id = phone_number_id AND whatsapp_enabled = true.
    Returns None if no matching active tenant found.
    """
    import time as _time_mod

    from app.models.tenant import Client as _Client

    cached_ts, cached_val = _wa_phone_cache.get(phone_number_id, (0.0, None))
    if _time_mod.monotonic() - cached_ts < _WA_PHONE_CACHE_TTL:
        return cached_val

    try:
        async with get_session() as session:
            stmt = (
                select(_Client)
                .where(_Client.meta_phone_number_id == phone_number_id)
                .where(_Client.whatsapp_enabled.is_(True))
                .where(_Client.is_active.is_(True))
            )
            result = await session.execute(stmt)
            client = result.scalar_one_or_none()

        if client is None:
            _wa_phone_cache[phone_number_id] = (_time_mod.monotonic(), None)
            return None

        tenant = await get_tenant(to_number=client.to_number)
        _wa_phone_cache[phone_number_id] = (_time_mod.monotonic(), tenant)
        return tenant

    except Exception as exc:
        logger.error("wa_phone_lookup_failed", phone_number_id=phone_number_id, error=repr(exc))
        return None


def _invalidate_wa_phone_cache(phone_number_id: str | None = None) -> None:
    """Invalidate the phone_number_id → tenant cache. Called after connect/disconnect."""
    if phone_number_id:
        _wa_phone_cache.pop(phone_number_id, None)
    else:
        _wa_phone_cache.clear()


# ══════════════════════════════════════════════════════════════════════════════
#  MAIN WEBHOOK
# ══════════════════════════════════════════════════════════════════════════════


@router.get(
    "/whatsapp/webhook",
    summary="Meta webhook verification",
)
async def whatsapp_verify(request: Request) -> PlainTextResponse:
    """
    Meta chiama questo endpoint in GET per verificare il webhook.
    Risponde con hub.challenge se il verify_token corrisponde.
    """
    params = dict(request.query_params)
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge") or ""
    expected = getattr(settings, "meta_wa_verify_token", "") or ""
    if mode == "subscribe" and token == expected:
        logger.info("meta_webhook_verified")
        return PlainTextResponse(content=challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Forbidden")


@router.post(
    "/whatsapp/webhook",
    summary="Meta WhatsApp Cloud API inbound webhook",
)
async def whatsapp_incoming(request: Request) -> JSONResponse:
    """
    Riceve messaggi WhatsApp inbound da Meta Cloud API.
    Meta manda JSON — nessun Form, nessun python-multipart.
    Risponde 200 immediatamente, elabora in background.
    """
    # 1. Verifica firma X-Hub-Signature-256
    body_bytes = await request.body()
    _verify_meta_signature(body_bytes, request.headers.get("X-Hub-Signature-256", ""))

    # 2. Parse payload
    try:
        payload = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    # 3. Estrai messaggio dal payload Meta
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages", [])
            if not messages:
                continue

            metadata = value.get("metadata", {})
            phone_number_id = metadata.get("phone_number_id", "")
            display_number = metadata.get("display_phone_number", "")

            for msg in messages:
                from_number = "+" + msg.get("from", "").lstrip("+")
                msg_type = msg.get("type", "")
                msg_id = msg.get("id", "")

                # E.164 validation — reject malformed numbers before any processing.
                # Format: + followed by 1-15 digits (ITU-T E.164), first digit non-zero.
                if not re.match(r"^\+[1-9]\d{6,14}$", from_number):
                    logger.warning("wa_invalid_phone_format", from_number_masked=from_number[:4] + "***")
                    continue

                # Solo messaggi testo
                if msg_type != "text":
                    logger.info("meta_wa_non_text", type=msg_type)
                    continue

                body_text = msg.get("text", {}).get("body", "").strip()
                if not body_text:
                    continue

                logger.info(
                    "meta_wa_inbound",
                    from_redacted="[REDACTED]",
                    phone_number_id=phone_number_id,
                    msg_id=msg_id,
                )

                # Gestione STOP / opt-out
                stop_words = {"stop", "annulla", "cancella", "disiscriviti", "basta", "fine"}
                if body_text.lower() in stop_words:
                    await _reset_session(from_number, phone_number_id)
                    continue

                # Risolvi tenant da phone_number_id Meta (con cache 60s).
                # Controlla whatsapp_enabled=True: tenant senza WhatsApp attivo
                # vengono ignorati senza log di errore.
                tenant = await _lookup_tenant_by_wa_phone_id(phone_number_id)
                if not tenant:
                    logger.warning(
                        "meta_wa_tenant_not_found",
                        phone_number_id=phone_number_id,
                    )
                    continue

                tenant_slug = tenant.slug

                # Log inbound message (fire-and-forget — non blocca la risposta)
                await _log_wa_message(
                    tenant_id=tenant.id,
                    direction="inbound",
                    from_number=from_number,
                    to_number=display_number,
                    body=body_text,
                    sent_by="patient",
                    meta_message_id=msg_id or None,
                )

                # Sofia active check — branching per modalità
                is_active, reason = is_sofia_active_now(tenant, channel="whatsapp")
                if not is_active:
                    if tenant.whatsapp_owned_by == "voxora":
                        # Numero Voxora-owned: il cliente non ha l'app, manda auto-reply.
                        off_msg = tenant.sofia_whatsapp_off_message or DEFAULT_OFF_MESSAGE
                        try:
                            await _send_whatsapp(
                                to=from_number,
                                from_number=display_number,
                                text=off_msg,
                                tenant_slug=tenant_slug,
                                tenant_id=tenant.id,
                                sent_by="sofia",
                            )
                        except Exception as exc:
                            logger.error("wa_off_reply_failed", error=repr(exc))
                        logger.info(
                            "whatsapp_sofia_off_auto_reply",
                            tenant_id=str(tenant.id),
                            reason=reason,
                        )
                    else:
                        # Coexistence (BYO): il cliente vede il messaggio nella sua app.
                        # Niente auto-reply, niente Sofia.
                        logger.info(
                            "whatsapp_sofia_off_coexistence",
                            tenant_id=str(tenant.id),
                            reason=reason,
                        )
                    continue

                # ── INTERCETTA RISPOSTE AUTOMATICHE (reminder / feedback) ────
                # Si fa DOPO la risoluzione tenant per garantire l'isolamento
                # cross-tenant: lo stesso paziente può avere booking in tenant
                # diversi e il "1" deve agire solo sul booking del tenant
                # corrente.
                intercepted = await _intercept_automated_reply(
                    from_number=from_number,
                    body=body_text,
                    tenant_id=tenant.id,
                )
                if intercepted:
                    logger.info(
                        "wa_auto_reply_handled",
                        type=intercepted,
                        from_redacted="[REDACTED]",
                        tenant_id=str(tenant.id),
                    )
                    continue

                # Rate limiting
                if not await _check_rate_limit(from_number):
                    continue

                # Fix C9: durable enqueue instead of asyncio.create_task.
                # We do NOT pre-load Meta credentials here — the worker reloads
                # them from Key Vault, so they never enter the Redis queue.
                #
                # Note: we deliberately bypass `registry.enqueue_job` because
                # that helper swallows enqueue errors (it's tuned for the
                # voice path where dropping a notification is preferable to
                # 5xx-ing the call). For the WhatsApp webhook we'd rather let
                # Meta retry than silently lose the message.
                try:
                    import arq

                    redis_settings = arq.connections.RedisSettings.from_dsn(settings.redis_url)
                    redis_pool = await arq.create_pool(redis_settings)
                    try:
                        await redis_pool.enqueue_job(
                            "process_whatsapp_message",
                            from_number=from_number,
                            to_number=display_number,
                            body=body_text,
                            message_sid=msg_id,
                            tenant_slug=tenant_slug,
                        )
                    finally:
                        await redis_pool.aclose()
                    logger.info(
                        "wa_enqueued",
                        sid=msg_id,
                        tenant_slug=tenant_slug,
                    )
                except Exception as exc:
                    logger.error(
                        "wa_enqueue_failed",
                        error=repr(exc),
                        sid=msg_id,
                        tenant_slug=tenant_slug,
                    )
                    # 503 → Meta retries; better than silently dropping.
                    raise HTTPException(
                        status_code=503,
                        detail="Message queue unavailable; please retry.",
                    )

    return JSONResponse({"status": "ok"})


# ══════════════════════════════════════════════════════════════════════════════
#  AUTOMATED REPLY INTERCEPTOR — reminder (1/2) e feedback (1-5)
# ══════════════════════════════════════════════════════════════════════════════


async def _intercept_automated_reply(
    from_number: str,
    body: str,
    tenant_id: uuid.UUID,
) -> str | None:
    """
    Se il paziente ha ricevuto un reminder recente e la sua risposta è 1 o 2,
    la processiamo direttamente senza coinvolgere Claude.

    Fix C2: il filtro tenant_id è obbligatorio. Lo stesso patient_phone può
    esistere in più tenant; senza filtro, il "1" del paziente del tenant A
    poteva confermare il booking del tenant B.

    Returns:
        "reminder" se era una risposta al reminder (1=conferma, 2=cancella)
        None se non è una risposta automatica
    """
    # Note: `get_session` and `Booking` are imported at module level. We do
    # NOT re-import here because that shadows the module symbol and breaks
    # monkeypatching in unit tests (Fix C2 test suite).
    from datetime import datetime

    from sqlalchemy import select

    stripped = body.strip()
    # Accetta "1", "2", "1.", "1)", " 1 ", ecc.
    if not stripped or len(stripped) > 3:
        return None
    digit = "".join(c for c in stripped if c.isdigit())
    if not digit or not digit.isdigit():
        return None
    num = int(digit)

    now = datetime.now(UTC)
    recent_reminder = now - timedelta(hours=26)  # reminder va a 24h prima

    # ── Risposta reminder (1=conferma, 2=cancella) ─────────────────────────
    if num in (1, 2):
        # Fix C2: get_session(tenant_id=...) attiva RLS; in più filtriamo
        # esplicitamente per tenant_id come difesa in profondità.
        async with get_session(tenant_id=tenant_id) as session:
            stmt = (
                select(Booking)
                .where(Booking.tenant_id == tenant_id)
                .where(Booking.patient_phone == from_number)
                .where(Booking.reminder_sent_at.isnot(None))
                .where(Booking.reminder_sent_at >= recent_reminder)
                .where(Booking.status == "confirmed")
                .where(Booking.start_iso_utc > now)
                .order_by(Booking.reminder_sent_at.desc())
                .limit(1)
            )
            booking = (await session.execute(stmt)).scalar_one_or_none()

        if booking:
            from app.workers.reminder import _process_reply

            action = "confirm" if num == 1 else "cancel"
            await _process_reply(from_number, action, tenant_id=tenant_id)
            return "reminder"

    return None


# ══════════════════════════════════════════════════════════════════════════════
#  CORE PROCESSING
# ══════════════════════════════════════════════════════════════════════════════


async def _process_and_reply(
    from_number: str,
    to_number: str,
    body: str,
    tenant: TenantWithServices,
    message_sid: str,
    wa_creds: dict | None = None,
) -> None:
    """
    Elabora il messaggio, chiama Claude, risponde via Twilio.
    Eseguito in background per rispettare il timeout Twilio di 10s.
    """
    try:
        # 1. Carica/crea sessione Redis
        session_data = await _load_session(from_number, to_number)
        session_id = session_data["session_id"]
        history = session_data["history"]
        is_new_session = session_data.get("is_new", False)

        # 2. Greeting per nuove sessioni — integrato nel system prompt,
        # NON inviato come messaggio separato (evita doppio bubble UX).
        # Il modello lo include nella prima risposta; fallback applicato
        # post-loop se per qualche motivo il modello non saluta.
        new_session_greeting = _build_greeting(tenant) if is_new_session else ""

        # 3. Aggiungi messaggio utente alla history
        history.append({"role": "user", "content": body})

        # 4. Patient history lookup — WhatsApp ha sempre il numero del paziente
        patient_history_block = ""
        if getattr(tenant, "feature_patient_recognition", True):
            try:
                from app.services.patient_history import (
                    lookup_patient_by_phone,
                    render_patient_context_block,
                )

                patient_history = await lookup_patient_by_phone(tenant.id, from_number)
                if patient_history:
                    patient_history_block = render_patient_context_block(
                        patient_history, timezone_str=tenant.timezone or "Europe/Rome"
                    )
            except Exception as _exc:
                logger.warning("patient_history_lookup_failed", error=repr(_exc))

        # 5. System prompt WhatsApp-ottimizzato
        system_prompt = _build_system_prompt(
            tenant,
            patient_history_block=patient_history_block,
            new_session_greeting=new_session_greeting,
        )

        # 5. Loop Claude con tool calls
        # Fix R2: passa from_number per filtro phone in cancel_booking
        response_text, slot_options, booking_card, show_waitlist = await _run_claude_loop(
            system=system_prompt,
            messages=history[-MAX_HISTORY:],
            tenant=tenant,
            session_id=session_id,
            from_phone=from_number,
        )

        # 5b. Fix I: prepend identità DETERMINISTICO (non più fallback).
        # Se nuova sessione, l'identità "Buongiorno! Sono Sofia, l'assistente
        # virtuale di X." viene SEMPRE prependa alla response del modello.
        # Il modello (per system prompt) genera solo la parte contestuale.
        # Edge case: se per qualche motivo Sofia salutasse comunque, evitiamo
        # duplicato non prependendo (check con _saluti_validi).
        if is_new_session and response_text:
            _first = response_text.lower().lstrip()
            _saluti_validi = ("buon", "salve", "ciao", "gentile", "sono sofia", "sofia,")
            if not _first.startswith(_saluti_validi):
                _identity = _build_identity_prefix(tenant)
                response_text = f"{_identity}{response_text}"
                logger.info(
                    "whatsapp_identity_prepended",
                    session_id=session_id,
                    sid=message_sid,
                )
            else:
                logger.info(
                    "whatsapp_identity_skip_already_greeted",
                    session_id=session_id,
                    sid=message_sid,
                )

        # 6. Formatta risposta per WhatsApp (testo puro) con soppressione picker duplicato
        prev_slot_options = session_data.get("last_slot_options")
        wa_text, picker_suppressed = _format_response_for_whatsapp(
            response_text=response_text,
            slot_options=slot_options,
            booking_card=booking_card,
            show_waitlist=show_waitlist,
            last_slot_options=prev_slot_options,
            session_id=session_id,
        )

        # 6b. Calcola nuovo last_slot_options da persistere
        new_last_slot_options = prev_slot_options
        if booking_card:
            new_last_slot_options = None
        elif slot_options and not picker_suppressed:
            new_last_slot_options = _normalize_slot_options(slot_options)

        # 7. Aggiungi risposta Sofia alla history
        history.append({"role": "assistant", "content": response_text})

        # 8. Salva sessione aggiornata
        await _save_session(
            from_number,
            to_number,
            session_id,
            history,
            last_slot_options=new_last_slot_options,
        )

        # 9. Invia risposta WhatsApp
        await _send_whatsapp(
            to=from_number,
            from_number=to_number,
            text=wa_text,
            wa_creds=wa_creds,
            tenant_id=tenant.id,
            sent_by="sofia",
        )

    except Exception as exc:
        logger.error(
            "whatsapp_processing_failed",
            error=repr(exc),
            sid=message_sid,
        )
        # Risposta di fallback
        try:  # noqa: SIM105 — suppress(Exception) not safe with async context here
            await _send_whatsapp(
                to=from_number,
                from_number=to_number,
                text="Mi dispiace, si è verificato un problema tecnico. Riprova tra un momento o chiama direttamente lo studio.",
                wa_creds=wa_creds,
            )
        except Exception:
            pass


# ══════════════════════════════════════════════════════════════════════════════
#  CLAUDE ENGINE — stessa logica di chat.py
# ══════════════════════════════════════════════════════════════════════════════


async def _run_claude_loop(
    system: str,
    messages: list[dict],
    tenant: TenantWithServices,
    session_id: str,
    from_phone: str | None = None,
) -> tuple[str, list | None, dict | None, bool]:
    """
    Esegue il loop agentivo Claude → tools → risposta.
    Ritorna: (response_text, slot_options, booking_card, show_waitlist)
    """
    # Importa engine Claude da chat.py (modulo condiviso)
    # Se chat.py non è disponibile, il WhatsApp adapter non funziona
    try:
        from app.routers.chat import TOOLS, _call_claude, _execute_tool
    except ImportError as _imp_err:
        logger.error("whatsapp_chat_import_failed", error=str(_imp_err))
        raise RuntimeError("Chat engine non disponibile") from _imp_err

    slot_options = None
    booking_card = None
    show_waitlist = False
    final_text = ""
    # Fix M: cap a 5 iterazioni (precedente: 3).
    # Sonnet 4.5/4.6 a volte usa 3-4 iter per turno con picker (Sofia tende a
    # ri-verificare get_availability anche dopo scelta numerica). Cap=3 era
    # troppo stretto: causava troncamento del loop prima di end_turn -> response
    # monca/duplicata visibile all'utente. Cap=5 elimina il rischio mantenendo
    # il safety contro loop infiniti edge-case.
    max_iterations = 5

    loop_messages = [dict(m) for m in messages]

    for _ in range(max_iterations):
        response = await _call_claude(system, loop_messages, TOOLS)
        tool_calls = [b for b in response.get("content", []) if b.get("type") == "tool_use"]

        if not tool_calls:
            text_blocks = [
                b.get("text", "") for b in response.get("content", []) if b.get("type") == "text"
            ]
            final_text = " ".join(text_blocks).strip()
            break

        # Esegui tool calls
        tool_results = []
        for tc in tool_calls:
            tool_name = tc.get("name")
            result, ui = await _execute_tool(
                tool_name,
                tc.get("input", {}),
                tenant,
                session_id,
                from_phone=from_phone,
            )
            # Una volta scelto/prenotato lo slot, nascondi il picker
            if tool_name in ("reserve_slot", "create_booking"):
                slot_options = None
            if ui.get("slot_options"):
                slot_options = ui["slot_options"]
            if ui.get("booking_card"):
                booking_card = (
                    ui["booking_card"].__dict__
                    if hasattr(ui["booking_card"], "__dict__")
                    else ui["booking_card"]
                )
            if ui.get("show_waitlist_prompt"):
                show_waitlist = True

            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tc.get("id"),
                    "content": result,
                }
            )

        loop_messages.append({"role": "assistant", "content": response["content"]})
        loop_messages.append({"role": "user", "content": tool_results})

    if not final_text:
        final_text = "Mi dispiace, si è verificato un problema. Può riprovare?"

    return final_text, slot_options, booking_card, show_waitlist


# ══════════════════════════════════════════════════════════════════════════════
#  WHATSAPP TEXT FORMATTER
# ══════════════════════════════════════════════════════════════════════════════


def _normalize_slot_options(slot_options: list | None) -> list[tuple[str, str]] | None:
    """
    Normalizza slot_options in lista di tuple (label, value) ordinata.
    Usato per confronto cross-turno (rilevamento picker duplicato).
    Ritorna None se input vuoto/None.
    """
    if not slot_options:
        return None
    out: list[tuple[str, str]] = []
    for s in slot_options:
        if hasattr(s, "label") and hasattr(s, "value"):
            out.append((str(s.label), str(s.value)))
        elif isinstance(s, dict):
            out.append((str(s.get("label", "")), str(s.get("value", ""))))
        else:
            return None
    return out


def _format_response_for_whatsapp(
    response_text: str,
    slot_options: list | None,
    booking_card: dict | None,
    show_waitlist: bool,
    last_slot_options: list[tuple[str, str]] | None = None,
    session_id: str | None = None,
) -> tuple[str, bool]:
    """
    Adatta la risposta per testo WhatsApp puro.
    Gli slot diventano lista numerata, la booking card diventa testo strutturato.

    Soppressione picker duplicato (Fix C): se i nuovi slot_options sono
    identici al last_slot_options del turno precedente, il widget non
    viene renderizzato (è un bug del modello che rigenera il picker dopo
    una scelta utente). Il response_text passa invariato.

    Ritorna: (testo_formattato, picker_was_suppressed)
    """
    parts = [response_text]
    picker_suppressed = False

    # Soppressione picker duplicato
    show_picker = bool(slot_options)
    if show_picker and last_slot_options is not None:
        current_norm = _normalize_slot_options(slot_options)
        if current_norm is not None and current_norm == last_slot_options:
            show_picker = False
            picker_suppressed = True
            logger.info(
                "whatsapp_picker_suppressed_duplicate",
                session_id=session_id,
                n_slots=len(current_norm),
            )

    # Slot options → lista numerata
    if show_picker:
        parts.append("\n📅 *Scegli un orario:*")
        # Numeri 1-5 come testo per massima compatibilità WhatsApp
        nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
        for i, slot in enumerate(slot_options, 1):
            # slot può essere SlotOption object o dict
            label = slot.label if hasattr(slot, "label") else slot.get("label", "")
            _value = slot.value if hasattr(slot, "value") else slot.get("value", "")
            num = nums[i - 1] if i <= len(nums) else f"{i}."
            parts.append(f"{num} {label}")
        parts.append("\n_Rispondi con il numero (es. *1*) o scrivi l'orario che preferisce._")

    # Booking card → testo strutturato
    if booking_card:
        is_pending = booking_card.get("status") == "pending_approval"
        icon = "⏳" if is_pending else "✅"
        status_text = "In attesa di conferma dello studio" if is_pending else "Confermata"
        parts.append(
            f"\n{icon} *Prenotazione {status_text}*\n"
            f"👤 {booking_card.get('patient_name', '')}\n"
            f"📋 {booking_card.get('service_name', '')}\n"
            f"📅 {booking_card.get('date_label', '')}\n"
            f"🔖 Rif: `{booking_card.get('booking_ref', '')}`"
        )

    # Fix G: widget waitlist rimosso. Sofia gestisce la proposta nel testo libero
    # (vedi sofia_persona.py blocco LISTA D ATTESA con "DUE alternative in UNA SOLA
    # domanda aperta"). Il param show_waitlist resta nella firma per backward-compat
    # ma non triggera piu UI hard-coded.
    return "\n".join(parts), picker_suppressed


def _build_identity_prefix(tenant: TenantWithServices) -> str:
    """Fix I: prefix identità riusabile, da prependere alla response
    di Sofia per garantire identità al 100% al primo turno.

    Restituisce: 'Buongiorno! Sono Sofia, l\'assistente virtuale di X. '
    (con spazio finale per concatenazione naturale).
    """
    tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
    hour = datetime.now(tz).hour
    saluto = "Buongiorno" if 6 <= hour < 18 else "Buonasera"
    return f"{saluto}! Sono Sofia, l'assistente virtuale di {tenant.name}. "


def _build_greeting(tenant: TenantWithServices) -> str:
    """Saluto iniziale per nuova sessione WhatsApp."""
    tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
    hour = datetime.now(tz).hour
    saluto = "Buongiorno" if 6 <= hour < 18 else "Buonasera"

    template = getattr(tenant, "greeting_template", None)
    if template and template.strip():
        return template.replace("{saluto}", saluto).replace("{nome}", tenant.name)
    return (
        f"{saluto}! Sono Sofia, l'assistente virtuale di {tenant.name}. "
        f"Come posso aiutarla?\n\n"
        f"_Risponda con un messaggio per prenotare, cancellare o richiedere informazioni._"
    )


def _build_system_prompt(
    tenant: TenantWithServices,
    patient_history_block: str = "",
    new_session_greeting: str = "",
) -> str:
    """
    Delega a sofia_persona per prompt verticalizzato per settore.
    Unica fonte di verità — aggiorna sofia_persona.py per cambiare il prompt.

    Args:
        new_session_greeting: se valorizzato, il prompt include istruzioni
            per integrare il saluto nella prima risposta del modello
            (no greeting separato).
    """
    from app.services.sofia_persona import build_system_prompt as _build_persona_prompt

    return _build_persona_prompt(
        tenant,
        channel="whatsapp",
        patient_history_block=patient_history_block,
        new_session_greeting=new_session_greeting,
    )


# ══════════════════════════════════════════════════════════════════════════════
#  SESSION MANAGEMENT (Redis)
# ══════════════════════════════════════════════════════════════════════════════


def _session_key(from_number: str, to_number: str) -> str:
    """Redis key per la sessione conversazionale."""
    # Hash del numero paziente per privacy
    hashed = hashlib.sha256(from_number.encode()).hexdigest()[:16]
    return f"wa:session:{to_number}:{hashed}"


async def _load_session(from_number: str, to_number: str) -> dict:
    """
    Carica sessione da Redis. Se non esiste o scaduta, crea nuova.
    """
    key = _session_key(from_number, to_number)
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        raw = await r.get(key)
        await r.aclose()

        if raw:
            data = json.loads(raw)
            # Verifica che la sessione non sia scaduta
            last_active = data.get("last_active", 0)
            if time.time() - last_active < SESSION_TTL_SECONDS:
                data["is_new"] = False
                # Re-tuplificazione di last_slot_options (json.loads converte
                # tuple in list, ma il confronto richiede tuple per match)
                _lso = data.get("last_slot_options")
                if _lso:
                    data["last_slot_options"] = [tuple(item) for item in _lso]
                return data
    except Exception as exc:
        logger.warning("wa_session_load_failed", error=str(exc))

    # Nuova sessione
    return {
        "session_id": f"wa-{str(uuid.uuid4())[:8]}",
        "history": [],
        "last_active": time.time(),
        "is_new": True,
    }


async def _save_session(
    from_number: str,
    to_number: str,
    session_id: str,
    history: list,
    last_slot_options: list | None = None,
) -> None:
    """Salva sessione in Redis con TTL.

    Args:
        last_slot_options: lista di tuple (label, value) degli slot
            attualmente "pending" (mostrati ma non ancora scelti).
            Usato dal Fix C per sopprimere picker duplicati.
    """
    key = _session_key(from_number, to_number)
    data = {
        "session_id": session_id,
        "history": history[-MAX_HISTORY:],  # tronca per non crescere indefinitamente
        "last_active": time.time(),
        "last_slot_options": last_slot_options,
    }
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        await r.set(key, json.dumps(data), ex=SESSION_TTL_SECONDS)
        await r.aclose()
    except Exception as exc:
        logger.warning("wa_session_save_failed", error=str(exc))


async def _reset_session(from_number: str, to_number: str) -> None:
    """Elimina la sessione (es. l'utente scrive 'ciao' o 'reset')."""
    key = _session_key(from_number, to_number)
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        await r.delete(key)
        await r.aclose()
    except Exception as exc:
        logger.warning("wa_session_reset_failed", error=str(exc))


# ══════════════════════════════════════════════════════════════════════════════
#  RATE LIMITING
# ══════════════════════════════════════════════════════════════════════════════


async def _check_rate_limit(from_number: str) -> bool:
    """
    Verifica rate limit per numero mittente.
    Max RATE_LIMIT_PER_HOUR messaggi/ora.
    Ritorna True se il messaggio è permesso.
    """
    hashed = hashlib.sha256(from_number.encode()).hexdigest()[:16]
    key = f"wa:rl:{hashed}:{int(time.time() // 3600)}"  # bucket orario
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, 3600)  # TTL 1 ora
        await r.aclose()
        return count <= RATE_LIMIT_PER_HOUR
    except Exception as exc:
        logger.warning("wa_rate_limit_check_failed", error=str(exc))
        return True  # fail-open


# ══════════════════════════════════════════════════════════════════════════════
#  TWILIO HELPERS
# ══════════════════════════════════════════════════════════════════════════════


async def _send_whatsapp(
    to: str,
    from_number: str,
    text: str,
    wa_creds: dict | None = None,
    tenant_slug: str = "",
    tenant_id: uuid.UUID | None = None,
    sent_by: str = "sofia",
) -> None:
    """
    Invia messaggio WhatsApp via Meta Cloud API e lo persiste nel log conversazioni.
    """
    result = await wa_service.send_whatsapp(
        to=to,
        body=text,
        tenant_slug=tenant_slug,
        phone_number_id=wa_creds.get("phone_number_id", "") if wa_creds else "",
        access_token=wa_creds.get("access_token", "") if wa_creds else "",
    )
    if not result.success:
        logger.error("meta_wa_send_failed", error=result.error)

    if tenant_id is not None:
        await _log_wa_message(
            tenant_id=tenant_id,
            direction="outbound",
            from_number=from_number,
            to_number=to,
            body=text,
            sent_by=sent_by,
        )


def _verify_meta_signature(body: bytes, signature_header: str) -> None:
    """
    Verifica firma HMAC-SHA256 di Meta (X-Hub-Signature-256).
    Fix C1: fail-closed in production se META_WA_APP_SECRET manca; in dev
    bypass con warning per facilitare il setup locale.
    """
    from app.core.security import require_secret_or_warn

    app_secret = getattr(settings, "meta_wa_app_secret", "") or ""
    if not require_secret_or_warn(app_secret, "META_WA_APP_SECRET"):
        return  # dev/staging bypass
    if not signature_header:
        raise HTTPException(status_code=401, detail="Missing X-Hub-Signature-256")
    import hashlib as _hl

    expected = "sha256=" + hmac.HMAC(app_secret.encode(), body, _hl.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise HTTPException(status_code=401, detail="Invalid Meta signature")


# ══════════════════════════════════════════════════════════════════════════════
#  RESET ENDPOINT (per test e debug)
# ══════════════════════════════════════════════════════════════════════════════


@router.delete(
    "/whatsapp/session",
    summary="Reset WhatsApp session (admin only)",
)
async def reset_whatsapp_session(
    from_number: str,
    to_number: str,
    x_admin_secret: str | None = Header(None, alias="x-admin-secret"),
) -> dict:
    """Resetta la sessione WhatsApp di un numero specifico."""
    # Fix C1: fail-closed in production. In dev, bypass with warning.
    from app.core.security import require_secret_or_warn

    expected = getattr(settings, "voxora_chat_secret", "") or ""
    if require_secret_or_warn(expected, "VOXORA_CHAT_SECRET"):
        if not hmac.compare_digest(x_admin_secret or "", expected):
            raise HTTPException(status_code=401, detail="Unauthorized")

    await _reset_session(from_number, to_number)
    return {"ok": True, "message": f"Sessione resettata per {to_number}"}
