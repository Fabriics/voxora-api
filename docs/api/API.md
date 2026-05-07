# Voxora — API reference

_Ultimo aggiornamento: 21 aprile 2026_

Documentazione degli endpoint HTTP esposti. Base URL in produzione:
`https://voxora-api-prod.nicestone-a725c540.italynorth.azurecontainerapps.io`

## Autenticazione

| Area | Header | Secret |
|---|---|---|
| Admin | `X-Voxora-Admin-Secret` | `VOXORA_ADMIN_SECRET` (da Key Vault) |
| Chat | `X-Voxora-Chat-Secret` | `VOXORA_CHAT_SECRET` |
| Retell | HMAC-SHA256 body + `x-retell-signature` | `RETELL_WEBHOOK_SECRET` |
| Meta WhatsApp | `x-hub-signature-256` | `META_APP_SECRET` |

Per endpoint pubblici non c'è auth, solo rate limit IP.

## Health

### `GET /health`

Liveness. Torna sempre 200 se l'app è up.

```json
{ "status": "ok", "uptime_seconds": 4523 }
```

### `GET /ready`

Readiness. 200 se DB e Redis raggiungibili, 503 altrimenti.

## Chat (autenticato)

### `POST /v1/chat/message`

Inviare un messaggio a Sofia. Usato dalla chat sul sito del tenant.

**Headers**: `X-Voxora-Chat-Secret`

**Body**:
```json
{
  "session_id": "string",
  "tenant_slug": "demo-cliente",
  "message": "Vorrei prenotare",
  "history": [{"role": "user", "content": "..."}],
  "patient_phone": "+393381234567"
}
```

`patient_phone` è opzionale. Se fornito, Voxora cerca storia paziente e la
passa a Claude nel system prompt.

**Response**:
```json
{
  "message": "Buongiorno! Posso aiutarla a prenotare...",
  "slot_options": [{"start": "...", "end": "..."}],
  "booking_card": {"booking_ref": "VX-ABC123"}
}
```

### `GET /v1/chat/config/{tenant_slug}`

Config pubblica del tenant per inizializzare il widget chat. Non richiede
auth — restituisce solo dati non sensibili (nome studio, colori, orari).

## Preview chat (pubblico, rate-limited)

### `POST /v1/public/preview-chat`

Permette a un cliente che sta compilando il wizard di testare Sofia
prima di creare il tenant. Nessun DB coinvolto, nessun tool disponibile
(Sofia conversa ma non prenota).

**Rate limit**: 20 messaggi/IP ogni 5 minuti.

**Body**:
```json
{
  "session_id": "preview-abc",
  "message": "Accettate bancomat?",
  "history": [],
  "tenant_preview": {
    "business_name": "Studio Test",
    "business_type": "medico",
    "agent_instructions": "Sempre formale",
    "opening_hours": "Lun-Ven 9-18",
    "feature_feedback": false,
    "feature_patient_recognition": true,
    "context_rules": {
      "note_operative": [],
      "vincoli_servizio": [],
      "faq": [{"domanda": "Bancomat?", "risposta": "Sì, POS."}]
    }
  }
}
```

## Retell (HMAC)

### `POST /v1/retell/tool`

Webhook invocato da Retell per eseguire i tool definiti nel Conversation Flow.

Tool supportati (`name`):
- `get_greeting` — restituisce frase di benvenuto
- `get_patient_context` — lookup paziente ricorrente via caller_id
- `get_client_config` — nome studio, orari
- `get_availability` — slot disponibili
- `reserve_slot` — trattiene uno slot (TTL 5 min)
- `create_booking` — conferma booking
- `cancel_booking` — cancella booking esistente
- `join_waitlist` — aggiunge alla lista d'attesa

**Body Retell invia**:
```json
{
  "name": "get_availability",
  "args": {"start_date": "2026-04-22"},
  "call": {"from_number": "+393391234567", "to_number": "+393381234567"}
}
```

## WhatsApp (Meta signature)

### `GET /v1/whatsapp/webhook`

Verification endpoint per Meta Cloud API. Risponde al challenge durante setup.

### `POST /v1/whatsapp/webhook`

Webhook messaggi in arrivo. Auto-routing al tenant via `phone_number_id`.

## Admin (richiede admin secret)

Tutti richiedono `X-Voxora-Admin-Secret`.

### `GET /v1/admin/health`

Stato dettagliato con stats DB.

### `GET /v1/admin/dashboard`

KPI, trend 30 giorni, breakdown per status/channel/tenant.

### `GET /v1/admin/tenants`

Lista tenant con tutti i campi di config.

### `POST /v1/admin/onboarding`

Crea tenant con payload completo (`OnboardingRequest`).

### `PATCH /v1/admin/tenants/{tenant_id}`

Aggiorna campi esistenti. Accetta subset di campi Pydantic
`TenantUpdateRequest`. Incluse le chiavi nuove: `feature_feedback`,
`feature_patient_recognition`, `google_review_url`, `context_rules`.

### `DELETE /v1/admin/tenants/{tenant_id}`

Cancella tenant e tutte le entità correlate. Irreversibile.

### `GET /v1/admin/tenants/{tenant_id}/checklist`

Post-activation checklist. Ogni sezione (voice, whatsapp, scheduler, sofia,
feedback, gdpr) con item completati/da fare. Usato dal modal "Checklist"
nell'admin panel.

### Intake workflow

- `POST /v1/admin/intake` — **pubblico**, usato dal wizard cliente
- `GET /v1/admin/intakes` — lista pending
- `PATCH /v1/admin/intakes/{intake_id}` — update status
- `POST /v1/admin/intakes/{intake_id}/approve` — crea tenant da intake

### Scheduler interno (per tenant)

- `GET /v1/admin/tenants/{tenant_id}/schedules`
- `POST /v1/admin/tenants/{tenant_id}/schedules`
- `DELETE /v1/admin/tenants/{tenant_id}/schedules/{schedule_id}`
- `POST /v1/admin/tenants/{tenant_id}/schedules/bulk` — sostituisci tutti
- `GET /v1/admin/tenants/{tenant_id}/blocked-slots`
- `POST /v1/admin/tenants/{tenant_id}/blocked-slots`
- `DELETE /v1/admin/tenants/{tenant_id}/blocked-slots/{slot_id}`

### Google Calendar

- `GET /v1/admin/tenants/{tenant_id}/google/auth-url` — genera URL OAuth
- `POST /v1/admin/tenants/{tenant_id}/google/sync` — sync manuale
- `GET /v1/admin/tenants/{tenant_id}/google/status`
- `DELETE /v1/admin/tenants/{tenant_id}/google` — disconnetti

### Cal.com (legacy, opzionale)

Gli endpoint `POST/GET /v1/admin/tenants/{tenant_id}/cal/*` esistono
ancora ma non sono più nel flusso primario. Usati solo se un cliente
particolare vuole Cal.com come backend esterno.

### GDPR

- `POST /v1/admin/erase-patient` — cancella/anonimizza tutte le occorrenze
  di un numero di telefono per un tenant

## Formato errori

Tutti gli errori seguono il formato FastAPI standard:

```json
{"detail": "messaggio descrittivo"}
```

Codici comuni:
- `400` — validation error, payload malformato
- `401` — auth mancante o errata
- `404` — risorsa non trovata
- `409` — conflitto (es. slug tenant già esistente)
- `429` — rate limited
- `500` — errore interno
- `503` — servizio momentaneamente non disponibile (upstream giù)
