"""
Chat router — Sofia AI Chat senza Voiceflow.

Architettura A: widget thin + Claude function calling diretto.

Flusso:
  1. Widget invia {session_id, message, history, tenant_slug}
  2. /v1/chat/message chiama Claude con system prompt + history + tool definitions
  3. Claude decide quali tool chiamare
  4. Backend esegue i tool sul motore Voxora esistente (stesso di Retell)
  5. Risposta + componenti UI strutturati (slot buttons, booking card) → widget

Feature parità con Retell:
  - get_greeting / get_client_config
  - get_availability → slot buttons cliccabili
  - reserve_slot → verifica orari + conflitti
  - create_booking → owner approval, WhatsApp, Google Calendar
  - cancel_booking → Google Calendar delete, waitlist trigger
  - join_waitlist
  - Rate limiting per tenant
  - Stessa logica scheduler interno
"""

from __future__ import annotations

import hmac
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytz as _pytz
from dateutil import parser as _dtparser
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update

from app.core.config import settings
from app.core.logging import get_logger
from app.db import get_session
from app.models.tenant import Booking, Reservation
from app.services import scheduler as _scheduler
from app.services.sofia_persona import build_greeting, get_sector_profile
from app.services.sofia_persona import build_system_prompt as _build_persona_prompt
from app.services.tenant import TenantNotFoundError, TenantWithServices, get_tenant

logger = get_logger(__name__)
router = APIRouter(tags=["chat"])

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
CHAT_MODEL = getattr(settings, "chat_model", "claude-sonnet-4-6") or "claude-sonnet-4-6"
MAX_TOKENS = 2048
MAX_HISTORY = 30  # messaggi massimi per sessione


# ══════════════════════════════════════════════════════════════════════════════
#  MODELS
# ══════════════════════════════════════════════════════════════════════════════


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    content: str


class ChatRequest(BaseModel):
    session_id: str
    patient_phone: str | None = None  # opzionale: per riconoscimento paziente ricorrente
    tenant_slug: str
    message: str
    history: list[ChatMessage] = Field(default_factory=list)


class SlotOption(BaseModel):
    label: str  # "Mercoledì 15 Aprile alle 09:00"
    value: str  # ISO datetime string


class BookingCard(BaseModel):
    patient_name: str
    service_name: str
    date_label: str
    status: str  # "confirmed" | "pending_approval"
    booking_ref: str


class ChatResponse(BaseModel):
    message: str
    session_id: str
    # Componenti UI strutturati (opzionali)
    slot_options: list[SlotOption] | None = None
    booking_card: BookingCard | None = None
    show_waitlist_prompt: bool = False
    end_conversation: bool = False


# ══════════════════════════════════════════════════════════════════════════════
#  AUTH
# ══════════════════════════════════════════════════════════════════════════════


def _verify_chat_secret(x_chat_secret: str) -> None:
    """Fix C1: fail-closed in production. In dev, missing secret bypasses
    with a warning so local development isn't blocked."""
    from app.core.security import require_secret_or_warn

    expected = getattr(settings, "voxora_chat_secret", "") or ""
    if not require_secret_or_warn(expected, "VOXORA_CHAT_SECRET"):
        return  # dev/staging bypass
    if not hmac.compare_digest(x_chat_secret, expected):
        raise HTTPException(status_code=401, detail="Invalid chat secret")


# ══════════════════════════════════════════════════════════════════════════════
#  TOOL DEFINITIONS (Claude function calling format)
# ══════════════════════════════════════════════════════════════════════════════

