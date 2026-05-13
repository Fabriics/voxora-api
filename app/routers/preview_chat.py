"""
Preview Chat — permette al cliente che sta compilando il wizard
di testare Sofia PRIMA dell'attivazione, senza creare un tenant reale.

Endpoint pubblico (rate-limited):
  POST /v1/public/preview-chat

Payload (tutti i campi dal wizard):
  {
    "session_id": "preview-xxxx",
    "message": "Buongiorno, vorrei prenotare",
    "history": [{"role":"user","content":"..."}, ...],
    "tenant_preview": {
        "business_name": "Studio Rossi",
        "business_type": "medico",
        "agent_instructions": "...",
        "context_rules": {...},
        "opening_hours": "...",
        "greeting_template": "..."
    }
  }

Differenze rispetto a /v1/chat/message:
- Nessun accesso al DB
- Nessun tool (Sofia conversa ma non prenota)
- Rate-limited per IP
- Timeout breve
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.services.tenant import TenantWithServices

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/public", tags=["preview"])


# ── In-memory rate limiting per IP (semplice anti-abuso) ─────────────────────
_rate_limit_bucket: dict[str, list[float]] = {}
_RATE_LIMIT_MAX = 20  # max 20 msg / IP
_RATE_LIMIT_WINDOW = 300  # in 5 minuti


def _check_rate_limit(ip: str) -> bool:
    now = time.time()
    bucket = _rate_limit_bucket.get(ip, [])
    bucket = [t for t in bucket if now - t < _RATE_LIMIT_WINDOW]
    if len(bucket) >= _RATE_LIMIT_MAX:
        return False
    bucket.append(now)
    _rate_limit_bucket[ip] = bucket
    return True


class TenantPreview(BaseModel):
    business_name: str = Field(..., min_length=2, max_length=100)
    business_type: str = "generico"
    agent_instructions: str = ""
    context_rules: dict | None = None
    opening_hours: str = ""
    greeting_template: str = ""
    feature_feedback: bool = False
    feature_patient_recognition: bool = True


class PreviewChatRequest(BaseModel):
    session_id: str = Field(..., min_length=4, max_length=64)
    message: str = Field(..., min_length=1, max_length=2000)
    history: list[dict[str, Any]] = Field(default_factory=list, max_length=40)
    tenant_preview: TenantPreview


class PreviewChatResponse(BaseModel):
    message: str
    history: list[dict[str, Any]]


def _build_preview_tenant(p: TenantPreview) -> TenantWithServices:
    """
    Costruisce un TenantWithServices in-memory per il preview, senza toccare il DB.
    Usa valori di default per tutti i campi tecnici non rilevanti per la preview.
    """
    # Slug fake dal business name
    import re

    slug = re.sub(r"[^a-z0-9]+", "-", p.business_name.lower()).strip("-")[:40] or "preview"

    return TenantWithServices(
        id=uuid.uuid4(),
        name=p.business_name,
        slug=f"preview-{slug}",
        to_number="+39000000000",  # fake
        timezone="Europe/Rome",
        owner_phone=None,
        feature_waitlist=False,
        feature_owner_approval=False,
        feature_reminders=False,
        owner_approval_timeout_hours=2,
        business_type=p.business_type or "generico",
        agent_instructions=p.agent_instructions or None,
        context_rules=p.context_rules,
        feature_patient_recognition=bool(p.feature_patient_recognition),
        opening_hours=p.opening_hours or None,
        greeting_template=p.greeting_template or None,
        services=[],  # nessun servizio — Sofia non potrà prenotare
    )


@router.post(
    "/preview-chat",
    response_model=PreviewChatResponse,
    summary="Preview Sofia chat — no DB, no booking",
)
async def preview_chat(req: PreviewChatRequest, request: Request) -> PreviewChatResponse:
    # Rate limiting per IP
    ip = request.client.host if request.client else "unknown"
    if not _check_rate_limit(ip):
        raise HTTPException(status_code=429, detail="Troppe richieste. Riprova tra qualche minuto.")

    # Costruisci tenant fake
    tenant = _build_preview_tenant(req.tenant_preview)

    # Importa lazy per evitare cicli
    from app.routers.chat import _call_claude
    from app.services.sofia_persona import build_system_prompt

    # System prompt basato sulla config del wizard
    system_prompt = build_system_prompt(tenant, channel="chat", patient_history_block="")

    # Aggiungi istruzione esplicita per limitazioni preview
    system_prompt += (
        "\n\n--- MODALITÀ ANTEPRIMA ---\n"
        "Sei in modalità anteprima: il cliente sta testando le tue capacità prima "
        "di attivare il servizio. NON puoi effettivamente prenotare appuntamenti o "
        "consultare agende: se il cliente chiede di prenotare, conversa normalmente "
        "e rispondi come se potessi farlo, ma a fine conversazione ricordagli che "
        "questa è un'anteprima e che dopo l'attivazione potrà prenotare sul serio.\n"
        "Parla come parleresti a un paziente reale."
    )

    # Costruisci messaggi
    messages = []
    for h in req.history[-20:]:  # max 20 turni recenti
        role = h.get("role", "")
        content = h.get("content", "")
        if role in ("user", "assistant") and isinstance(content, str):
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": req.message})

    # Chiamata Claude SENZA tools (preview read-only)
    try:
        response = await _call_claude(system=system_prompt, messages=messages, tools=[])
    except Exception as exc:
        logger.error("preview_chat_failed", ip=ip, error=repr(exc))
        raise HTTPException(
            status_code=503, detail="Servizio momentaneamente non disponibile. Riprova."
        )

    # Estrai testo dalla risposta
    reply = ""
    for block in response.get("content", []):
        if block.get("type") == "text":
            reply += block.get("text", "")

    if not reply:
        reply = "Mi scusi, non sono riuscita a elaborare la risposta. Può ripetere?"

    logger.info(
        "preview_chat_ok",
        ip=ip,
        session=req.session_id,
        business=req.tenant_preview.business_name,
        msg_len=len(req.message),
    )

    new_history = messages + [{"role": "assistant", "content": reply}]
    return PreviewChatResponse(message=reply, history=new_history)
