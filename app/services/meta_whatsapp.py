"""
Meta WhatsApp Cloud API — client per invio messaggi outbound.

Sostituisce twilio.py per il canale WhatsApp.
I token per tenant sono salvati in Azure Key Vault: wa-token-{slug}

ARCHITETTURA MULTI-TENANT:
  Ogni tenant ha:
    - phone_number_id: ID del numero WhatsApp su Meta
    - wa_access_token: System User token Meta (non scade)
    - waba_id: WhatsApp Business Account ID
  Salvati in Key Vault come JSON: {"phone_number_id": "...", "access_token": "...", "waba_id": "..."}

PRICING META (luglio 2025):
  - Messaggi inbound (paziente → studio): GRATUITI
  - Risposte entro 24h (service window): GRATUITE
  - Template utility (conferme, reminder): ~€0.05 EU
  - Template marketing: ~€0.07 EU

ENDPOINT:
  POST https://graph.facebook.com/v21.0/{phone_number_id}/messages
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

META_GRAPH_URL = "https://graph.facebook.com/v21.0"

_RETRY = {
    "retry": retry_if_exception_type((httpx.NetworkError, httpx.TimeoutException)),
    "stop": stop_after_attempt(3),
    "wait": wait_exponential(multiplier=1, min=1, max=8),
    "reraise": True,
}


@dataclass
class MessageResult:
    success: bool
    message_id: str | None = None  # wamid (WhatsApp message ID)
    error: str | None = None


# ── Token management ──────────────────────────────────────────────────────────


async def get_tenant_wa_credentials(tenant_slug: str) -> dict | None:
    """
    Carica le credenziali WhatsApp del tenant da Azure Key Vault.
    Key: wa-token-{slug}
    Value: JSON {"phone_number_id": "...", "access_token": "...", "waba_id": "..."}
    """
    import json

    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient

        kv_url = getattr(settings, "key_vault_url", "") or ""
        if not kv_url:
            # Dev fallback: usa variabili env dirette
            phone_id = getattr(settings, "meta_wa_phone_number_id", "") or ""
            token = getattr(settings, "meta_wa_access_token", "") or ""
            waba_id = getattr(settings, "meta_wa_waba_id", "") or ""
            if phone_id and token:
                return {"phone_number_id": phone_id, "access_token": token, "waba_id": waba_id}
            return None
        cred = DefaultAzureCredential()
        client = SecretClient(vault_url=kv_url, credential=cred)
        secret_name = f"wa-token-{tenant_slug}"
        secret = client.get_secret(secret_name)
        return json.loads(secret.value)
    except Exception as exc:
        logger.warning("wa_credentials_load_failed", slug=tenant_slug, error=str(exc))
        return None


async def get_tenant_wa_by_phone_number_id(phone_number_id: str) -> str | None:
    """
    Dato un phone_number_id Meta, ritorna il tenant_slug corrispondente.
    Usato per il routing inbound webhook.
    Lookup via DB: clients.meta_phone_number_id = phone_number_id
    """
    try:
        from sqlalchemy import text

        from app.db import get_session

        async with get_session() as session:
            r = await session.execute(
                text(
                    "SELECT slug FROM clients WHERE meta_phone_number_id = :pid AND is_active = true"
                ),
                {"pid": phone_number_id},
            )
            row = r.first()
            return row[0] if row else None
    except Exception as exc:
        logger.warning("wa_tenant_lookup_failed", phone_number_id=phone_number_id, error=str(exc))
        return None


# ── Send message ──────────────────────────────────────────────────────────────


async def send_text(
    to: str,
    body: str,
    phone_number_id: str,
    access_token: str,
) -> MessageResult:
    """
    Invia un messaggio testo WhatsApp via Meta Cloud API.
    `to` è il numero del destinatario in formato E.164 senza + (es. "393381234567").
    """
    to_clean = to.lstrip("+")
    return await _send_message(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_clean,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        },
    )


async def send_template(
    to: str,
    template_name: str,
    language_code: str = "it",
    components: list | None = None,
    phone_number_id: str = "",
    access_token: str = "",
) -> MessageResult:
    """
    Invia un template message WhatsApp.
    Usato per messaggi fuori dalla finestra 24h (conferme, reminder).
    """
    to_clean = to.lstrip("+")
    payload: dict = {
        "messaging_product": "whatsapp",
        "to": to_clean,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language_code},
        },
    }
    if components:
        payload["template"]["components"] = components
    return await _send_message(
        phone_number_id=phone_number_id,
        access_token=access_token,
        payload=payload,
    )


@retry(**_RETRY)
async def _send_message(
    phone_number_id: str,
    access_token: str,
    payload: dict,
) -> MessageResult:
    if not phone_number_id or not access_token:
        logger.warning("meta_wa_not_configured")
        return MessageResult(success=False, error="Meta WhatsApp non configurato per questo tenant")

    url = f"{META_GRAPH_URL}/{phone_number_id}/messages"
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )

    if response.status_code in (200, 201):
        data = response.json()
        msg_id = data.get("messages", [{}])[0].get("id", "")
        logger.info("meta_wa_sent", msg_id=msg_id)
        return MessageResult(success=True, message_id=msg_id)
    else:
        error = response.json().get("error", {}).get("message", response.text[:100])
        logger.error("meta_wa_send_failed", status=response.status_code, error=error)
        return MessageResult(success=False, error=error)


# ── High-level helpers (stessa API di twilio.py per compatibilità) ────────────


async def send_whatsapp(
    to: str,
    body: str,
    tenant_slug: str = "",
    phone_number_id: str = "",
    access_token: str = "",
) -> MessageResult:
    """
    Stessa interfaccia di invio messaggi del vecchio client.
    Se phone_number_id/access_token non sono passati, li carica dal Key Vault.
    """
    if not phone_number_id or not access_token:
        if not tenant_slug:
            return MessageResult(success=False, error="tenant_slug o credenziali richiesti")
        creds = await get_tenant_wa_credentials(tenant_slug)
        if not creds:
            return MessageResult(
                success=False, error=f"Credenziali WA non trovate per {tenant_slug}"
            )
        phone_number_id = creds["phone_number_id"]
        access_token = creds["access_token"]

    return await send_text(
        to=to,
        body=body,
        phone_number_id=phone_number_id,
        access_token=access_token,
    )


# ── Message templates (stesse di twilio.py) ───────────────────────────────────


def render_booking_confirmation(
    patient_name: str,
    tenant_name: str,
    service_name: str,
    start_dt: datetime,
    booking_ref: str,
    timezone: str = "Europe/Rome",
) -> str:
    import pytz

    tz = pytz.timezone(timezone)
    local = start_dt.astimezone(tz)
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
    date_str = (
        f"{days[local.weekday()]} {local.day} {months[local.month]} alle {local.strftime('%H:%M')}"
    )
    return (
        f"✅ Prenotazione confermata!\n\n"
        f"👤 {patient_name}\n"
        f"🏥 {tenant_name}\n"
        f"📋 {service_name}\n"
        f"📅 {date_str}\n"
        f"🔖 Rif: {booking_ref}\n\n"
        f"Per cancellare o spostare l'appuntamento chiami il nostro numero."
    )


def render_reminder(
    patient_name: str,
    tenant_name: str,
    service_name: str,
    start_dt: datetime,
    hours_before: int = 24,
    timezone: str = "Europe/Rome",
) -> str:
    import pytz

    tz = pytz.timezone(timezone)
    local = start_dt.astimezone(tz)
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
    date_str = (
        f"{days[local.weekday()]} {local.day} {months[local.month]} alle {local.strftime('%H:%M')}"
    )
    timeframe = f"{hours_before} ore" if hours_before >= 1 else "poco"
    return (
        f"🔔 Promemoria appuntamento\n\n"
        f"Salve {patient_name}, le ricordiamo l'appuntamento\n"
        f"tra {timeframe} presso {tenant_name}:\n\n"
        f"📋 {service_name}\n"
        f"📅 {date_str}\n\n"
        f"Risponda *1* per confermare ✅\n"
        f"Risponda *2* per cancellare ❌"
    )


def render_owner_approval_request(
    patient_name: str,
    service_name: str,
    start_dt: datetime,
    approve_url: str,
    reject_url: str,
    timeout_hours: int = 2,
    timezone: str = "Europe/Rome",
) -> str:
    import pytz

    tz = pytz.timezone(timezone)
    local = start_dt.astimezone(tz)
    date_str = local.strftime("%d/%m/%Y alle %H:%M")
    return (
        f"📬 Nuova richiesta di prenotazione\n\n"
        f"👤 Paziente: {patient_name}\n"
        f"📋 Servizio: {service_name}\n"
        f"📅 Data: {date_str}\n\n"
        f"✅ Approva: {approve_url}\n"
        f"❌ Rifiuta: {reject_url}\n\n"
        f"⏱ Il link scade tra {timeout_hours} ore."
    )


def render_cancellation_notice(
    patient_name: str,
    tenant_name: str,
    service_name: str,
    start_dt: datetime,
    reason: str = "",
    timezone: str = "Europe/Rome",
) -> str:
    import pytz

    tz = pytz.timezone(timezone)
    local = start_dt.astimezone(tz)
    date_str = local.strftime("%d/%m/%Y alle %H:%M")
    reason_text = f"\nMotivo: {reason}" if reason else ""
    return (
        f"❌ Prenotazione cancellata\n\n"
        f"Salve {patient_name}, la sua prenotazione è stata cancellata:\n\n"
        f"🏥 {tenant_name}\n"
        f"📋 {service_name}\n"
        f"📅 {date_str}"
        f"{reason_text}\n\n"
        f"Per una nuova prenotazione chiami il nostro numero."
    )