TOOLS = [
    {
        "name": "get_availability",
        "description": (
            "Cerca slot di appuntamento disponibili per un servizio e un periodo di date. "
            "Chiama questo tool quando il paziente vuole prenotare o chiede disponibilità. "
            "Restituisce una lista di slot in formato strutturato per mostrare bottoni cliccabili."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service_slug": {
                    "type": "string",
                    "description": "Slug del servizio (es. 'visita-fisioterapica'). Usa il primo servizio se non specificato.",
                },
                "start_date": {
                    "type": "string",
                    "description": "Data inizio ricerca in formato YYYY-MM-DD",
                },
                "end_date": {
                    "type": "string",
                    "description": "Data fine ricerca in formato YYYY-MM-DD. Se non specificata, uguale a start_date.",
                },
            },
            "required": ["start_date"],
        },
    },
    {
        "name": "reserve_slot",
        "description": (
            "Riserva temporaneamente uno slot (hold di 15 minuti) dopo che il paziente ha scelto l'orario. "
            "Verifica che lo slot sia negli orari di apertura e non già occupato. "
            "Dopo reserve_slot, chiedi sempre nome e cognome per confermare."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "slot_start": {
                    "type": "string",
                    "description": "Data e ora dello slot in formato ISO (es. '2026-04-15T09:00:00+02:00')",
                },
                "service_slug": {"type": "string", "description": "Slug del servizio scelto"},
            },
            "required": ["slot_start"],
        },
    },
    {
        "name": "create_booking",
        "description": (
            "Conferma la prenotazione definitiva dopo che il paziente ha fornito nome e consenso. "
            "Richiede che reserve_slot sia già stato chiamato in questa sessione. "
            "Invia notifiche WhatsApp e scrive su Google Calendar se configurato."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "patient_name": {"type": "string", "description": "Nome e cognome del paziente"},
                "patient_phone": {
                    "type": "string",
                    "description": "Numero di telefono del paziente (opzionale, già acquisito dalla chat)",
                },
                "notes": {
                    "type": "string",
                    "description": "Note aggiuntive o motivo della visita (opzionale)",
                },
            },
            "required": ["patient_name"],
        },
    },
    {
        "name": "cancel_booking",
        "description": (
            "Cancella una prenotazione esistente cercandola per nome paziente e data. "
            "Aggiorna il DB, rimuove l'evento Google Calendar, notifica la lista d'attesa."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "patient_name": {
                    "type": "string",
                    "description": "Nome del paziente di cui cancellare la prenotazione",
                },
                "appointment_date": {
                    "type": "string",
                    "description": "Data dell'appuntamento in formato YYYY-MM-DD (opzionale, per disambiguare)",
                },
                "reason": {
                    "type": "string",
                    "description": "Motivo della cancellazione (opzionale)",
                },
            },
            "required": ["patient_name"],
        },
    },
    {
        "name": "join_waitlist",
        "description": (
            "Iscrive il paziente alla lista d'attesa quando non ci sono slot disponibili. "
            "Il paziente verrà contattato via WhatsApp appena si libera uno slot. "
            "Usa questo tool quando get_availability non trova slot disponibili."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "patient_name": {"type": "string", "description": "Nome del paziente"},
                "patient_phone": {"type": "string", "description": "Numero WhatsApp del paziente"},
                "service_slug": {"type": "string", "description": "Slug del servizio richiesto"},
                "preferred_from_date": {
                    "type": "string",
                    "description": "Data minima preferita in formato YYYY-MM-DD",
                },
            },
            "required": ["patient_name", "patient_phone"],
        },
    },
    {
        "name": "get_my_bookings",
        "description": (
            "Ritorna le prenotazioni FUTURE attive del paziente che sta chattando. "
            "Da usare quando il paziente chiede: 'che appuntamenti ho?', 'quando devo venire?', "
            "'ho prenotato qualcosa?', 'ricordami i miei appuntamenti'. "
            "Il sistema filtra automaticamente per il numero del paziente per privacy: "
            "Sofia non puo accedere a prenotazioni di altri pazienti tramite questo tool."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


# ══════════════════════════════════════════════════════════════════════════════
#  SYSTEM PROMPT
# ══════════════════════════════════════════════════════════════════════════════


def _build_system_prompt(tenant: TenantWithServices, patient_history_block: str = "") -> str:
    """Delega al modulo sofia_persona per system prompt verticalizzato per settore."""
    return _build_persona_prompt(
        tenant, channel="chat", patient_history_block=patient_history_block
    )


def _build_system_prompt_orig(tenant: TenantWithServices) -> str:  # kept for reference
    tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
    now = datetime.now(tz)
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
    today_str = f"{giorni[now.weekday()]} {now.day} {mesi[now.month]} {now.year}"
    today_iso = now.date().isoformat()
    tomorrow_iso = (now.date() + timedelta(days=1)).isoformat()

    active_services = [s for s in tenant.services if s.is_active]
    services_str = ", ".join(
        f"{s.name} (slug: {s.slug}, {s.duration_min} min)" for s in active_services
    )

    saluto = "Buongiorno" if 6 <= now.hour < 18 else "Buonasera"
    template = getattr(tenant, "greeting_template", None)
    if template and template.strip():
        greeting = template.replace("{saluto}", saluto).replace("{nome}", tenant.name)
    else:
        greeting = (
            f"{saluto}! Sono Sofia, l'assistente virtuale di {tenant.name}. Come posso aiutarla?"
        )

    custom = (
        f"\n\nISTRUZIONI SPECIFICHE STUDIO: {tenant.agent_instructions}"
        if tenant.agent_instructions
        else ""
    )
    opening = f"\n\nORARIO APERTURA: {tenant.opening_hours}" if tenant.opening_hours else ""
    waitlist_note = (
        "\n\nSe non ci sono slot disponibili, proponi sempre la lista d'attesa con join_waitlist."
        if tenant.feature_waitlist
        else ""
    )

    return f"""Sei Sofia, la receptionist virtuale di {tenant.name}.

IDENTITÀ: Parli italiano, usi il Lei, sei professionale e rassicurante. Rispondi in modo naturale e conciso — al massimo 2-3 frasi per messaggio, come una vera receptionist.

CONTESTO TEMPORALE:
- Oggi: {today_str} ({today_iso})
- Domani: {tomorrow_iso}
- Timezone: {tenant.timezone or 'Europe/Rome'}
- Usa SEMPRE il formato YYYY-MM-DD per le date nelle funzioni.

SERVIZI DISPONIBILI: {services_str if services_str else 'Nessun servizio configurato'}

SALUTO INIZIALE: "{greeting}"{opening}{custom}

REGOLE COMPORTAMENTO:
- Non dare mai consigli medici — sei solo una receptionist.
- Per emergenze: "Chiami il 118".
- Non inventare disponibilità — usa sempre get_availability.
- Quando l'utente sceglie uno slot, il messaggio contiene "[slot:ISO_DATETIME]" — estrai il valore ISO e usalo come slot_start in reserve_slot. Non inventare date.
- Dopo reserve_slot chiedi sempre nome e cognome per confermare.
- Dopo create_booking mostra sempre il riepilogo della prenotazione.
- Non chiedere mai più di una cosa alla volta.
- In chat puoi dare risposte più dettagliate rispetto alla voce.{waitlist_note}

FLUSSO PRENOTAZIONE STANDARD:
1. Chiedi per quale servizio (se più di uno)
2. Chiedi per quando — poi chiama get_availability
3. Il paziente sceglie uno slot dai bottoni — poi chiama reserve_slot
4. Chiedi nome e cognome (e telefono se non fornito)
5. Chiama create_booking — poi mostra la booking card

FLUSSO CANCELLAZIONE:
1. Chiedi nome del paziente e data appuntamento
2. Chiama cancel_booking
3. Conferma cancellazione e chiedi se vuole riprenotare"""


# ══════════════════════════════════════════════════════════════════════════════
#  MAIN ENDPOINT
# ══════════════════════════════════════════════════════════════════════════════


@router.post("/chat/message", response_model=ChatResponse)
async def chat_message(
    req: ChatRequest,
    x_chat_secret: str = Header(default="", alias="X-Voxora-Chat-Secret"),
) -> ChatResponse:
    """
    Main chat endpoint. Receives user message + history, returns Sofia's response.
    """
    _verify_chat_secret(x_chat_secret)

    # Rate limiting per IP (semplice, senza Redis per ora)
    # Il rate limiter Redis principale agisce a livello middleware su to_number
    # Per chat usiamo un rate limit leggero lato applicazione
    import time as _time

    if not hasattr(chat_message, "_rate_cache"):
        chat_message._rate_cache = {}
    _ip_key = req.tenant_slug + ":" + req.session_id[:8]
    _now = _time.time()
    _cache = chat_message._rate_cache
    _cache = {k: v for k, v in _cache.items() if _now - v["ts"] < 60}
    chat_message._rate_cache = _cache
    if _ip_key in _cache:
        if _cache[_ip_key]["count"] > 60:  # max 60 msg/min per sessione
            raise HTTPException(status_code=429, detail="Troppe richieste. Attendi un momento.")
        _cache[_ip_key]["count"] += 1
    else:
        _cache[_ip_key] = {"count": 1, "ts": _now}

    # Resolve tenant by slug — get_tenant accetta solo to_number
    # per la chat usiamo query diretta per slug
    try:
        from sqlalchemy import select as _select

        from app.models.tenant import Client

        async with get_session() as _db:
            _client = (
                await _db.execute(
                    _select(Client).where(
                        Client.slug == req.tenant_slug,
                        Client.is_active.is_(True),
                    )
                )
            ).scalar_one_or_none()
        if not _client:
            raise HTTPException(
                status_code=404, detail=f"Tenant '{req.tenant_slug}' non trovato o non attivo"
            )
        tenant = await get_tenant(to_number=_client.to_number)
    except HTTPException:
        raise
    except (TenantNotFoundError, Exception) as _e:
        logger.error("chat_tenant_resolve_failed", slug=req.tenant_slug, error=repr(_e))
        raise HTTPException(status_code=404, detail=f"Tenant '{req.tenant_slug}' non trovato")

    # Patient history lookup — se c'è patient_phone e feature attiva
    patient_history_block = ""
    if getattr(tenant, "feature_patient_recognition", True) and req.patient_phone:
        try:
            from app.services.patient_history import (
                lookup_patient_by_phone,
                render_patient_context_block,
            )

            history = await lookup_patient_by_phone(tenant.id, req.patient_phone)
            if history:
                patient_history_block = render_patient_context_block(
                    history, timezone_str=tenant.timezone or "Europe/Rome"
                )
        except Exception as _exc:
            logger.warning("patient_history_lookup_failed", error=repr(_exc))

    # Build messages for Claude
    system_prompt = _build_system_prompt(tenant, patient_history_block=patient_history_block)
    messages = _build_messages(req.history, req.message)

    # Truncate history if too long
    if len(messages) > MAX_HISTORY:
        messages = messages[-MAX_HISTORY:]

    # Agentic loop — let Claude call tools until it gives a final response
    slot_options: list[SlotOption] | None = None
    booking_card: BookingCard | None = None
    show_waitlist_prompt = False
    final_text = ""
    max_iterations = 6
    iteration = 0

    while iteration < max_iterations:
        iteration += 1
        response = await _call_claude(system_prompt, messages, TOOLS)

        # Check if Claude wants to call tools
        tool_calls = [b for b in response.get("content", []) if b.get("type") == "tool_use"]

        if not tool_calls:
            # Final text response
            text_blocks = [
                b.get("text", "") for b in response.get("content", []) if b.get("type") == "text"
            ]
            final_text = " ".join(text_blocks).strip()
            break

        # Execute all tool calls
        tool_results = []
        for tool_call in tool_calls:
            tool_name = tool_call.get("name")
            tool_input = tool_call.get("input", {})
            tool_id = tool_call.get("id")

            # Fix C5: forward the patient phone (if known) to the tool
            # dispatcher. Tools like cancel_booking and get_my_bookings use it
            # to scope the lookup to the caller and prevent cross-patient
            # access via the web channel. None when the chat widget didn't
            # collect a phone (fall-back to name-only behaviour).
            result, ui_components = await _execute_tool(
                tool_name,
                tool_input,
                tenant,
                req.session_id,
                from_phone=req.patient_phone,
            )

            # Collect UI components
            if ui_components.get("slot_options"):
                slot_options = ui_components["slot_options"]
            if ui_components.get("booking_card"):
                booking_card = ui_components["booking_card"]
            if ui_components.get("show_waitlist_prompt"):
                show_waitlist_prompt = True

            tool_results.append({"type": "tool_result", "tool_use_id": tool_id, "content": result})

        # Add assistant's tool use + results to message history
        messages.append({"role": "assistant", "content": response["content"]})
        messages.append({"role": "user", "content": tool_results})

    if not final_text:
        final_text = "Mi dispiace, si è verificato un problema. Può riprovare?"

    return ChatResponse(
        message=final_text,
        session_id=req.session_id,
        slot_options=slot_options,
        booking_card=booking_card,
        show_waitlist_prompt=show_waitlist_prompt,
    )


# ══════════════════════════════════════════════════════════════════════════════
#  CLAUDE API CALL
# ══════════════════════════════════════════════════════════════════════════════


async def _call_claude(system: str, messages: list, tools: list) -> dict:
    """
    Chiamata Claude API con retry automatico su 429 (rate limit) e 529 (overloaded).
    Rispetta retry-after header se presente, altrimenti backoff esponenziale.
    Abilita prompt caching sul system prompt per risparmiare token input.

    Fix H: emette log strutturato `claude_api_call` con metriche di osservabilita
    (token usage, cache hits, latenza, retry count) per analisi costi e performance.
    """
    import asyncio as _asyncio

    api_key = getattr(settings, "anthropic_api_key", "") or ""
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY non configurata.")

    # Prompt caching: marca system + tools come cacheable (2 breakpoints).
    # Riduce token input fatturati e migliora TTFT.
    # Fix 2: aggiunto cache_control sull'ultimo tool per superare soglia
    # 2048 token Haiku 4.5 (system ~1750 + tools ~600-1000 = ~2400-2800 tok).
    # Cache hit dal 2 turno della stessa sessione (TTL 5 min).
    system_blocks = [
        {
            "type": "text",
            "text": system,
            "cache_control": {"type": "ephemeral"},
        }
    ]

    # Marca l'ultimo tool con cache_control: il caching include tutti i
    # tool che precedono il breakpoint (= tutti, perche e l'ultimo).
    # Tools immutabili tra turni della stessa sessione -> cache safe.
    cached_tools = tools
    if tools:
        cached_tools = list(tools[:-1]) + [{**tools[-1], "cache_control": {"type": "ephemeral"}}]

    payload = {
        "model": CHAT_MODEL,
        "max_tokens": MAX_TOKENS,
        "system": system_blocks,
        "messages": messages,
        "tools": cached_tools,
    }

    max_retries = 4
    _start_total = time.time()  # Fix H: misura latenza end-to-end inclusi retry
    for attempt in range(max_retries):
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                ANTHROPIC_API_URL,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                    "anthropic-beta": "prompt-caching-2024-07-31",
                },
                json=payload,
            )

        if r.status_code == 200:
            # Fix H: emetti log strutturato con metriche
            try:
                data = r.json()
                _usage = data.get("usage", {}) or {}
                logger.info(
                    "claude_api_call",
                    model=CHAT_MODEL,
                    input_tokens=_usage.get("input_tokens", 0),
                    output_tokens=_usage.get("output_tokens", 0),
                    cache_read_input_tokens=_usage.get("cache_read_input_tokens", 0),
                    cache_creation_input_tokens=_usage.get("cache_creation_input_tokens", 0),
                    stop_reason=data.get("stop_reason"),
                    duration_ms=int((time.time() - _start_total) * 1000),
                    retry_count=attempt,
                    n_messages=len(messages),
                    n_tools=len(tools) if tools else 0,
                )
                return data
            except Exception:
                # Logging fallito non deve bloccare la response
                return r.json()

        # Retry su 429 (rate limit) e 529 (overloaded)
        if r.status_code in (429, 529) and attempt < max_retries - 1:
            retry_after = r.headers.get("retry-after")
            try:
                wait = float(retry_after) if retry_after else 2**attempt
            except ValueError:
                wait = 2**attempt
            wait = min(wait, 30.0)  # cap a 30s
            logger.warning(
                "claude_rate_limited", attempt=attempt + 1, status=r.status_code, wait_seconds=wait
            )
            await _asyncio.sleep(wait)
            continue

        # Errore non recuperabile
        logger.error("claude_api_error", status=r.status_code, body=r.text[:300])
        raise ValueError(f"Claude API error: {r.status_code}")

    raise ValueError("Claude API: rate limit dopo retry multipli")


def _build_messages(history: list[ChatMessage], new_message: str) -> list[dict]:
    """Convert history + new message to Claude messages format."""
    messages = []
    for msg in history:
        messages.append({"role": msg.role, "content": msg.content})
    messages.append({"role": "user", "content": new_message})
    return messages


# ══════════════════════════════════════════════════════════════════════════════
#  TOOL EXECUTION — stessa logica di retell.py
# ══════════════════════════════════════════════════════════════════════════════


async def _execute_tool(
    name: str,
    args: dict,
    tenant: TenantWithServices,
    session_id: str,
    *,
    from_phone: str | None = None,
) -> tuple[str, dict]:
    """
    Execute a tool call and return (result_text, ui_components).
    ui_components può contenere: slot_options, booking_card, show_waitlist_prompt

    Fix R2: from_phone e propagato a cancel_booking per filtrare le cancellazioni
    al numero del chiamante (sicurezza canale WhatsApp). None su web/voice.
    """
    logger.info("chat_tool_call_start", tool=name, args=args, session=session_id)
    try:
        match name:
            case "get_availability":
                result = await _tool_get_availability(args, tenant, session_id)
            case "reserve_slot":
                result = await _tool_reserve_slot(args, tenant, session_id)
            case "create_booking":
                result = await _tool_create_booking(args, tenant, session_id)
            case "cancel_booking":
                result = await _tool_cancel_booking(args, tenant, from_phone=from_phone)
            case "join_waitlist":
                result = await _tool_join_waitlist(args, tenant)
            case "get_my_bookings":
                result = await _tool_get_my_bookings(tenant, from_phone=from_phone)
            case _:
                logger.warning("chat_tool_unknown", tool=name)
                return f"Tool '{name}' non riconosciuto.", {}
        text_out, ui_out = result
        logger.info(
            "chat_tool_call_end",
            tool=name,
            result_preview=text_out[:200] if text_out else None,
            has_ui=bool(ui_out),
        )
        return result
    except Exception as exc:
        logger.error("chat_tool_error", tool=name, error=repr(exc))
        return "Si è verificato un errore tecnico. Riprova tra un momento.", {}


async def _tool_get_availability(
    args: dict, tenant: TenantWithServices, session_id: str = ""
) -> tuple[str, dict]:
    from datetime import date as _date

    start_date_str = args.get("start_date", "")
    end_date_str = args.get("end_date", start_date_str)
    service_slug = args.get("service_slug", "")

    # Fix Q: rimosso blocco "reservation attiva → non mostrare slot".
    # La logica precedente bloccava get_availability quando esisteva una reservation
    # attiva nella sessione. Risultato: il paziente non poteva chiedere "quali altri
    # orari avete?" durante la prenotazione. La protezione contro doppia reservation
    # e già fornita da reserve_slot (riga 752 expira automaticamente la precedente).

    # Validate dates
    try:
        date_from = _date.fromisoformat(start_date_str)
        date_to = _date.fromisoformat(end_date_str) if end_date_str else date_from
    except ValueError:
        return "Data non valida. Usa il formato YYYY-MM-DD.", {}

    # Find service
    active = [s for s in tenant.services if s.is_active]
    if not active:
        return "Nessun servizio disponibile al momento.", {}
    service = next((s for s in active if s.slug == service_slug), active[0])

    # Get slots from internal scheduler
    slots = await _scheduler.get_available_slots(
        tenant_id=tenant.id,
        service_id=service.id,
        service_duration_min=service.duration_min or 30,
        slot_interval_min=getattr(service, "slot_interval_min", None),
        timezone_str=tenant.timezone or "Europe/Rome",
        date_from=date_from,
        date_to=date_to,
        max_slots=5,
    )

    if not slots:
        has_waitlist = getattr(tenant, "feature_waitlist", False)
        msg = f"Non ho trovato disponibilità per {service.name} nel periodo selezionato."
        if has_waitlist:
            msg += " Vuole che la metta in lista d'attesa?"
        else:
            msg += " Vuole che cerchi in un altro periodo?"
        return msg, {"show_waitlist_prompt": has_waitlist}

    # Build slot options for UI buttons
    rome = _pytz.timezone(tenant.timezone or "Europe/Rome")
    giorni = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
    mesi = [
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

    slot_options = []
    labels = []
    for slot in slots:
        try:
            dt = _dtparser.parse(slot["start"]).astimezone(rome)
            label = f"{giorni[dt.weekday()]} {dt.day} {mesi[dt.month]} alle {dt.strftime('%H:%M')}"
            slot_options.append(SlotOption(label=label, value=slot["start"]))
            labels.append(label)
        except Exception:  # noqa: S112 — malformed slot must not abort the loop
            continue
        return f"Non ho trovato disponibilità per {service.name}.", {}

    # Passa elenco slot formattati a Claude — lui decide come presentarli per canale
    # (lista numerata su WhatsApp/voce, bottoni su chat web tramite slot_options)
    slots_list = "\n".join(f"{i+1}. {lab}" for i, lab in enumerate(labels))
    result_text = f"Slot disponibili per {service.name}:\n{slots_list}"
    return result_text, {"slot_options": slot_options}


async def _tool_reserve_slot(
    args: dict, tenant: TenantWithServices, session_id: str
) -> tuple[str, dict]:
    slot_start = args.get("slot_start", "")
    service_slug = args.get("service_slug", "")

    if not slot_start:
        return "Quale orario desidera prenotare?", {}

    # Parse datetime
    try:
        start_dt = _dtparser.parse(slot_start)
        if start_dt.tzinfo is None:
            tz = _pytz.timezone(tenant.timezone or "Europe/Rome")
            start_dt = tz.localize(start_dt)
        start_dt_utc = start_dt.astimezone(UTC)
    except Exception:
        return "Non ho capito l'orario. Può riprovare?", {}

    # Find service
    active = [s for s in tenant.services if s.is_active]
    if not active:
        return "Nessun servizio disponibile.", {}
    service = next((s for s in active if s.slug == service_slug), active[0])
    duration = service.duration_min or 30
    end_dt_utc = start_dt_utc + timedelta(minutes=duration)

    # Verify slot is in configured schedule
    is_in_schedule = await _scheduler.check_slot_in_schedule(
        tenant_id=tenant.id,
        slot_start=start_dt_utc,
        slot_end=end_dt_utc,
        timezone_str=tenant.timezone or "Europe/Rome",
    )
    if not is_in_schedule:
        return (
            "Mi dispiace, quell'orario non rientra negli orari di apertura dello studio. "
            "Vuole che cerchi altri slot disponibili?"
        ), {}

    # Fast-path conflict check (UX shortcut). The authoritative check happens
    # below inside the advisory-locked transaction.
    is_free = await _scheduler.check_slot_available(
        tenant_id=tenant.id,
        slot_start=start_dt_utc,
        slot_end=end_dt_utc,
        exclude_session_id=session_id,
    )
    if not is_free:
        return (
            "Mi dispiace, quello slot è appena stato prenotato da qualcun altro. Vuole scegliere un altro orario?",
            {},
        )

    # Fix C3: TOCTOU-safe insert via PostgreSQL advisory lock.
    # Two concurrent reserve_slot calls for the same (tenant, slot) used to
    # both pass `check_slot_available` and then both INSERT a Reservation.
    # The advisory_xact_lock serialises them — the second call waits, then
    # re-checks inside the same transaction and refuses if no longer free.
    import hashlib as _hashlib
    import uuid as _uuid_mod

    from sqlalchemy import and_ as _and_
    from sqlalchemy import text as _text

    _lock_key = int.from_bytes(
        _hashlib.sha256(f"{tenant.id}:{start_dt_utc.isoformat()}".encode()).digest()[:8],
        "big",
        signed=True,
    )

    async with get_session(tenant_id=tenant.id) as db:
        await db.execute(_text("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key})

        # Authoritative re-check inside the lock.
        _now_utc = datetime.now(UTC)
        _booking_conflict = (
            await db.execute(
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
            return (
                "Mi dispiace, quello slot è appena stato prenotato da qualcun altro. "
                "Vuole scegliere un altro orario?"
            ), {}

        _resv_stmt = (
            select(Reservation.id)
            .where(
                _and_(
                    Reservation.tenant_id == tenant.id,
                    Reservation.status == "active",
                    Reservation.expires_at > _now_utc,
                    Reservation.session_id != session_id,  # don't self-conflict
                    Reservation.start_iso_utc < end_dt_utc,
                    Reservation.end_iso_utc > start_dt_utc,
                )
            )
            .limit(1)
        )
        _resv_conflict = (await db.execute(_resv_stmt)).scalar_one_or_none()
        if _resv_conflict is not None:
            return (
                "Mi dispiace, quello slot è appena stato prenotato da qualcun altro. "
                "Vuole scegliere un altro orario?"
            ), {}

        # Expire any previous active reservation for this session
        # (paziente ha cambiato idea e ne sta riservando un altro)
        await db.execute(
            update(Reservation)
            .where(
                Reservation.session_id == session_id,
                Reservation.tenant_id == tenant.id,
                Reservation.status == "active",
            )
            .values(status="expired")
        )
        # Create new reservation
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
        db.add(db_res)

    # Format for display
    rome = _pytz.timezone(tenant.timezone or "Europe/Rome")
    dt_local = start_dt_utc.astimezone(rome)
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
    time_display = f"{giorni[dt_local.weekday()]} {dt_local.day} {mesi[dt_local.month]} alle {dt_local.strftime('%H:%M')}"

    return (
        f"Ho riservato lo slot del {time_display} per {service.name}. "
        f"Per confermare la prenotazione ho bisogno del suo nome e cognome. Come si chiama?"
    ), {}


async def _tool_create_booking(
    args: dict, tenant: TenantWithServices, session_id: str
) -> tuple[str, dict]:
    import secrets as _secrets
    import uuid as _uuid_mod

    patient_name = args.get("patient_name", "").strip()
    patient_phone = args.get("patient_phone", "").strip()
    patient_notes = args.get("notes", "").strip()

    if not patient_name:
        return "Come si chiama il paziente?", {}

    # Find active reservation for this session
    async with get_session(tenant_id=tenant.id) as db:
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
        db_reservation = (await db.execute(stmt)).scalar_one_or_none()

    if not db_reservation:
        return (
            "Non trovo la prenotazione da confermare. Vuole ricominciare con la scelta dello slot?",
            {},
        )

    # Find service
    service = next((s for s in tenant.services if s.id == db_reservation.service_id), None)
    if not service:
        return "Errore di configurazione. Riprovo.", {}

    # Determine initial status
    needs_approval = getattr(tenant, "feature_owner_approval", False) and bool(
        getattr(tenant, "owner_phone", None)
    )
    initial_status = "pending_approval" if needs_approval else "confirmed"
    timeout_hours = getattr(tenant, "owner_approval_timeout_hours", 2) or 2
    approval_token = _secrets.token_urlsafe(32) if needs_approval else None
    approval_expires = (
        datetime.now(UTC) + timedelta(hours=timeout_hours) if needs_approval else None
    )
    base_url = getattr(settings, "api_base_url", "").rstrip("/")
    approve_url = (
        f"{base_url}/v1/webhook/owner-approval?token={approval_token}&action=approve&tid={tenant.id}"
        if needs_approval
        else None
    )
    reject_url = (
        f"{base_url}/v1/webhook/owner-approval?token={approval_token}&action=reject&tid={tenant.id}"
        if needs_approval
        else None
    )

    # Generate internal booking ref
    ext_uid = f"VX-{str(_uuid_mod.uuid4())[:8].upper()}"
    # Fix P1 v2 (Fix C6): idempotency_key derivato da (session_id, reservation_id).
    # Semantica idempotente coerente con il constraint UNIQUE in DB:
    # - una stessa (session, reservation) produce sempre la stessa chiave;
    # - se il caller ritenta lo stesso create_booking (es. timeout di rete su
    #   Retell), un IntegrityError viene gestito sotto e ritorniamo il
    #   booking esistente come success.
    # - una nuova reservation (cambio orario) produce una chiave nuova,
    #   quindi non collide con la precedente.
    idempotency_key = f"booking:{session_id}:{db_reservation.id}"

    # Save booking — handle UNIQUE collision as idempotent retry.
    from sqlalchemy.exc import IntegrityError as _IntegrityError

    saved_booking = None
    try:
        async with get_session(tenant_id=tenant.id) as db:
            booking = Booking(
                tenant_id=tenant.id,
                service_id=db_reservation.service_id,
                status=initial_status,
                external_booking_uid=ext_uid,
                idempotency_key=idempotency_key,
                start_iso_utc=db_reservation.start_iso_utc,
                end_iso_utc=db_reservation.end_iso_utc,
                patient_name=patient_name,
                patient_phone=patient_phone or None,
                patient_notes=patient_notes or None,
                channel="chat",
                session_id=session_id,
                owner_approval_status="pending" if needs_approval else None,
                owner_approval_token=approval_token,
                owner_approval_expires_at_utc=approval_expires,
            )
            db.add(booking)
            await db.execute(
                update(Reservation).where(Reservation.id == db_reservation.id).values(status="used")
            )
    except _IntegrityError as exc:
        # Idempotent retry path: a Booking for this (session, reservation)
        # already exists. Recover and return success.
        logger.info(
            "create_booking_idempotent_retry",
            session_id=session_id,
            reservation_id=str(db_reservation.id),
            tenant_id=str(tenant.id),
            error=type(exc).__name__,
        )
        async with get_session(tenant_id=tenant.id) as db:
            saved_booking = (
                await db.execute(select(Booking).where(Booking.idempotency_key == idempotency_key))
            ).scalar_one_or_none()
        if saved_booking is None:
            raise  # not an idempotency conflict — bubble up

    # Notifications (fire-and-forget). Reuse saved_booking if we already
    # fetched it in the idempotent-retry path; otherwise fetch it now.
    try:
        from app.workers.registry import enqueue_job

        if saved_booking is None:
            async with get_session(tenant_id=tenant.id) as db:
                saved_booking = (
                    await db.execute(
                        select(Booking).where(Booking.idempotency_key == idempotency_key)
                    )
                ).scalar_one_or_none()

        if saved_booking:
            if needs_approval:
                await enqueue_job(
                    "send_owner_approval_request",
                    booking_id=str(saved_booking.id),
                    approve_url=approve_url,
                    reject_url=reject_url,
                )
            elif patient_phone:
                await enqueue_job("send_booking_confirmation", booking_id=str(saved_booking.id))

            # Calendar sync — Google + Microsoft
            try:
                await _scheduler.write_booking_to_google_calendar(tenant.id, saved_booking.id)
            except Exception as exc:
                logger.warning("google_write_chat_failed", error=str(exc))
            try:
                await _scheduler.write_booking_to_microsoft_calendar(tenant.id, saved_booking.id)
            except Exception as exc:
                logger.warning("microsoft_write_chat_failed", error=str(exc))

    except Exception as exc:
        logger.error("chat_notification_failed", error=repr(exc))

    # Format booking card
    rome = _pytz.timezone(tenant.timezone or "Europe/Rome")
    dt_local = db_reservation.start_iso_utc.astimezone(rome)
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
    date_label = f"{giorni[dt_local.weekday()]} {dt_local.day} {mesi[dt_local.month]} alle {dt_local.strftime('%H:%M')}"

    booking_card = BookingCard(
        patient_name=patient_name,
        service_name=service.name,
        date_label=date_label,
        status=initial_status,
        booking_ref=ext_uid,
    )

    if needs_approval:
        msg = (
            f"Perfetto {patient_name}! La sua richiesta per {date_label} è stata registrata. "
            f"Lo studio la contatterà entro {timeout_hours} ore per confermare. "
            f"Riceverà un messaggio WhatsApp di conferma."
        )
    else:
        msg = (
            f"Prenotazione confermata! {patient_name} ha un appuntamento per {service.name} "
            f"{date_label}. Riceverà un promemoria WhatsApp 24 ore prima."
        )

    return msg, {"booking_card": booking_card}


async def _tool_cancel_booking(
    args: dict,
    tenant: TenantWithServices,
    *,
    from_phone: str | None = None,
) -> tuple[str, dict]:
    """
    Fix R2: se from_phone e fornito (canale WhatsApp), filtra cancel ai
    booking del numero chiamante. Su web/voice resta filtro per nome solo.
    Privacy: impedisce a un paziente di cancellare prenotazioni di altri.
    """
    from sqlalchemy import Date as SADate
    from sqlalchemy import and_, cast

    patient_name = args.get("patient_name", "").strip()
    appointment_date = args.get("appointment_date", "").strip()

    if not patient_name:
        return "Come si chiama il paziente di cui cancellare la prenotazione?", {}

    async with get_session(tenant_id=tenant.id) as db:
        filters = [
            Booking.tenant_id == tenant.id,
            Booking.status.in_(["confirmed", "pending_approval"]),
            Booking.patient_name.ilike(f"%{patient_name}%"),
        ]
        # Fix R2: aggiungi filtro phone per autorizzazione canale-based
        if from_phone:
            filters.append(Booking.patient_phone == from_phone)
        if appointment_date:
            try:
                target_date = _dtparser.parse(appointment_date).date()
                filters.append(cast(Booking.start_iso_utc, SADate) == target_date)
            except Exception:
                pass

        booking = (
            await db.execute(
                select(Booking)
                .where(and_(*filters))
                .order_by(Booking.start_iso_utc.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    if not booking:
        # Fix R2: messaggio differenziato per spiegare la situazione senza
        # rivelare se la prenotazione esiste effettivamente per altri numeri.
        if from_phone:
            logger.info(
                "cancel_booking_phone_mismatch",
                tenant_id=str(tenant.id),
                patient_name_query=patient_name,
            )
            return (
                f"Non ho trovato prenotazioni a nome {patient_name} per il numero da cui sta chattando. "
                "Per cancellare prenotazioni effettuate da altri numeri, contatti direttamente lo studio."
            ), {}
        return (
            f"Non ho trovato prenotazioni confermate per {patient_name}. "
            "Può verificare il nome o la data?"
        ), {}

    google_uid = (
        booking.external_booking_uid
        if booking.external_booking_uid and not booking.external_booking_uid.startswith("VX-")
        else None
    )

    async with get_session(tenant_id=tenant.id) as db:
        await db.execute(update(Booking).where(Booking.id == booking.id).values(status="cancelled"))

    if google_uid:
        try:
            await _scheduler.delete_booking_from_google_calendar(tenant.id, google_uid)
        except Exception as exc:
            logger.warning("google_cancel_chat_failed", error=str(exc))
        try:
            await _scheduler.delete_booking_from_microsoft_calendar(tenant.id, google_uid)
        except Exception as exc:
            logger.warning("microsoft_cancel_chat_failed", error=str(exc))

    # Waitlist trigger
    if getattr(tenant, "feature_waitlist", False) and booking.start_iso_utc:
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

    rome = _pytz.timezone(tenant.timezone or "Europe/Rome")
    dt_local = booking.start_iso_utc.astimezone(rome) if booking.start_iso_utc else None
    date_str = ""
    if dt_local:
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
        date_str = f" del {giorni[dt_local.weekday()]} {dt_local.day} {mesi[dt_local.month]} alle {dt_local.strftime('%H:%M')}"

    return (
        f"Fatto! La prenotazione di {patient_name}{date_str} è stata cancellata. "
        "Desidera prenotare per un'altra data?"
    ), {}


async def _tool_join_waitlist(args: dict, tenant: TenantWithServices) -> tuple[str, dict]:
    from datetime import date as _date

    from app.models.tenant import WaitlistEntry

    if not getattr(tenant, "feature_waitlist", False):
        return "La lista d'attesa non è disponibile per questo studio.", {}

    patient_name = args.get("patient_name", "").strip()
    patient_phone = args.get("patient_phone", "").strip()
    service_slug = args.get("service_slug", "")
    preferred_from = args.get("preferred_from_date", "")

    if not patient_name:
        return "Come si chiama il paziente?", {}
    if not patient_phone:
        return "Qual è il numero WhatsApp per contattarla quando si libera uno slot?", {}

    active = [s for s in tenant.services if s.is_active]
    service = next((s for s in active if s.slug == service_slug), active[0] if active else None)
    if not service:
        return "Nessun servizio disponibile.", {}

    preferred_date = None
    if preferred_from:
        try:
            preferred_date = _date.fromisoformat(preferred_from)
        except ValueError:
            preferred_date = _date.today()

    async with get_session(tenant_id=tenant.id) as db:
        from datetime import timedelta as _td

        entry = WaitlistEntry(
            tenant_id=tenant.id,
            service_id=service.id,
            patient_name=patient_name,
            patient_phone=patient_phone,
            requested_date_from=preferred_date,
            expires_at=preferred_date + _td(days=90),
            session_id=args.get("session_id"),
        )
        db.add(entry)

    from_label = preferred_date.strftime("%-d/%-m/%Y") if preferred_date else "prima possibile"
    return (
        f"Perfetto {patient_name}! L'ho aggiunta alla lista d'attesa per {service.name} "
        f"a partire dal {from_label}. La contatteremo via WhatsApp non appena si libera uno slot."
    ), {}


async def _tool_get_my_bookings(
    tenant: TenantWithServices,
    *,
    from_phone: str | None = None,
) -> tuple[str, dict]:
    """
    Fix S: ritorna le prenotazioni FUTURE del paziente che sta chattando.

    Sicurezza:
    - Filtra rigorosamente per patient_phone == from_phone (canale-based auth).
    - Se from_phone non e disponibile (canale voice/web non identificato),
      ritorna messaggio neutro che invita a contattare lo studio.
    - Non puo mai leakare prenotazioni di altri pazienti.
    """
    if not from_phone:
        return (
            "Per consultare le sue prenotazioni la invito a contattare direttamente "
            "lo studio. Posso aiutarla con una nuova prenotazione o disdetta?"
        ), {}

    now_utc = datetime.now(UTC)
    async with get_session(tenant_id=tenant.id) as db:
        rows = (
            (
                await db.execute(
                    select(Booking)
                    .where(
                        Booking.tenant_id == tenant.id,
                        Booking.patient_phone == from_phone,
                        Booking.status.in_(["confirmed", "pending_approval"]),
                        Booking.start_iso_utc >= now_utc,
                    )
                    .order_by(Booking.start_iso_utc.asc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )

    if not rows:
        return (
            "Non ho trovato prenotazioni attive a suo nome. " "Vuole prenotare un appuntamento?"
        ), {}

    rome = _pytz.timezone(tenant.timezone or "Europe/Rome")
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

    svc_map = {s.id: s.name for s in tenant.services}

    lines = []
    for b in rows:
        dt_local = b.start_iso_utc.astimezone(rome)
        when = (
            f"{giorni[dt_local.weekday()]} {dt_local.day} {mesi[dt_local.month]} "
            f"alle {dt_local.strftime('%H:%M')}"
        )
        svc_name = svc_map.get(b.service_id, "Visita")
        ref = b.external_booking_uid or ""
        ref_str = f" (rif. {ref})" if ref else ""
        lines.append(f"- {svc_name}, {when}{ref_str}")

    if len(lines) == 1:
        intro = "Ha la seguente prenotazione attiva:"
    else:
        intro = f"Ho trovato {len(lines)} prenotazioni attive a suo nome:"

    return f"{intro}\n" + "\n".join(lines), {}


# ══════════════════════════════════════════════════════════════════════════════
#  TENANT CONFIG ENDPOINT (per init widget)
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/chat/config/{tenant_slug}")
async def chat_config(tenant_slug: str) -> dict:
    """
    Endpoint pubblico — restituisce config minima per inizializzare il widget.
    Non espone dati sensibili.
    """
    try:
        from sqlalchemy import select as _sel

        from app.models.tenant import Client

        async with get_session() as _db:
            _cl = (
                await _db.execute(
                    _sel(Client).where(Client.slug == tenant_slug, Client.is_active.is_(True))
                )
            ).scalar_one_or_none()
        if not _cl:
            raise HTTPException(status_code=404, detail="Studio non trovato")
        tenant = await get_tenant(to_number=_cl.to_number)
    except HTTPException:
        raise
    except Exception as _e:
        logger.error("chat_config_resolve_failed", slug=tenant_slug, error=repr(_e))
        raise HTTPException(status_code=404, detail="Studio non trovato")

    # is_active già filtrato da get_tenant (Client.is_active == True)

    profile = get_sector_profile(getattr(tenant, "business_type", "generico"))
    active_services = [s for s in tenant.services if s.is_active]
    return {
        "ok": True,
        "tenant_name": tenant.name,
        "business_type": getattr(tenant, "business_type", "generico"),
        "appellativo": profile["appellativo"],
        "appuntamento": profile["appuntamento"],
        "greeting": build_greeting(tenant, channel="chat"),
        "services": [
            {"name": s.name, "slug": s.slug, "duration_min": s.duration_min}
            for s in active_services
        ],
        "feature_waitlist": getattr(tenant, "feature_waitlist", False),
        "chat_enabled": True,
    }
